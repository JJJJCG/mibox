"""音箱按一次性地址读取 AirPlay 会话，不落盘。"""

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import Response, StreamingResponse

from api.deps import Runtime

router = APIRouter()


@router.api_route("/airplay/{token}.mp3", methods=["GET", "HEAD"])
async def live_audio(state: Runtime, token: str, request: Request):
    stream = state.airplay.stream if state.airplay else None
    if not stream or stream.closed or token != stream.token:
        raise HTTPException(status_code=404, detail="AirPlay 会话已结束")
    headers = {"Cache-Control": "no-store", "Accept-Ranges": "none", "Content-Type": "audio/mpeg"}
    if request.method == "HEAD":
        return Response(headers=headers)
    return StreamingResponse(stream.read(), headers=headers)
