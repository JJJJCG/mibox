"""DLNA 设备服务端：描述文档、SCPD、SOAP 控制、事件订阅与状态同步"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
import os
import struct
import time
import uuid
import xml.etree.ElementTree as ET
from typing import Optional
from urllib.parse import unquote, urlsplit

from aiohttp import ClientError, web

from dlna.buffer import BufferManager
from core.config import Config
from core.media import MediaService
from dlna.media import DLNAMedia
from dlna.mp4_aac import RemoteAAC
from core.player import Player, QueueItem
from core.const import (
    AVTRANSPORT_URN,
    CONNECTION_MANAGER_URN,
    MI_STATUS_PAUSED,
    MI_STATUS_STOPPED,
    RENDERING_CONTROL_URN,
    SUPPORTED_PROTOCOLS,
    TRANSPORT_STATE_STOPPED,
    UPNP_ERROR_ACTION_FAILED,
    UPNP_ERROR_INVALID_ACTION,
)
from .renderer import DLNARenderer
from .ssdp import SSDPServer
from .templates import (
    AVTRANSPORT_SCPD,
    CONNECTION_MANAGER_SCPD,
    RENDERING_CONTROL_SCPD,
    device_description_xml,
    soap_fault,
    soap_response,
)

log = logging.getLogger("mibox")

SCPDS = {
    "AVTransport": AVTRANSPORT_SCPD,
    "RenderingControl": RENDERING_CONTROL_SCPD,
    "ConnectionManager": CONNECTION_MANAGER_SCPD,
}


def _requires_audio_extraction(uri: str, metadata: str, content_type: str) -> bool:
    types = [content_type, mimetypes.guess_type(unquote(urlsplit(uri).path))[0] or ""]
    if metadata:
        try:
            item = ET.fromstring(metadata)
            if any((node.text or "").startswith("object.item.videoItem")
                   for node in item.iterfind(".//{*}class")):
                return True
            for res in item.iterfind(".//{*}res"):
                fields = res.get("protocolInfo", "").split(":", 3)
                if len(fields) == 4 and (res.text or "").strip() == uri:
                    types.append(fields[2])
        except ET.ParseError:
            pass
    types = [kind.lower().strip() for kind in types]
    # 无类型、无扩展名的链接也可能是视频，统一提取音轨。
    return any(kind.startswith("video/") for kind in types) or not any(
        kind.startswith("audio/") for kind in types
    )


def _parse_soap(body: bytes) -> tuple[str, dict]:
    """解析 SOAP 请求，返回 (action, params)"""
    params: dict[str, str] = {}
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return "", params

    ns = "{http://schemas.xmlsoap.org/soap/envelope/}"
    body_el = root.find(f"{ns}Body")
    if body_el is None or len(body_el) == 0:
        return "", params

    action_el = body_el[0]
    action = action_el.tag.split("}")[-1]
    for child in action_el:
        key = child.tag.split("}")[-1]
        params[key] = child.text or ""
    return action, params


class DLNAServer:
    """为每台音箱提供一个虚拟 DLNA 渲染器"""

    def __init__(
        self,
        config: Config,
        players: dict[str, Player],
        media: MediaService,
        buffers: BufferManager | None = None,
    ):
        self.config = config
        self.players = players
        self.media = DLNAMedia(media)
        self.buffers = buffers or BufferManager()

        self.renderers: dict[str, DLNARenderer] = {}
        self.ssdp = SSDPServer(config.hostname, config.dlna_port)
        self._runner: Optional[web.AppRunner] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._subscriptions: dict[str, tuple[str, int]] = {}  # sid -> (callback, timeout)

    # ---------------- 生命周期 ----------------
    def register(self, did: str, player: Player):
        sp = player.speaker
        udn = sp.ensure_udn()
        r = DLNARenderer(udn, sp.get_dlna_name(), player)
        r.on_set_uri = self._on_set_uri
        r.on_play = self._on_play
        r.on_stop = self._on_stop
        r.on_seek = self._on_seek
        r.on_volume = self._on_volume

        async def end_dlna():
            async with r.command_lock:
                if not (r.uri or r.next_uri or any(i.source == "dlna" for i in player.queue)):
                    return False
                owns_playback = player.cur_item is None or player.cur_item.source == "dlna"
                await r.stop()
                return owns_playback

        player.end_cast = end_dlna
        self.renderers[udn] = r
        self.ssdp.register(udn, r.name)
        log.info(f"DLNA 渲染器就绪: {r.name} (uuid:{udn})")

    async def start(self):
        app = web.Application()
        app.router.add_get("/device/{udn}/description.xml", self.handle_description)
        app.router.add_get("/device/{udn}/{service}.xml", self.handle_scpd)
        app.router.add_post("/device/{udn}/{service}/control", self.handle_control)
        app.router.add_route("*", "/device/{udn}/{service}/event", self.handle_event)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "0.0.0.0", self.config.dlna_port)
        await site.start()
        log.info(f"DLNA 服务已监听 0.0.0.0:{self.config.dlna_port}")

        await self.ssdp.start()
        self._poll_task = asyncio.create_task(self._poll_states())

    async def stop(self):
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):
                pass
        await self.ssdp.stop()
        if self._runner:
            await self._runner.cleanup()
        for r in self.renderers.values():
            r.player.end_cast = None
            await r.cancel_pending_play()
            self._release_buffer(r)
        log.info("DLNA 服务已停止")

    # ---------------- HTTP handler ----------------
    async def handle_description(self, request: web.Request) -> web.Response:
        udn = request.match_info["udn"]
        r = self.renderers.get(udn)
        if r is None:
            return web.Response(status=404, text="not found")
        return web.Response(
            text=device_description_xml(udn, r.name),
            content_type="text/xml",
            charset="utf-8",
        )

    async def handle_scpd(self, request: web.Request) -> web.Response:
        service = request.match_info["service"]
        xml = SCPDS.get(service)
        if xml is None:
            return web.Response(status=404, text="not found")
        return web.Response(text=xml, content_type="text/xml", charset="utf-8")

    async def handle_control(self, request: web.Request) -> web.Response:
        udn = request.match_info["udn"]
        service = request.match_info["service"]
        r = self.renderers.get(udn)
        if r is None:
            return web.Response(status=404, text="not found")

        soapaction = request.headers.get("SOAPACTION", "")
        action = soapaction.split("#")[-1].strip('"')
        body = await request.read()
        parsed_action, params = _parse_soap(body)
        if not action:
            action = parsed_action

        urn = {
            "AVTransport": AVTRANSPORT_URN,
            "RenderingControl": RENDERING_CONTROL_URN,
            "ConnectionManager": CONNECTION_MANAGER_URN,
        }[service]

        try:
            if service == "AVTransport":
                if action.startswith("Get"):
                    result = await self._avt_action(r, action, params)
                else:
                    async with r.command_lock:
                        result = await self._avt_action(r, action, params)
            elif service == "RenderingControl":
                result = await self._rc_action(r, action, params)
            else:
                result = await self._cm_action(action)
        except Exception as e:
            log.error(f"SOAP {action} 异常: {e}")
            return web.Response(
                status=500,
                text=soap_fault(UPNP_ERROR_ACTION_FAILED, str(e)),
                content_type="text/xml",
                charset="utf-8",
            )

        if result is None:
            return web.Response(
                status=500,
                text=soap_fault(UPNP_ERROR_INVALID_ACTION, f"unsupported action {action}"),
                content_type="text/xml",
                charset="utf-8",
            )
        return web.Response(
            text=soap_response(urn, action, result),
            content_type="text/xml",
            charset="utf-8",
        )

    async def handle_event(self, request: web.Request) -> web.Response:
        """极简事件订阅：记录回调地址，状态变化时尽力 NOTIFY"""
        if request.method == "SUBSCRIBE":
            callback = request.headers.get("CALLBACK", "").strip("<>")
            sid = f"uuid:{uuid.uuid4()}"
            timeout = 1800
            if callback:
                self._subscriptions[sid] = (callback, time.time() + timeout)
            return web.Response(
                status=200,
                headers={
                    "SID": sid,
                    "TIMEOUT": f"Second-{timeout}",
                    "CONTENT-TYPE": "text/xml",
                },
            )
        if request.method == "UNSUBSCRIBE":
            sid = request.headers.get("SID", "")
            self._subscriptions.pop(sid, None)
            return web.Response(status=200)
        return web.Response(status=405)

    # ---------------- AVTransport ----------------
    async def _avt_action(self, r: DLNARenderer, action: str, p: dict):
        if not action.startswith("Get"):
            log.info("[%s] DLNA %s state=%s session=%s unit=%s target=%s",
                     r.name, action, r.transport_state, r.uri_token[:8] or "-",
                     p.get("Unit", "-"), p.get("Target", "-"))
        if action == "SetAVTransportURI":
            await r.set_uri(p.get("CurrentURI", ""), p.get("CurrentURIMetaData", ""))
            return {}
        if action == "SetNextAVTransportURI":
            r.next_uri = p.get("NextURI", "")
            r.next_uri_metadata = p.get("NextURIMetaData", "")
            return {}
        if action == "Play":
            if not await r.play(p.get("Speed", "1")):
                raise RuntimeError("play failed")
            return {}
        if action == "Pause":
            await r.pause()
            return {}
        if action == "Stop":
            await r.stop()
            return {}
        if action == "Seek":
            unit = p.get("Unit", "REL_TIME")
            ok = await r.seek(unit, p.get("Target", "0"))
            if not ok:
                raise RuntimeError("seek failed")
            return {}
        if action == "Next":
            await r.player.next()
            return {}
        if action == "Previous":
            await r.player.prev()
            return {}
        if action == "SetPlayMode":
            await r.set_play_mode(p.get("NewPlayMode", "NORMAL"))
            return {}
        if action == "GetTransportInfo":
            return r.transport_info()
        if action == "GetPositionInfo":
            return r.position_info()
        if action == "GetMediaInfo":
            return r.media_info()
        if action == "GetTransportSettings":
            return {"PlayMode": r.play_mode, "RecQualityMode": "NOT_IMPLEMENTED"}
        if action == "GetDeviceCapabilities":
            return {
                "PlayMedia": "NETWORK",
                "RecMedia": "NOT_IMPLEMENTED",
                "RecQualityModes": "NOT_IMPLEMENTED",
            }
        if action == "GetCurrentTransportActions":
            return {"Actions": "Play,Pause,Stop,Seek,Next,Previous"}
        return None

    async def _rc_action(self, r: DLNARenderer, action: str, p: dict):
        if action == "GetVolume":
            return {"CurrentVolume": str(r.volume)}
        if action == "SetVolume":
            try:
                await r.set_volume(int(p.get("DesiredVolume", r.volume)))
            except ValueError:
                pass
            return {}
        if action == "GetMute":
            return {"CurrentMute": "1" if r.mute else "0"}
        if action == "SetMute":
            r.mute = p.get("DesiredMute", "0") in ("1", "true", "True")
            return {}
        if action == "ListPresets":
            return {"CurrentPresetNameList": "FactoryDefaults"}
        if action == "SelectPreset":
            return {}
        return None

    async def _cm_action(self, action: str):
        if action == "GetProtocolInfo":
            return {"Source": "", "Sink": SUPPORTED_PROTOCOLS}
        if action == "GetCurrentConnectionIDs":
            return {"ConnectionIDs": "0"}
        if action == "GetCurrentConnectionInfo":
            return {
                "RcsID": "-1",
                "AVTransportID": "-1",
                "ProtocolInfo": "",
                "PeerConnectionManager": "",
                "PeerConnectionID": "-1",
                "Direction": "Input",
                "Status": "OK",
            }
        return None

    # ---------------- 回调：串联播放引擎 ----------------
    async def _on_set_uri(self, r: DLNARenderer, uri: str, meta: str):
        """收到 URI 后立刻开始后台缓冲，缩短 Play 时的等待

        新的 URI 会让上一个缓冲失效，先释放旧资源。
        """
        self._release_buffer(r)
        if not uri:
            return
        token = uuid.uuid4().hex
        r.uri_token = token
        buf = self.buffers.create(token, uri)

        async def prepare_mp4(session, response, content_type):
            if not _requires_audio_extraction(uri, meta, content_type):
                return False
            try:
                async with asyncio.timeout(15):
                    audio = await RemoteAAC.open(str(response.url), session)
            except (ValueError, KeyError, struct.error, ClientError, EOFError, TimeoutError) as e:
                log.info("[%s] MP4 无法渐进读取，使用完整缓冲: %s", r.name, e)
                return False
            if token != r.uri_token:
                return False
            r.remote_aac = audio
            log.info("[%s] AAC 索引就绪，可渐进播放 (%ss)", r.name, audio.index.duration)
            return True

        probe = prepare_mp4 if _requires_audio_extraction(uri, meta, "") else None
        r.download_task = asyncio.create_task(buf.start_download(prepare_mp4=probe))

    def audio_for_session(self, token):
        return next((r.remote_aac for r in self.renderers.values() if r.uri_token == token), None)

    async def _play_remote_aac(self, r, offset):
        index = r.remote_aac.index
        if offset < 0 or index.start(offset) >= index.boundaries[-1]:
            return False
        url = f"{self.config.base_url()}/cache/{r.uri_token}/{offset}.aac"
        return await self._deliver(r, url, index.duration - offset)

    async def _on_play(self, r: DLNARenderer) -> bool:
        if r.remote_aac:
            return await self._play_remote_aac(r, 0)
        token = getattr(r, "uri_token", "")
        buf = self.buffers.get(token) if token else None
        if buf is None:
            # Stop 或缓存过期后再次 Play，重新识别媒体类型。
            await self._on_set_uri(r, r.uri, r.uri_metadata)
            token = r.uri_token
            buf = self.buffers.get(token)
            if buf is None:
                return False

        await buf.wait_for_completion()
        if r.remote_aac and token == r.uri_token:
            return await self._play_remote_aac(r, 0)
        if token != r.uri_token or not buf.ok():
            log.error(f"[{r.name}] 缓冲失败，放弃播放")
            return False

        path = self.media.save_buffer(token, bytes(buf.data), uri=r.uri, content_type=buf.content_type)
        extract = _requires_audio_extraction(r.uri, r.uri_metadata, buf.content_type)
        if extract:
            path = await self.media.copy_buffer_audio(path)
            if not path:
                return False
        elif not path.endswith(".flac") and r.player.speaker.needs_conversion():
            path = await self.media.convert_buffer(path) or path
        duration = await self.media.dlna_duration(path)
        if token != r.uri_token:
            self._delete_token_files(token)
            return False
        url = f"{self.config.base_url()}/cache/{os.path.basename(path)}"
        return await self._deliver(r, url, duration)

    async def _deliver(self, r: DLNARenderer, url: str, duration: int) -> bool:
        r.duration = r.remote_aac.index.duration if r.remote_aac else duration or 0
        token = r.uri_token

        def finished():
            if r.uri_token == token:
                r.transport_state = TRANSPORT_STATE_STOPPED
                r.offset = 0
                r.track_started = 0.0
                self._release_buffer(r)

        item = QueueItem(
            name=r.name or "DLNA",
            url=url,
            duration=duration or 0,
            source="dlna",
            single_use=True,
            on_finished=finished,
        )
        await r.player.play_items([item])
        return r.player.state == "playing"

    async def _on_stop(self, r: DLNARenderer, device_already_stopped: bool):
        url = r.player.discard_source("dlna")
        self._release_buffer(r)
        if url:
            if device_already_stopped:
                r.player.controller.kill(url)
            else:
                await r.player.controller.stop(url)

    # ---------------- 资源回收 ----------------
    def _release_buffer(self, r: DLNARenderer):
        """播放结束/停止/切换音源时释放缓冲与磁盘临时文件"""
        token = getattr(r, "uri_token", "")
        if not token:
            return
        if r.remote_aac:
            r.remote_aac.closed = True
            r.remote_aac = None
        if r.download_task:
            r.download_task.cancel()
            r.download_task = None
        self.buffers.release(token)
        r.uri_token = ""
        self._delete_token_files(token)

    def _delete_token_files(self, token: str):
        """删除与该 token 相关的所有缓存文件（含转码与 seek 产物）"""
        root = self.config.cache_dir
        try:
            for name in os.listdir(root):
                if token in name:
                    with contextlib.suppress(OSError):
                        os.remove(os.path.join(root, name))
        except OSError:
            pass

    async def _on_seek(self, r: DLNARenderer, offset: int) -> bool:
        """从偏移处重新投递；视频仍使用原音轨。"""
        if r.remote_aac:
            return await self._play_remote_aac(r, offset)
        token = getattr(r, "uri_token", "")
        buf = self.buffers.get(token) if token else None
        if buf is None:
            return False
        await buf.wait_for_completion()
        if r.remote_aac and token == r.uri_token:
            return await self._play_remote_aac(r, offset)
        if token != r.uri_token or not buf.ok():
            return False
        src = self.media.save_buffer(token, bytes(buf.data), uri=r.uri, content_type=buf.content_type)
        if src.endswith(".flac") or _requires_audio_extraction(r.uri, r.uri_metadata, buf.content_type):
            out = await self.media.copy_buffer_audio(src, offset)
        else:
            out = await self._ffmpeg_seek(src, offset)
        duration = await self.media.dlna_duration(out) if out else 0
        if token != r.uri_token:
            self._delete_token_files(token)
            return False
        if not out:
            return False
        url = f"{self.config.base_url()}/cache/{os.path.basename(out)}"
        return await self._deliver(r, url, duration)

    async def _ffmpeg_seek(self, src: str, offset: int) -> str | None:
        out = src.rsplit(".", 1)[0] + f"_seek{offset}.mp3"
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error", "-protocol_whitelist", "file",
            "-ss", str(offset), "-i", src,
            "-map", "0:a:0", "-vn", "-ac", "2", "-codec:a", "libmp3lame", "-b:a", "192k", out,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        _, err = await proc.communicate()
        if proc.returncode != 0:
            log.error(f"seek 转码失败: {err.decode(errors='ignore')[:200]}")
            return None
        return out

    async def _on_volume(self, r: DLNARenderer, volume: int):
        await r.player.set_volume(volume)

    # ---------------- 状态同步 ----------------
    def _status_interval(self) -> float:
        """状态核对间隔（秒）

        没接 HA 时 10s：与 Player 的 5s 错开，减少对小米接口的重复查询。
        接 HA 后读的是 HA 自己维护的状态，且与 Player 共用同一份 TTL 缓存
        （两处读取会合并成一次请求），所以只需关心"多久发现音箱停了"，
        直接跟 HA 状态读取间隔对齐即可。
        """
        if any(r.player.controller.ha_active for r in self.renderers.values()):
            return max(1.0, self.config.ha_poll_sec)
        return 10.0

    async def _poll_states(self):
        """定期核对音箱真实状态，修正 DLNA 状态漂移

        状态本身由 controller.get_status() 提供（配了 HA 实体就是读 HA，
        否则读小米 API），这里只负责把结论落到 DLNA 的传输状态上。
        """
        try:
            while True:
                await asyncio.sleep(self._status_interval())
                for r in self.renderers.values():
                    try:
                        if not r.is_playing() or time.time() - r.track_started < 10:
                            continue
                        ctl = r.player.controller
                        token, started = r.uri_token, r.track_started
                        st = await ctl.get_status()
                        if (r.command_lock.locked() or not r.is_playing()
                                or (token, started) != (r.uri_token, r.track_started)):
                            continue
                        # HA 看不到这条流的播放状态时，它的 idle 说明不了什么
                        if (st.get("status") in (MI_STATUS_PAUSED, MI_STATUS_STOPPED)
                                and st.get("state") in (None, "paused", "idle", "off", "standby")
                                and ctl.status_trusted):
                            async with r.command_lock:
                                log.info(f"[{r.name}] 音箱已暂停或停止，结束 DLNA 投放")
                                await r.stop(device_already_stopped=True)
                    except Exception:
                        continue
                self._purge_subscriptions()
        except asyncio.CancelledError:
            pass

    def _purge_subscriptions(self):
        """清理过期的事件订阅，避免长期累积"""
        now = time.time()
        for sid, (_, expire) in list(self._subscriptions.items()):
            if expire < now:
                self._subscriptions.pop(sid, None)
