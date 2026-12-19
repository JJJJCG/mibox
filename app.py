"""FastAPI 入口。功能模块通过各自的 router 挂载。"""

import asyncio
import contextlib
import logging
import os
import sys
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from airplay.routes import router as airplay
from api.settings import router as settings
from core.const import ADMIN_COOKIE, ADMIN_PASSWORD, ADMIN_TOKEN, LOG_NAME, VERSION
from dlna.routes import router as dlna
from ha.routes import router as ha
from library.routes import router as library
from playback.files import router as files
from playback.routes import router as playback
from runtime import AppState

log = logging.getLogger(LOG_NAME)
WEB_DIR = Path(__file__).parent / "web"
state = AppState()


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(
        level=logging.DEBUG if state.config.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # uvicorn 此刻已完成 logging 配置，替换其访问日志 handler 并挂上过滤器
    _install_access_log_filter()
    os.makedirs(state.config.conf_path, exist_ok=True)
    os.makedirs(state.config.music_path, exist_ok=True)
    # 初始化（小米登录、拉设备、扫曲库）涉及网络与磁盘 IO，可能耗时数十秒；
    # 放到后台执行，让 Web 立即可访问，避免浏览器刷新时一直转圈。
    state.boot_task = asyncio.create_task(state.bootstrap())
    yield
    try:
        await asyncio.wait_for(state.boot_task, timeout=10)
    except (asyncio.TimeoutError, Exception):
        pass
    await state.shutdown()


app = FastAPI(title="mibox", version=VERSION, lifespan=lifespan)
app.state.runtime = state
for router in (settings, library, playback, files, dlna, airplay, ha):
    app.include_router(router)


class _HeartbeatFilter(logging.Filter):
    """静音前端轮询 /api/status 的成功访问日志（非 200 照常记录）

    注意：uvicorn 的 message 以状态码结尾（如 `... HTTP/1.1" 200`），
    没有 " 200 OK" 里的那个尾随空格，判断必须用 endswith。
    """

    _QUIET = ('"GET /api/status',)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage().rstrip()
        except Exception:
            return True
        if msg.endswith(" 200") and any(q in msg for q in self._QUIET):
            return False
        return True


def _install_access_log_filter():
    """用自带过滤器的 handler 替换 uvicorn 的访问日志 handler

    此前尝试给 uvicorn 配置好的 handler 追加 filter，实测真实请求不生效
    （模拟日志可被拦，真实请求绕过了追加的 filter）。改为直接移除
    uvicorn 的 handler、装上自己的，lifespan 之后 uvicorn 不会再配置
    logging，因此不存在被覆盖的问题。
    """
    lg = logging.getLogger("uvicorn.access")
    for h in list(lg.handlers):
        lg.removeHandler(h)
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    h.addFilter(_HeartbeatFilter())
    lg.addHandler(h)
    lg.propagate = False


# ==================== 前端 ====================
@app.get("/", response_class=HTMLResponse)
async def index():
    html = WEB_DIR / "index.html"
    if not html.exists():
        return HTMLResponse("<h1>mibox</h1><p>前端文件缺失</p>")
    return HTMLResponse(html.read_text(encoding="utf-8"))


# ==================== 后台 ====================
def _admin_ok(request: Request) -> bool:
    return request.cookies.get(ADMIN_COOKIE) == ADMIN_TOKEN


@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
    """后台页：设备 / 配置 / AI 桥接

    口令只是个形式（见 const.ADMIN_PASSWORD），页面自己拿口令换一个 cookie，
    校验通过才把内容显示出来。这里照常把 HTML 发出去，不做服务端拦截。
    """
    html = WEB_DIR / "admin.html"
    if not html.exists():
        return HTMLResponse("<h1>mibox</h1><p>后台文件缺失</p>")
    return HTMLResponse(html.read_text(encoding="utf-8"))


@app.get("/api/admin/me")
async def api_admin_me(request: Request):
    return {"authed": _admin_ok(request)}


@app.post("/api/admin/login")
async def api_admin_login(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    if str(body.get("password") or "") != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="口令不正确")
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        ADMIN_COOKIE, ADMIN_TOKEN,
        max_age=7 * 24 * 3600, httponly=True, samesite="lax",
    )
    log.info("后台已登录")
    return resp


@app.post("/api/admin/logout")
async def api_admin_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(ADMIN_COOKIE)
    return resp


if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(
        level=logging.DEBUG if state.config.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    uvicorn.run(app, host="0.0.0.0", port=state.config.web_port)
