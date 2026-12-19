import contextlib
import logging
import time

from fastapi import APIRouter, HTTPException, Request

from ha.bridge import AIBridge, keywords_of
from ha.client import HAClient
from ha.media import HASpeaker
from api.deps import Runtime

router = APIRouter()
log = logging.getLogger("mibox")


# ==================== HA ====================
@router.post("/api/ha/test")
async def api_ha_test(state: Runtime, request: Request):
    """用请求里带的配置（或当前配置）即时测试

    不依赖已初始化的 HA 客户端，填完地址与令牌即可直接测，无需先重启服务。
    """
    try:
        body = await request.json()
    except Exception:
        body = {}

    url = (body.get("url") or state.config.ha_url or "").strip()
    token = (body.get("token") or state.config.ha_token or "").strip()
    if not url or not token:
        raise HTTPException(status_code=400, detail="请先填写 HA 地址与令牌")

    client = HAClient(url, token)
    try:
        ok, msg = await client.test()
    finally:
        await client.close()
    return {"ok": ok, "message": msg}


@router.get("/api/ha/media_players")
async def api_ha_media_players(state: Runtime):
    """列出 HA 里的 media_player 实体，供界面给每台音箱挑一个"""
    if state.ha_client is None or not state.ha_client.configured:
        raise HTTPException(status_code=400, detail="HA 未配置（需要地址与长期令牌）")
    return await state.ha_client.list_media_players()


@router.get("/api/ha/state")
async def api_ha_state(state: Runtime, entity_id: str):
    """读一个实体的状态，并给出映射后的播放状态（自测用）

    验证「播本地音乐时 HA 的 state 会不会变成 playing」就靠它。
    """
    if state.ha_client is None or not state.ha_client.configured:
        raise HTTPException(status_code=400, detail="HA 未配置（需要地址与长期令牌）")
    if not entity_id:
        raise HTTPException(status_code=400, detail="请提供 entity_id")
    raw = await state.ha_client.get_state(entity_id)
    if raw is None:
        raise HTTPException(status_code=404, detail=f"读不到实体 {entity_id}")
    probe = HASpeaker(state.ha_client, entity_id, ttl=0)
    return {
        "entity_id": entity_id,
        "state": raw.get("state", ""),
        "attributes": raw.get("attributes", {}),
        "mapped": await probe.status(force=True),
    }


@router.post("/api/speakers")
async def api_save_speaker(state: Runtime, request: Request):
    """保存单台音箱的 HA 媒体实体（body: {did, ha_entity}）"""
    body = await request.json()
    did = (body.get("did") or "").strip()
    if not did:
        raise HTTPException(status_code=400, detail="缺少 did")
    sp = state.config.get_speaker(did)
    sp.ha_entity = (body.get("ha_entity") or "").strip()
    state.config.save()
    log.info(f"音箱 {sp.name or did} 的 HA 媒体实体设为 {sp.ha_entity or '（无）'}")
    return {"ok": True, "did": did, "ha_entity": sp.ha_entity}


# ==================== AI 桥接 ====================
@contextlib.asynccontextmanager
async def _ai_bridge(state):
    """测试用：优先复用运行中的桥接；未启用时按当前配置临时建一个

    临时实例只为读配置、发一次请求，用完即关，不会参与语音分发。
    """
    if state.ai_bridge is not None:
        yield state.ai_bridge
        return
    tmp = AIBridge(state.config, state.ha_client)
    try:
        yield tmp
    finally:
        await tmp.close()


@router.get("/api/ai/status")
async def api_ai_status(state: Runtime):
    async with _ai_bridge(state) as bridge:
        return bridge.status()


@router.post("/api/ai/match")
async def api_ai_match(state: Runtime, request: Request):
    """只试关键词匹配，不调用接口"""
    body = await request.json()
    query = (body.get("query") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="请输入要测试的语句")
    kws = keywords_of(body["keywords"]) if body.get("keywords") is not None else None
    async with _ai_bridge(state) as bridge:
        hit = bridge.match(query, kws)
    if hit is None:
        return {"matched": False, "keyword": "", "text": ""}
    return {"matched": True, "keyword": hit[0], "text": hit[1]}


@router.post("/api/ai/test")
async def api_ai_test(state: Runtime, request: Request):
    """真的调一次接口，拿回复（但不播报）"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="请输入要发送的内容")

    url = (body.get("url") or state.config.ai_url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="请先填写接口地址")

    t0 = time.time()
    async with _ai_bridge(state) as bridge:
        reply = await bridge.ask(text, url=url, token=(body.get("token") or "").strip())
    return {
        "ok": bool(reply),
        "reply": reply,
        "ms": int((time.time() - t0) * 1000),
        "error": "" if reply else "接口没有返回内容，详见服务日志",
    }


@router.post("/api/ai/speak")
async def api_ai_speak(state: Runtime, request: Request):
    """用当前配置播报一句，验证 notify 实体是否可用"""
    body = await request.json()
    msg = (body.get("message") or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="请输入要播报的文字")
    if state.ha_client is None or not state.ha_client.configured:
        raise HTTPException(status_code=400, detail="HA 未配置（需要地址与长期令牌）")
    if not (state.config.ai_notify_entity or "").strip():
        raise HTTPException(status_code=400, detail="未填写播报实体（notify.*）")

    async with _ai_bridge(state) as bridge:
        ok = await bridge.speak(msg)
    if not ok:
        raise HTTPException(status_code=400, detail="播报失败，详见服务日志")
    return {"ok": True}
