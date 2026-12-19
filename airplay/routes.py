"""音箱按一次性地址读取 AirPlay 会话，不落盘。"""

from fastapi import APIRouter, HTTPException, Request
from starlette.responses import Response, StreamingResponse

from api.deps import Runtime

router = APIRouter()


@router.api_route("/airplay/{filename}", methods=["GET", "HEAD"])
async def live_audio(state: Runtime, filename: str, request: Request):
    stream = state.airplay.stream if state.airplay else None
    if not stream or stream.closed or filename != f"{stream.token}.{stream.format}":
        raise HTTPException(status_code=404, detail="AirPlay 会话已结束")
    mime = "audio/wav" if stream.format == "wav" else "audio/mpeg"
    headers = {"Cache-Control": "no-store", "Accept-Ranges": "none", "Content-Type": mime}
    if request.method == "HEAD":
        response = Response(headers=headers)
        del response.headers["content-length"]  # 直播长度未知，不能向探测请求声明空文件
        return response
    return StreamingResponse(stream.read(), headers=headers)
