import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request

from core.qr_login import QRLogin
from runtime import _norm_sid
from api.deps import Runtime

router = APIRouter()
log = logging.getLogger("mibox")


# ==================== 状态 ====================
@router.get("/api/status")
async def api_status(state: Runtime, request: Request):
    booting = state.boot_task is not None and not state.boot_task.done()
    # 本机播放按会话隔离：只把自己那条"本机播放"给出去，别把别人的也列出来
    sid = _norm_sid(request.headers.get("X-Mibox-Session", ""))
    local = state.local_player(sid)
    return {
        "ready": state.ready,
        "xiaomi_ready": state.xiaomi_ready,
        "booting": booting,
        "error": state.last_error,
        "session": sid,
        "hostname": state.config.hostname,
        "web_port": state.config.web_port,
        "dlna_port": state.config.dlna_port,
        "logged_in": state.auth.is_logged_in(),
        "library_count": len(state.library.all()),
        "enable_dlna": state.config.enable_dlna,
        "airplay": state.airplay.status() if state.airplay else {"running": False},
        "enable_voice": state.config.enable_voice,
        "enable_ha": state.config.enable_ha,
        "enable_ai": state.config.ai_enabled,
        "ha_control": state.config.ha_control,
        "ai_ready": bool(state.ai_bridge and state.ai_bridge.configured),
        # 本会话的本机播放排在最前（它是默认输出），后面才是真实音箱
        "players": [local.status()] + [p.status() for p in state.players.values()],
    }


@router.get("/api/devices")
async def api_devices(state: Runtime):
    """列出账号下所有设备，供用户挑选音箱"""
    devices = await state.auth.device_list()
    selected = state.config.get_did_list()
    return [
        {
            "did": d.get("miotDID", ""),
            "device_id": d.get("deviceID", ""),
            "name": d.get("name", ""),
            "hardware": d.get("hardware", ""),
            "selected": d.get("miotDID", "") in selected,
            # 这台音箱在 HA 里对应的 media_player 实体（用于接管控制与状态）
            "ha_entity": state.config.speaker_ha_entity(d.get("miotDID", "")),
        }
        for d in devices
    ]


# ==================== 扫码登录 ====================
@router.post("/api/qr/start")
async def api_qr_start(state: Runtime):
    """生成米家扫码登录二维码，并在后台等待扫码结果"""
    if state.qr is None:
        state.qr = QRLogin()
    state._qr_applied = False
    return await state.qr.start()


@router.get("/api/qr/status")
async def api_qr_status(state: Runtime):
    if state.qr is None:
        return {"status": "idle", "message": "", "qr": "", "user_id": ""}

    st = state.qr.state()

    # 扫码成功：把 userId/passToken 落盘，然后用它重新走登录流程
    if st["status"] == "success" and st["user_id"] and not state._qr_applied:
        state._qr_applied = True
        state.config.cookie = f"userId={st['user_id']};passToken={state.qr.pass_token}"
        state.config.account = ""
        state.config.password = ""
        state.config.save()
        log.info("扫码成功，已保存凭据并重新初始化")
        asyncio.create_task(state.reinit())
        st["message"] = "扫码成功，正在重新初始化…"

    return st


@router.post("/api/qr/cancel")
async def api_qr_cancel(state: Runtime):
    if state.qr:
        await state.qr.cancel()
        state.qr = None
    return {"ok": True}


@router.get("/api/config")
async def api_get_config(state: Runtime):
    cfg = state.config
    return {
        "account": cfg.account,
        "has_password": bool(cfg.password),
        "has_cookie": bool(cfg.cookie),
        "mi_did": cfg.mi_did,
        "hostname": cfg.hostname,
        "web_port": cfg.web_port,
        "dlna_port": cfg.dlna_port,
        "music_path": cfg.music_path,
        "default_volume": cfg.default_volume,
        "enable_dlna": cfg.enable_dlna,
        "enable_airplay": cfg.enable_airplay,
        "airplay_name": cfg.airplay_name,
        "airplay_did": cfg.airplay_did,
        "airplay_port": cfg.airplay_port,
        "airplay_format": cfg.airplay_format,
        "airplay_direct_url": cfg.airplay_direct_url,
        "outputs": [{"did": p.speaker.did, "name": p.speaker.name}
                    for p in state.players.values()],
        "enable_voice": cfg.enable_voice,
        "enable_ha": cfg.enable_ha,
        "ha_url": cfg.ha_url,
        "has_ha_token": bool(cfg.ha_token),
        "ha_control": cfg.ha_control,
        "ha_poll_sec": cfg.ha_poll_sec,
        "pull_ask_sec": cfg.pull_ask_sec,
        # AI 桥接
        "ai_enabled": cfg.ai_enabled,
        "ai_keywords": cfg.ai_keywords,
        "ai_url": cfg.ai_url,
        "has_ai_token": bool(cfg.ai_token),
        "ai_timeout": cfg.ai_timeout,
        "ai_voice_hint": cfg.ai_voice_hint,
        "ai_notify_entity": cfg.ai_notify_entity,
        "ai_ack": cfg.ai_ack,
    }


@router.post("/api/config")
async def api_save_config(state: Runtime, request: Request):
    data = await request.json()
    cfg = state.config
    if "default_volume" in data:
        volume = data["default_volume"]
        if type(volume) is not int or not 0 <= volume <= 100:
            raise HTTPException(status_code=400, detail="默认音量应为 0 到 100 的整数")
    if "airplay_port" in data:
        port = data["airplay_port"]
        if type(port) is not int or not 1024 <= port <= 65535:
            raise HTTPException(status_code=400, detail="AirPlay 端口范围为 1024–65535")
    if "airplay_format" in data and data["airplay_format"] not in ("auto", "wav", "mp3"):
        raise HTTPException(status_code=400, detail="AirPlay 输出格式应为 auto、wav 或 mp3")
    if "airplay_direct_url" in data and type(data["airplay_direct_url"]) is not bool:
        raise HTTPException(status_code=400, detail="AirPlay 直投开关格式错误")
    for field in ("airplay_name", "airplay_did"):
        if field in data and not isinstance(data[field], str):
            raise HTTPException(status_code=400, detail="AirPlay 名称或设备格式错误")
    # 敏感字段（前端不回显）：空值一律视为"未修改"，绝不能用空串
    # 覆盖已保存的凭据（否则一次普通保存就会把扫码登录清掉）
    sensitive = ("password", "cookie", "ha_token", "ai_token")
    for key in (
        "account", "password", "cookie", "mi_did", "hostname",
        "web_port", "dlna_port", "music_path", "default_volume",
        "enable_airplay", "airplay_did", "airplay_name", "airplay_port", "airplay_format",
        "airplay_direct_url",
        "enable_dlna", "enable_voice", "enable_ha", "ha_url",
        "ha_token", "ha_control", "ha_poll_sec", "pull_ask_sec",
        "ai_enabled", "ai_keywords", "ai_url", "ai_token", "ai_timeout",
        "ai_voice_hint", "ai_notify_entity", "ai_ack",
    ):
        if key not in data or data[key] is None:
            continue
        if key in sensitive and not str(data[key]).strip():
            continue
        setattr(cfg, key, data[key])
    cfg.save()
    return {"ok": True, "need_restart": True}


@router.post("/api/restart")
async def api_restart(state: Runtime):
    ok = await state.reinit()
    return {"ok": ok, "error": state.last_error}
