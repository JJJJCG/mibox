"""Classic AirPlay 接收。Shairport Sync 输出 PCM，供音箱以 WAV 或 MP3 读取。"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from pathlib import Path

from core.config import Config
from core.const import NON_LOSSLESS_HARDWARE
from core.player import Player, QueueItem
from .stream import PREBUFFER, LiveStream

log = logging.getLogger("mibox")

# 按 AirPlay 直播解码能力选择格式，音乐接口型号与触屏型号并不相同。
MP3_SCREENS = {"X08C", "X08E", "X8F", "X08A", "X10A", "OH11", "X6A", "X4B",
               "LX04", "L04M", "X8S", "OH27", "OH8"}
GAP_SECONDS = 12.0


class AirPlayReceiver:
    def __init__(self, config: Config, players: dict[str, Player]):
        self.config = config
        self.player = (players.get(config.airplay_did) if config.airplay_did
                       else next(iter(players.values()), None))
        self.name = config.airplay_name.strip() or "MiBox"
        self.audio_format = config.airplay_format
        if self.audio_format == "auto":
            speaker = self.player.speaker if self.player else None
            needs_mp3 = speaker and (
                speaker.force_convert or (speaker.hardware or "").upper() in MP3_SCREENS | NON_LOSSLESS_HARDWARE
            )
            self.audio_format = "mp3" if needs_mp3 else "wav"
        self.hardware = self.player.speaker.hardware if self.player else ""
        self.stream: LiveStream | None = None
        self._task: asyncio.Task | None = None
        self._delivery: asyncio.Task | None = None
        self._children: list[asyncio.subprocess.Process] = []
        self.error = ""

    def status(self):
        stream = self.stream
        return {
            "running": self._task is not None and not self._task.done(),
            "name": self.name,
            "speaker": self.player.speaker.name if self.player else "",
            "streaming": bool(stream and not stream.closed),
            "format": self.audio_format,
            "hardware": self.hardware,
            "peak_db": stream.peak_db if stream else None,
            "direct_url": self.config.airplay_direct_url,
            "received_bytes": stream.received if stream else 0,
            "sent_bytes": stream.sent if stream else 0,
            "clients": stream.clients if stream else 0,
            "error": self.error,
        }

    async def start(self):
        if not self.player:
            self.error = "找不到目标音箱，请检查 AirPlay 配置"
            log.warning(self.error)
            return
        try:
            conf = Path(__file__).with_name("shairport.conf")
            source = await asyncio.create_subprocess_exec(
                "shairport-sync", "-c", str(conf), "-a", self.name,
                "-p", str(self.config.airplay_port), "-o", "stdout",
                stdout=asyncio.subprocess.PIPE)
            self._children.append(source)
            log.info("AirPlay 接收器就绪 · %s → %s (%s) · %s",
                     self.name, self.player.speaker.name, self.hardware, self.audio_format)
            self._task = asyncio.create_task(self._run(source.stdout))
        except (OSError, ValueError) as exc:
            self.error = f"AirPlay 启动失败：{exc}"
            log.warning(self.error)
            await self.stop()

    async def _deliver(self, stream: LiveStream):
        player = self.player
        try:
            if player.end_cast:
                await player.end_cast()
            if stream.closed:
                return
            mode = "URL 直投" if self.config.airplay_direct_url else "普通音频"
            log.info("AirPlay 投递 · 型号 %s · %s · %s · 峰值 %s dBFS",
                     self.hardware, mode, stream.format, stream.peak_db)
            url = f"{self.config.base_url()}/airplay/{stream.token}.{stream.format}"
            item = QueueItem(name=f"AirPlay · {self.name}", url=url, source="airplay",
                             live=True, on_finished=stream.close)
            if not await player.play_items([item]) and player.cur_item is item:
                self.error = "AirPlay 音箱投递失败"
                stream.close(self.error)
                await player.stop()
        except Exception:
            log.exception("AirPlay 投递失败")
            self.error = "AirPlay 音箱投递失败"
            stream.close(self.error)

    async def _finish(self, reason="接收器停止"):
        stream, self.stream = self.stream, None
        if stream is None:
            return
        stream.close(reason)
        if self._delivery:
            self._delivery.cancel()
            with suppress(asyncio.CancelledError):
                await self._delivery
            self._delivery = None
        # 会话结束不能停掉随后点播的歌曲或新的 DLNA 投放。
        item = self.player.cur_item
        if item and item.live and item.on_finished == stream.close:
            await self.player.stop()

    async def _run(self, reader: asyncio.StreamReader):
        carry = b""
        try:
            while True:
                try:
                    if self.stream:
                        timeout = 3.0 if self.stream.closed else GAP_SECONDS
                        async with asyncio.timeout(timeout):
                            data = await reader.read(4096)
                    else:
                        data = await reader.read(4096)
                except asyncio.TimeoutError:
                    carry = b""
                    await self._finish(f"音频输入中断 {timeout:g} 秒")
                    continue
                if not data:
                    self.error = "AirPlay 进程退出，请检查端口、mDNS 和日志"
                    log.warning(self.error)
                    break
                if self.stream is None:
                    self.error = ""
                    self.stream = LiveStream(self.audio_format)
                # 两种输出共用一个 PCM 缓冲，每次写入完整的立体声采样帧。
                data = carry + data
                end = len(data) - len(data) % 4
                data, carry = data[:end], data[end:]
                # 网页停止或手动点歌后，持续到来的旧音频不应重新抢占音箱。
                self.stream.write(data)
                if (not self._delivery and not self.stream.closed
                        and self.stream.buffered >= PREBUFFER):
                    self._delivery = asyncio.create_task(self._deliver(self.stream))
        finally:
            await self._finish(self.error or "接收器停止")
            await self._terminate()

    async def _terminate(self):
        for proc in self._children:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
        for proc in self._children:
            try:
                await asyncio.wait_for(proc.communicate(), 3)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        self._children.clear()

    async def stop(self):
        if self._task:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._finish()
        await self._terminate()
