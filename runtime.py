"""运行状态和模块生命周期

单进程 asyncio：所有模块共享同一个 event loop 与同一个小米账号会话。
"""

from __future__ import annotations

import asyncio
import logging
import time

from fastapi import HTTPException

from airplay.receiver import AirPlayReceiver
from core.auth import AuthManager
from core.config import Config, Speaker
from core.const import LOG_NAME
from library.catalog import MusicLibrary
from playback.local import LOCAL_DID, LocalPlayer
from core.media import MediaService
from core.player import Player
from core.qr_login import QRLogin
from core.speaker import SpeakerController
from core.streams import StreamManager
from dlna.server import DLNAServer
from ha.bridge import AIBridge
from ha.client import HAClient
from ha.media import HASpeaker
from voice.dispatcher import CommandDispatcher
from voice.poller import ConversationPoller

log = logging.getLogger(LOG_NAME)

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
        self.streams = StreamManager()           # 可中断的音频流管理
        self.players: dict[str, Player] = {}     # did -> Player（只含真实音箱）
        # 本机播放按会话隔离：session_id -> LocalPlayer，各设备互不干扰
        self.local_sessions: dict[str, LocalPlayer] = {}
        self.airplay: AirPlayReceiver | None = None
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
                    if self.dlna:
                        self.dlna.media.cleanup_cache()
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
                self.dlna = DLNAServer(cfg, self.players, self.media)
                # 只有真实音箱能当 DLNA 渲染器，本机播放不参与
                for player in self.speaker_players().values():
                    self.dlna.register(player.speaker.did, player)
                try:
                    await self.dlna.start()
                except OSError as exc:
                    log.warning("DLNA 启动失败，其他模块继续运行: %s", exc)
                    await self.dlna.stop()
                    self.dlna = None

            if cfg.enable_airplay:
                self.airplay = AirPlayReceiver(cfg, self.players)
                await self.airplay.start()

            if cfg.enable_voice and (cfg.ai_enabled or cfg.enable_dlna):
                speakers = [p.speaker for p in self.speaker_players().values()]
                if not speakers:
                    log.warning("语音指令已开启但没有可用音箱，跳过")
                else:
                    self.dispatcher = CommandDispatcher(
                        cfg, self.speaker_players(), self.ai_bridge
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
            self.poller = None
            self.dispatcher = None
        if self.airplay:
            await self.airplay.stop()
            self.airplay = None
        if self.dlna:
            await self.dlna.stop()
            self.dlna = None
        for p in self.players.values():
            await p.close()
        self.players.clear()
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
        走 self.players。失效的设备 ID 不应把命令发到另一台音箱。
        """
        if _is_local_did(did):
            return self.local_player(_local_sid(did))
        p = self.players.get(did)
        if p is None:
            raise HTTPException(status_code=404, detail="没有可用音箱")
        return p
