import time

from fastapi import APIRouter, HTTPException, Request
from api.deps import Runtime

router = APIRouter()


# ==================== 播放控制 ====================
@router.post("/api/player/{did}/play")
async def api_play(state: Runtime, did: str, request: Request):
    """body: {keyword? | song? | folder? | artist? | playlist? | favorites? | index? | shuffle?}

    song 可以是相对路径（界面按列表点播）或歌名（沿用旧的调用方式）。
    shuffle 为 true/false 表示这次点播明确要随机/顺序；不给则沿用当前模式
    """
    body = await request.json()
    player = state.player(did)
    lib = state.library

    # 跳转到队列指定位置
    if "index" in body and body["index"] is not None:
        idx = int(body["index"])
        if 0 <= idx < len(player.queue):
            # remember=False：items 就是当前队列本身，别用打乱后的顺序覆盖原始顺序
            if not await player.play_items(player.queue, idx, remember=False):
                raise HTTPException(status_code=409, detail="当前曲目无法重播")
            return {"ok": True, "index": idx}
        raise HTTPException(status_code=400, detail="索引越界")

    if body.get("favorites"):
        songs = lib.favorite_songs()
    elif body.get("playlist"):
        songs = lib.by_playlist(body["playlist"])
    elif body.get("folder"):
        songs = lib.by_folder(body["folder"])
    elif body.get("artist"):
        songs = lib.by_artist(body["artist"])
    elif body.get("song"):
        one = lib.resolve(body["song"])
        songs = [one] if one else []
    elif body.get("keyword"):
        songs = lib.search(body["keyword"], limit=30)
    else:
        songs = lib.all()

    if not songs:
        raise HTTPException(status_code=404, detail="没有匹配的歌曲")
    shuffle = body.get("shuffle")
    if not await player.play_songs(songs, shuffle=None if shuffle is None else bool(shuffle)):
        raise HTTPException(status_code=502, detail="播放投递失败，请检查设备连接")
    return {"ok": True, "count": len(songs), "mode": player.mode}


@router.post("/api/player/{did}/control")
async def api_control(state: Runtime, did: str, request: Request):
    body = await request.json()
    action = body.get("action", "")
    player = state.player(did)
    if action == "next":
        await player.next()
    elif action == "prev":
        await player.prev()
    elif action == "pause":
        await player.pause()
    elif action == "resume":
        await player.resume()
    elif action == "stop":
        await player.stop()
    else:
        raise HTTPException(status_code=400, detail=f"未知动作 {action}")
    return {"ok": True}


@router.post("/api/player/{did}/volume")
async def api_volume(state: Runtime, did: str, request: Request):
    player = state.player(did)
    if player.is_local:
        raise HTTPException(status_code=400, detail="本机音量由系统控制")
    body = await request.json()
    volume = body.get("volume")
    if type(volume) is not int or not 0 <= volume <= 100:
        raise HTTPException(status_code=400, detail="音箱音量应为 0 到 100 的整数")
    if not await player.set_volume(volume):
        raise HTTPException(status_code=502, detail="音箱音量设置失败")
    return {"ok": True, "volume": player.volume}


@router.post("/api/player/{did}/mode")
async def api_mode(state: Runtime, did: str, request: Request):
    body = await request.json()
    state.player(did).set_mode(body.get("mode", "NORMAL"))
    return {"ok": True}


@router.post("/api/player/{did}/sync")
async def api_player_sync(state: Runtime, did: str, request: Request):
    """本机播放回报播放事件

    本机播放的声音来自浏览器，服务端无从知道一首什么时候放完，只能由
    浏览器在 `ended` 时回传一次，服务端据此推进队列（切下一首 / 循环）。
    """
    body = await request.json()
    player = state.player(did)
    if not getattr(player, "is_local", False):
        raise HTTPException(status_code=400, detail="只有本机播放需要回报事件")

    event = (body.get("event") or "").strip()
    if event == "error":
        # 只停止本次本机播放。保留曲目和队列，允许重试，不触发自动切歌。
        if body.get("play_id") == player.play_id and player.state in ("playing", "paused"):
            player.state = "idle"
            player.started_at = player._paused_pos = 0.0
        return {"ok": True, "advanced": False}
    if event == "ended":
        if body.get("play_id", player.play_id) != player.play_id:
            return {"ok": True, "advanced": False}
        moved = await player.notify_ended()
        return {"ok": True, "advanced": moved}
    if event in ("playing", "paused", "stopped"):
        # 多标签页/外部操作时的状态对齐，不作为切歌依据
        if event == "playing" and player.state != "playing" and player.cur_item:
            player.state = "playing"
            if not player.started_at:
                player.started_at = time.time()
        elif event == "paused" and player.state == "playing":
            player._paused_pos = float(player.elapsed())
            player.state = "paused"
            player.started_at = 0.0
        return {"ok": True}
    raise HTTPException(status_code=400, detail=f"未知事件 {event}")


@router.get("/api/player/{did}/status")
async def api_player_status(state: Runtime, did: str):
    return state.player(did).status()


def _current_song(player, play_id, *, allow_local=False):
    item = player.cur_item
    if ((player.is_local and not allow_local) or not item or not item.song or player.play_id != play_id
            or player.state not in ("playing", "paused")):
        raise HTTPException(status_code=409, detail="没有可同步的音乐库曲目")
    return item


@router.get("/api/player/{did}/mirror")
async def api_mirror(state: Runtime, did: str, play_id: int):
    """只给双端浏览器准备音频，可与等待音箱取流并行。"""
    player = state.player(did)
    item = _current_song(player, play_id)
    url = await state.media.browser_url(item.song)
    if _current_song(player, play_id) is not item:
        raise HTTPException(status_code=409, detail="已切歌，请刷新")
    return {"url": url, "play_id": play_id}


@router.get("/api/player/{did}/start")
async def api_start(state: Runtime, did: str, play_id: int):
    """一首歌只等待一次首块数据。单独返回等待时长，避免浏览器把等待算作网络延时。"""
    player = state.player(did)
    item = _current_song(player, play_id)
    stream = player.starting_stream
    sent = time.monotonic()
    if stream:
        await stream.wait_for_start()
    if _current_song(player, play_id) is not item:
        raise HTTPException(status_code=409, detail="已切歌，请刷新")
    pulled = stream and stream is player.starting_stream and stream.first_pull is not None
    return {"play_id": play_id, "position": player.position(), "waited": time.monotonic() - sent,
            "source": "stream" if pulled else "player"}


@router.post("/api/player/{did}/browser-mp3")
async def api_browser_mp3(state: Runtime, did: str, play_id: int):
    """只为当前曲目转码，浏览器不能指定文件路径，也不改动播放队列。"""
    player = state.player(did)
    item = _current_song(player, play_id, allow_local=True)
    url = await state.media.browser_mp3_url(item.song)
    if _current_song(player, play_id, allow_local=True) is not item:
        raise HTTPException(status_code=409, detail="已切歌，请刷新")
    if not url:
        raise HTTPException(status_code=422, detail="无法将当前歌曲转为 MP3")
    return {"url": url, "play_id": play_id}
