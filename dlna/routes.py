"""渐进式 DLNA 音轨使用 Web 端口，控制与设备发现由 server 负责。"""

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import Response, StreamingResponse

from core.streams import audio_byte_range
from api.deps import Runtime

router = APIRouter()


@router.api_route("/cache/{token}/{offset}.aac", methods=["GET", "HEAD"])
async def api_progressive_aac(state: Runtime, token: str, offset: int, request: Request):
    audio = state.dlna.audio_for_session(token) if state.dlna else None
    if audio is None or offset < 0:
        raise HTTPException(status_code=404, detail="音轨会话不存在")
    key = f"/cache/{token}/{offset}.aac"
    if state.streams.is_blocked(key):
        return Response(status_code=403, text="playback stopped")
    base = audio.index.start(offset)
    size = audio.index.boundaries[-1] - base
    rng = request.headers.get("Range")
    try:
        first, last = audio_byte_range(rng, size)
    except ValueError:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    headers = {"Content-Type": "audio/aac", "Accept-Ranges": "bytes",
               "Content-Length": str(last - first + 1)}
    if rng:
        headers["Content-Range"] = f"bytes {first}-{last}/{size}"
    status = 206 if rng else 200
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers)
    chunks = audio.chunks(base + first, base + last)
    return StreamingResponse(state.streams.iter_chunks(key, chunks), status_code=status, headers=headers)
