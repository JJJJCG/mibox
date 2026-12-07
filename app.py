"""mibox 主入口

单进程 asyncio：所有模块共享同一个 event loop 与同一个小米账号会话。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response, StreamingResponse

from core.auth import AuthManager
from core.buffer import BufferManager
from core.config import Config, Speaker
from core.const import ADMIN_COOKIE, ADMIN_PASSWORD, ADMIN_TOKEN, LOG_NAME
from core.library import MusicLibrary
from core.local import LOCAL_DID, LocalPlayer
from core.media import MediaService
from core.player import Player
from core.qr_login import QRLogin
from core.speaker import SpeakerController
from core.streams import StreamManager, audio_byte_range, guess_content_type, parse_range
from dlna.server import DLNAServer
from ha.bridge import AIBridge, keywords_of
from ha.client import HAClient
from ha.media import HASpeaker
from voice.dispatcher import CommandDispatcher
from voice.poller import ConversationPoller

log = logging.getLogger(LOG_NAME)

WEB_DIR = Path(__file__).parent / "web"

# 本机播放的会话上限与闲置回收时长：会话只是一份队列+一个游标，很轻，
# 但没上限的话每个来路不明的请求都会留下一个，必须封顶。
LOCAL_SESSION_MAX = 16
LOCAL_SESSION_TTL = 6 * 3600


def _norm_sid(raw: str) -> str:
    """会话号做白名单过滤：它会被拼进 did 并出现在 URL 里

    只留字母数字与 - _，其余丢掉；再截断长度，避免被塞进奇怪的键。
    """
    s = "".join(c for c in (raw or "") if c.isalnum() or c in "-_")
    return s[:64]


def _local_sid(did: str) -> str:
    """从 did 取会话号：`local` -> ''，`local:abc` -> 'abc'"""
    if did == LOCAL_DID:
        return ""
    return _norm_sid(did.split(":", 1)[1]) if ":" in did else ""


def _is_local_did(did: str) -> bool:
    return did == LOCAL_DID or did.startswith(LOCAL_DID + ":")


class AppState:
    """全局状态容器"""

    def __init__(self):
        self.config: Config = Config.load()
        self.auth = AuthManager(self.config)
        self.media = MediaService(self.config)
        self.library = MusicLibrary(self.config, self.media)
        self.buffers = BufferManager()
        self.streams = StreamManager()           # 可中断的音频流管理
        self.players: dict[str, Player] = {}     # did -> Player（只含真实音箱）
        # 本机播放按会话隔离：session_id -> LocalPlayer，各设备互不干扰
        self.local_sessions: dict[str, LocalPlayer] = {}
        self.dlna: DLNAServer | None = None
        self.ha_client: HAClient | None = None
        self.ai_bridge: AIBridge | None = None
        self.poller: ConversationPoller | None = None
        self.dispatcher: CommandDispatcher | None = None
        self.ready = False          # 本机播放可用（曲库 + 本地播放器就绪）
        self.xiaomi_ready = False   # 小爱音箱链路就绪（登录 + 至少一台音箱）
        self.last_error = ""
        self._cleanup_task: asyncio.Task | None = None
        self.boot_task: asyncio.Task | None = None
        self.qr: QRLogin | None = None
        self._qr_applied = False

    async def _cleanup_loop(self):
        """每小时清理一次 DLNA 推送产生的临时音频与闲置的本机播放会话"""
        try:
            while True:
                await asyncio.sleep(3600)
                try:
                    self.media.cleanup_cache()
                except Exception as e:
                    log.debug(f"缓存清理失败: {e}")
                try:
                    self._purge_local_sessions()
                except Exception as e:
                    log.debug(f"本机播放会话清理失败: {e}")
        except asyncio.CancelledError:
            pass

    # ---------------- 本机播放会话 ----------------
    def local_player(self, session_id: str = "") -> LocalPlayer:
        """取（或新建）某个浏览器会话的本机播放器

        本机播放必须按会话隔离：每台设备各播各的，谁的操作都不该打断谁。
        """
        sid = _norm_sid(session_id)
        p = self.local_sessions.get(sid)
        if p is None:
            if len(self.local_sessions) >= LOCAL_SESSION_MAX:
                self._evict_local_session()
            p = LocalPlayer(self.config, self.media, session_id=sid)
            p.volume = self.config.default_volume
            self.local_sessions[sid] = p
            log.info(f"本机播放会话已建立: {sid or '(默认)'}")
        p.touch()
        return p

    def _evict_local_session(self):
        """挤到上限时，回收最久没动过的那个会话"""
        if not self.local_sessions:
            return
        sid = min(self.local_sessions, key=lambda k: self.local_sessions[k].last_seen)
        self.local_sessions.pop(sid, None)
        log.info(f"本机播放会话数达上限，回收最久未用的: {sid or '(默认)'}")

    def _purge_local_sessions(self) -> int:
        """清掉长时间没人用的会话（页面关了就不会再来 touch）"""
        now = time.time()
        dead = [s for s, p in self.local_sessions.items()
                if now - p.last_seen > LOCAL_SESSION_TTL]
        for s in dead:
            self.local_sessions.pop(s, None)
        if dead:
            log.info(f"已清理 {len(dead)} 个闲置的本机播放会话")
        return len(dead)

    # ---------------- 初始化 ----------------
    async def bootstrap(self) -> bool:
        """登录 -> 拉取设备 -> 建播放器 -> 启动各模块"""
        cfg = self.config
        try:
            if self._cleanup_task is None or self._cleanup_task.done():
                self._cleanup_task = asyncio.create_task(self._cleanup_loop())

            # 曲库是本地资源，不依赖小米账号，无论是否登录都先扫出来。
            # 之前放在账号检查之后，导致未配置账号/未选音箱时曲库永远为空。
            await asyncio.to_thread(self.library.scan)
            asyncio.create_task(asyncio.to_thread(self.library.attach_meta))

            # 曲库扫完本机播放就能用（会话在首次请求时按需建立）：即使没配
            # 账号、没选音箱，浏览器里也照样能听歌。
            self.ready = True

            if not (cfg.cookie or (cfg.account and cfg.password)):
                self.last_error = "尚未配置小米账号（或 cookie）"
                log.warning(self.last_error)
                return False

            if not await self.auth.login():
                self.last_error = "小米账号登录失败"
                return False

            dids = cfg.get_did_list()
            if not dids:
                # 未指定 DID 时自动列出全部音箱，交给用户在界面上勾选
                self.last_error = "未配置音箱 DID，请在设备列表中选择"
                log.warning(self.last_error)
                return False

            await self.auth.update_speakers_info()

            # HA 客户端要先建好：播放器的暂停/继续/停止与状态读取都挂在它上面
            self._build_ha()
            self._build_players()

            if cfg.enable_dlna:
                self.dlna = DLNAServer(cfg, self.players, self.media, self.buffers)
                # 只有真实音箱能当 DLNA 渲染器，本机播放不参与
                for player in self.speaker_players().values():
                    self.dlna.register(player.speaker.did, player)
                await self.dlna.start()

            if cfg.enable_voice:
                speakers = [p.speaker for p in self.speaker_players().values()]
                if not speakers:
                    log.warning("语音指令已开启但没有可用音箱，跳过")
                else:
                    self.dispatcher = CommandDispatcher(
                        cfg, self.speaker_players(), self.library, self.ai_bridge
                    )
                    self.poller = ConversationPoller(
                        cfg, self.auth, speakers, self.dispatcher
                    )
                    await self.poller.start()

            self.ready = True
            self.xiaomi_ready = True
            self.last_error = ""
            return True
        except Exception as e:
            self.last_error = f"初始化失败: {e}"
            log.exception(self.last_error)
            return False

    def speaker_players(self) -> dict[str, "Player"]:
        """真实的小爱音箱

        语音分发、语音轮询与 DLNA 只认这些。本机播放是浏览器专属通道，
        小爱不可能"投"到浏览器上，混进来会让语音指令落到错误的输出。
        """
        return {
            d: p for d, p in self.players.items()
            if not getattr(p, "is_local", False)
        }

    def _build_players(self):
        self.players = {}
        for sp in self.config.get_enabled_speakers():
            if not sp.device_id:
                log.warning(f"音箱 {sp.name or sp.did} 缺少 device_id，跳过")
                continue
            ha_spk = self._build_ha_speaker(sp)
            controller = SpeakerController(
                sp, self.auth, self.media, self.streams, ha=ha_spk
            )
            player = Player(sp, controller, self.config, self.media)
            player.start_monitor()
            self.players[sp.did] = player
            log.info(
                f"播放器就绪: {sp.get_dlna_name()}"
                f"（控制与状态: {'HA ' + sp.ha_entity if ha_spk else '小米 API'}）"
            )
        # 音量同步到默认音量
        for p in self.players.values():
            p.volume = self.config.default_volume

    def _build_ha_speaker(self, sp: Speaker) -> HASpeaker | None:
        """按音箱配置构造 HA 媒体实体代理；返回 None 表示这台继续走小米 API"""
        cfg = self.config
        if not cfg.ha_control:
            return None
        if self.ha_client is None or not self.ha_client.configured:
            # 配置缺失的告警在 _build_ha 里已经打过一次，这里逐台静默降级
            log.debug(f"[{sp.name or sp.did}] HA 不可用，回落小米 API")
            return None
        entity = (sp.ha_entity or "").strip()
        if not entity:
            log.info(f"[{sp.name or sp.did}] 未指定 HA 媒体实体，继续走小米 API")
            return None
        return HASpeaker(self.ha_client, entity)

    def _build_ha(self):
        cfg = self.config
        # 播报（enable_ha）与接管播放控制（ha_control）都需要客户端
        if (cfg.enable_ha or cfg.ha_control) and cfg.ha_url and cfg.ha_token:
            self.ha_client = HAClient(cfg.ha_url, cfg.ha_token)
        elif cfg.ha_control:
            log.warning("已开启 HA 接管播放控制，但未配置 HA 地址或长期令牌")

        # AI 桥接的播报走 HA，所以没有 HA 客户端时桥接只能"问得到、说不出"
        if cfg.ai_enabled:
            if self.ha_client is None:
                log.warning("AI 桥接已开启但 HA 未配置（需地址 + 长期令牌），回答将无法播报")
            self.ai_bridge = AIBridge(cfg, self.ha_client)

    async def reinit(self) -> bool:
        """配置变更后重新初始化"""
        await self.shutdown()
        self.config = Config.load()
        self.auth = AuthManager(self.config)
        self.media = MediaService(self.config)
        self.library = MusicLibrary(self.config, self.media)
        self.buffers = BufferManager()
        self.streams = StreamManager()
        self.local_sessions = {}
        return await self.bootstrap()

    async def shutdown(self):
        if self.qr:
            await self.qr.cancel()
            self.qr = None
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except (asyncio.CancelledError, Exception):
                pass
        if self.poller:
            await self.poller.stop()
        if self.dlna:
            await self.dlna.stop()
        for p in self.players.values():
            await p.close()
        for p in self.local_sessions.values():
            await p.close()
        self.local_sessions = {}
        if self.ai_bridge:
            await self.ai_bridge.close()
            self.ai_bridge = None
        if self.ha_client:
            await self.ha_client.close()
            self.ha_client = None
        await self.auth.close()
        self.ready = False
        self.xiaomi_ready = False

    # ---------------- 查询辅助 ----------------
    def player(self, did: str) -> Player:
        """did -> Player

        本机播放的 did 形如 `local:<会话号>`，按会话取各自的播放器；真实音箱
        走 self.players。找不到就退回到第一台音箱，与既有行为一致。
        """
        if _is_local_did(did):
            return self.local_player(_local_sid(did))
        p = self.players.get(did) or next(iter(self.players.values()), None)
        if p is None:
            raise HTTPException(status_code=404, detail="没有可用音箱")
        return p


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


app = FastAPI(title="mibox", version="0.1.0", lifespan=lifespan)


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


# ==================== 状态 ====================
@app.get("/api/status")
async def api_status(request: Request):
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
        "enable_voice": state.config.enable_voice,
        "enable_ha": state.config.enable_ha,
        "enable_ai": state.config.ai_enabled,
        "ha_control": state.config.ha_control,
        "ai_ready": bool(state.ai_bridge and state.ai_bridge.configured),
        # 本会话的本机播放排在最前（它是默认输出），后面才是真实音箱
        "players": [local.status()] + [p.status() for p in state.players.values()],
    }


@app.get("/api/devices")
async def api_devices():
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
@app.post("/api/qr/start")
async def api_qr_start():
    """生成米家扫码登录二维码，并在后台等待扫码结果"""
    if state.qr is None:
        state.qr = QRLogin()
    state._qr_applied = False
    return await state.qr.start()


@app.get("/api/qr/status")
async def api_qr_status():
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


@app.post("/api/qr/cancel")
async def api_qr_cancel():
    if state.qr:
        await state.qr.cancel()
        state.qr = None
    return {"ok": True}


@app.get("/api/config")
async def api_get_config():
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


@app.post("/api/config")
async def api_save_config(request: Request):
    data = await request.json()
    cfg = state.config
    # 敏感字段（前端不回显）：空值一律视为"未修改"，绝不能用空串
    # 覆盖已保存的凭据（否则一次普通保存就会把扫码登录清掉）
    sensitive = ("password", "cookie", "ha_token", "ai_token")
    for key in (
        "account", "password", "cookie", "mi_did", "hostname",
        "web_port", "dlna_port", "music_path", "default_volume",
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


@app.post("/api/restart")
async def api_restart():
    ok = await state.reinit()
    return {"ok": ok, "error": state.last_error}


# ==================== 音乐库 ====================
@app.get("/api/library")
async def api_library(
    q: str = "", folder: str = "", artist: str = "",
    limit: int = 100, offset: int = 0,
):
    """曲库查询：q=关键词 / folder=文件夹 / artist=歌手，都不给就是全部歌曲"""
    lib = state.library
    if q:
        songs = lib.search(q, limit=max(limit, 200))
    elif folder:
        songs = lib.by_folder(folder)
    elif artist:
        songs = lib.by_artist(artist)
    else:
        songs = lib.all()
    return {
        "total": len(songs),
        "library_total": len(lib.all()),
        "songs": [s.to_dict() for s in songs[offset:offset + limit]],
    }


@app.get("/api/folders")
async def api_folders():
    """文件夹（音乐目录下的子目录）-> 曲目数"""
    return state.library.folders()


@app.get("/api/artists")
async def api_artists():
    """歌手 -> 曲目数（歌手取自音频标签，无标签时按"歌手 - 歌名"猜）"""
    return state.library.artists()


@app.get("/api/playlists")
async def api_playlists():
    """歌单名 -> 曲目数（用户自定义歌单，不是子目录）"""
    return state.library.playlists()


@app.post("/api/library/scan")
async def api_scan():
    # scan 现在是同步函数，放线程池执行避免卡住事件循环
    n = await asyncio.to_thread(state.library.scan)
    state.library.attach_meta()
    return {"ok": True, "count": n}


@app.get("/api/favorites")
async def api_favorites():
    return [s.to_dict() for s in state.library.favorite_songs()]


# ---------------- 歌单 CRUD ----------------
def _playlist_error(e: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(e))


@app.post("/api/playlists")
async def api_playlist_create(request: Request):
    """新建歌单（body: {name}）；已存在时视为幂等成功"""
    body = await request.json()
    try:
        name = state.library.create_playlist(body.get("name", ""))
    except ValueError as e:
        raise _playlist_error(e)
    return {"ok": True, "name": name, "playlists": state.library.playlists()}


@app.delete("/api/playlists/{name}")
async def api_playlist_delete(name: str):
    if not state.library.delete_playlist(name):
        raise HTTPException(status_code=404, detail=f"没有歌单 {name}")
    log.info(f"已删除歌单「{name}」")
    return {"ok": True, "playlists": state.library.playlists()}


@app.get("/api/playlists/{name}")
async def api_playlist_songs(name: str):
    if not state.library.has_playlist(name):
        raise HTTPException(status_code=404, detail=f"没有歌单 {name}")
    songs = state.library.playlist_songs(name)
    return {
        "name": name,
        "total": len(songs),
        "songs": [s.to_dict() for s in songs],
    }


@app.post("/api/playlists/{name}/songs")
async def api_playlist_add(name: str, request: Request):
    """往歌单里加歌（body: {song: 相对路径或歌名}）；歌单不存在会自动新建"""
    body = await request.json()
    song = (body.get("song") or "").strip()
    if not song:
        raise HTTPException(status_code=400, detail="缺少 song")
    try:
        real, added = state.library.add_to_playlist(name, song)
    except ValueError as e:
        raise _playlist_error(e)
    songs = state.library.playlist_songs(real)
    if added:
        log.info(f"已把 {song} 加入歌单「{real}」")
    return {
        "ok": True,
        "name": real,
        "added": added,
        "count": len(songs),
        "playlists": state.library.playlists(),
    }


@app.post("/api/playlists/{name}/remove")
async def api_playlist_remove(name: str, request: Request):
    """从歌单里移除一首（body: {song}）。用 POST 而非 DELETE，避免带 body 的 DELETE"""
    body = await request.json()
    song = (body.get("song") or "").strip()
    if not song:
        raise HTTPException(status_code=400, detail="缺少 song")
    ok = state.library.remove_from_playlist(name, song)
    return {
        "ok": ok,
        "name": name,
        "count": len(state.library.playlist_songs(name)),
        "playlists": state.library.playlists(),
    }


# ==================== 播放控制 ====================
@app.post("/api/player/{did}/play")
async def api_play(did: str, request: Request):
    """body: {keyword? | song? | folder? | artist? | playlist? | favorites? | index? | shuffle?}

    song 可以是相对路径（界面按列表点播）或歌名（沿用旧的调用方式）。
    shuffle 为 true/false 表示这次点播明确要随机/顺序；不给则沿用当前模式
    （与语音一致：语音说了"随机播放"就随机，没说就顺序）。
    """
    body = await request.json()
    player = state.player(did)
    lib = state.library

    # 跳转到队列指定位置
    if "index" in body and body["index"] is not None:
        idx = int(body["index"])
        if 0 <= idx < len(player.queue):
            # remember=False：items 就是当前队列本身，别用打乱后的顺序覆盖原始顺序
            await player.play_items(player.queue, idx, remember=False)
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
    await player.play_songs(songs, shuffle=None if shuffle is None else bool(shuffle))
    return {"ok": True, "count": len(songs), "mode": player.mode}


@app.post("/api/player/{did}/control")
async def api_control(did: str, request: Request):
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


@app.post("/api/player/{did}/volume")
async def api_volume(did: str, request: Request):
    body = await request.json()
    await state.player(did).set_volume(int(body.get("volume", 50)))
    return {"ok": True}


@app.post("/api/player/{did}/mode")
async def api_mode(did: str, request: Request):
    body = await request.json()
    state.player(did).set_mode(body.get("mode", "NORMAL"))
    return {"ok": True}


@app.post("/api/player/{did}/sync")
async def api_player_sync(did: str, request: Request):
    """本机播放回报播放事件

    本机播放的声音来自浏览器，服务端无从知道一首什么时候放完，只能由
    浏览器在 `ended` 时回传一次，服务端据此推进队列（切下一首 / 循环）。
    """
    body = await request.json()
    player = state.player(did)
    if not getattr(player, "is_local", False):
        raise HTTPException(status_code=400, detail="只有本机播放需要回报事件")

    event = (body.get("event") or "").strip()
    if event == "ended":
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


@app.get("/api/player/{did}/status")
async def api_player_status(did: str):
    return state.player(did).status()


# ==================== HA ====================
@app.post("/api/ha/test")
async def api_ha_test(request: Request):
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


@app.get("/api/ha/media_players")
async def api_ha_media_players():
    """列出 HA 里的 media_player 实体，供界面给每台音箱挑一个"""
    if state.ha_client is None or not state.ha_client.configured:
        raise HTTPException(status_code=400, detail="HA 未配置（需要地址与长期令牌）")
    return await state.ha_client.list_media_players()


@app.get("/api/ha/state")
async def api_ha_state(entity_id: str):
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


@app.post("/api/speakers")
async def api_save_speaker(request: Request):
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
async def _ai_bridge():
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


@app.get("/api/ai/status")
async def api_ai_status():
    async with _ai_bridge() as bridge:
        return bridge.status()


@app.post("/api/ai/match")
async def api_ai_match(request: Request):
    """只试关键词匹配，不调用接口"""
    body = await request.json()
    query = (body.get("query") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="请输入要测试的语句")
    kws = keywords_of(body["keywords"]) if body.get("keywords") is not None else None
    async with _ai_bridge() as bridge:
        hit = bridge.match(query, kws)
    if hit is None:
        return {"matched": False, "keyword": "", "text": ""}
    return {"matched": True, "keyword": hit[0], "text": hit[1]}


@app.post("/api/ai/test")
async def api_ai_test(request: Request):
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
    async with _ai_bridge() as bridge:
        reply = await bridge.ask(text, url=url, token=(body.get("token") or "").strip())
    return {
        "ok": bool(reply),
        "reply": reply,
        "ms": int((time.time() - t0) * 1000),
        "error": "" if reply else "接口没有返回内容，详见服务日志",
    }


@app.post("/api/ai/speak")
async def api_ai_speak(request: Request):
    """用当前配置播报一句，验证 notify 实体是否可用"""
    body = await request.json()
    msg = (body.get("message") or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="请输入要播报的文字")
    if state.ha_client is None or not state.ha_client.configured:
        raise HTTPException(status_code=400, detail="HA 未配置（需要地址与长期令牌）")
    if not (state.config.ai_notify_entity or "").strip():
        raise HTTPException(status_code=400, detail="未填写播报实体（notify.*）")

    async with _ai_bridge() as bridge:
        ok = await bridge.speak(msg)
    if not ok:
        raise HTTPException(status_code=400, detail="播报失败，详见服务日志")
    return {"ok": True}


# ==================== 媒体文件 ====================
@app.get("/music/{path:path}")
async def api_music_file(path: str, request: Request):
    full = os.path.join(state.config.music_path, path)
    if not os.path.isfile(full):
        raise HTTPException(status_code=404, detail="文件不存在")
    return _audio_stream(full, f"/music/{path}", request)


@app.api_route("/cache/{token}/{offset}.aac", methods=["GET", "HEAD"])
async def api_progressive_aac(token: str, offset: int, request: Request):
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


@app.get("/cache/{name}")
async def api_cache_file(name: str, request: Request):
    full = os.path.join(state.config.cache_dir, name)
    if not os.path.isfile(full):
        raise HTTPException(status_code=404, detail="缓存不存在")
    return _audio_stream(full, f"/cache/{name}", request)


def _audio_stream(full: str, key: str, request: Request):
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


if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(
        level=logging.DEBUG if state.config.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    uvicorn.run(app, host="0.0.0.0", port=state.config.web_port)
