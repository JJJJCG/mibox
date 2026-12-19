import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import FileResponse, Response, StreamingResponse

from core.streams import SpeakerStream, audio_byte_range, guess_content_type
from api.deps import Runtime

router = APIRouter()


def _under(root: str, path: str) -> str:
    base = Path(root).resolve()
    target = (base / path).resolve()
    if not target.is_relative_to(base) or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return str(target)


@router.api_route("/browser/music/{path:path}", methods=["GET", "HEAD"])
async def browser_music(state: Runtime, path: str):
    full = _under(state.config.music_path, path)
    return FileResponse(full, media_type=guess_content_type(full))


@router.api_route("/browser/cache/{name}", methods=["GET", "HEAD"])
async def browser_cache(state: Runtime, name: str):
    full = _under(state.config.cache_dir, name)
    return FileResponse(full, media_type=guess_content_type(full))


@router.api_route("/speaker/{token}/{name}", methods=["GET", "HEAD"])
async def speaker_audio(state: Runtime, token: str, name: str, request: Request):
    key = f"/speaker/{token}/{name}"
    for player in state.players.values():
        stream = player.stream
        if (not stream or stream.path != key or not player.cur_item
                or player.state not in ("loading", "playing", "paused")):
            continue
        # 文件位置来自本次实际投递的原始地址，客户端只能使用当前有效的标识。
        if stream.source.startswith("/music/"):
            full = _under(state.config.music_path, stream.source.removeprefix("/music/"))
        elif stream.source.startswith("/cache/"):
            full = _under(state.config.cache_dir, stream.source.removeprefix("/cache/"))
        else:
            break
        return _audio_stream(state, full, key, request, stream)
    raise HTTPException(status_code=404, detail="此播放地址已失效")


# ==================== 媒体文件 ====================
@router.get("/music/{path:path}")
async def api_music_file(state: Runtime, path: str, request: Request):
    full = _under(state.config.music_path, path)
    return _audio_stream(state, full, f"/music/{path}", request)


@router.get("/cache/{name}")
async def api_cache_file(state: Runtime, name: str, request: Request):
    full = _under(state.config.cache_dir, name)
    return _audio_stream(state, full, f"/cache/{name}", request)


def _audio_stream(state, full: str, key: str, request: Request, stream: SpeakerStream | None = None):
    """可控的音频流响应：暂停/停止时可被随时掐断"""
    if state.streams.is_blocked(key):
        return Response(status_code=403, text="playback stopped")

    size = os.path.getsize(full)
    rng = request.headers.get("Range")
    try:
        start, last = audio_byte_range(rng, size)
    except ValueError:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    length = last - start + 1

    headers = {
        "Content-Type": guess_content_type(full),
        "Content-Length": str(length),
        "Accept-Ranges": "bytes",
    }
    status = 200
    if rng:
        headers["Content-Range"] = f"bytes {start}-{last}/{size}"
        status = 206
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers)
    # 排除小段格式探测、尾部标签读取和中途拖动。流真正读到数据后才通知。
    on_start = None
    if stream and (not rng or (not rng.startswith("bytes=-") and start <= 65536 and length > 4096)):
        on_start = stream.mark_started
    return StreamingResponse(
        state.streams.iter_file(full, key, start, last, on_first_chunk=on_start),
        status_code=status,
        headers=headers,
    )
