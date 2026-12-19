"""从当前应用取得运行状态，路由模块不持有全局播放器或登录会话。"""

from typing import Annotated

from fastapi import Depends, Request

from runtime import AppState


async def get_runtime(request: Request) -> AppState:
    return request.app.state.runtime


Runtime = Annotated[AppState, Depends(get_runtime)]
