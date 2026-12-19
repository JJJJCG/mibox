import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import FileResponse, Response, StreamingResponse

from core.streams import guess_content_type, parse_range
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
    return FileResponse(_under(state.config.music_path, path))


@router.api_route("/browser/cache/{name}", methods=["GET", "HEAD"])
async def browser_cache(state: Runtime, name: str):
    return FileResponse(_under(state.config.cache_dir, name))


# ==================== 媒体文件 ====================
@router.get("/music/{path:path}")
async def api_music_file(state: Runtime, path: str, request: Request):
    full = _under(state.config.music_path, path)
    return _audio_stream(state, full, f"/music/{path}", request)


@router.get("/cache/{name}")
async def api_cache_file(state: Runtime, name: str, request: Request):
    full = _under(state.config.cache_dir, name)
    return _audio_stream(state, full, f"/cache/{name}", request)


def _audio_stream(state, full: str, key: str, request: Request):
    """可控的音频流响应：暂停/停止时可被随时掐断"""
    if state.streams.is_blocked(key):
        return Response(status_code=403, text="playback stopped")

    size = os.path.getsize(full)
    rng = request.headers.get("Range")
    start, end = parse_range(rng, size)
    last = size - 1 if end is None else end
    length = max(1, last - start + 1)

    headers = {
        "Content-Type": guess_content_type(full),
        "Content-Length": str(length),
        "Accept-Ranges": "bytes",
    }
    status = 200
    if rng:
        headers["Content-Range"] = f"bytes {start}-{last}/{size}"
        status = 206
    return StreamingResponse(
        state.streams.iter_file(full, key, start, end),
        status_code=status,
        headers=headers,
    )
