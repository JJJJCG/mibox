"""Classic AirPlay 接收。Shairport Sync 输出 PCM，供音箱以 WAV 或 MP3 读取。"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import suppress

from core.config import Config
from core.const import NON_LOSSLESS_HARDWARE
from core.player import Player, QueueItem
from .stream import LiveStream

log = logging.getLogger("mibox")

# stdout 的原始格式固定为 44.1 kHz / S16LE / 双声道。
ENCODER = (
    "ffmpeg", "-nostdin", "-loglevel", "error", "-probesize", "32",
    "-analyzeduration", "0", "-f", "s16le", "-ar", "44100", "-ac", "2", "-i", "pipe:0",
    "-c:a", "libmp3lame", "-b:a", "192k", "-reservoir", "0", "-write_xing", "0",
    "-id3v2_version", "0", "-flush_packets", "1", "-f", "mp3", "pipe:1",
)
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
            needs_mp3 = speaker and (speaker.force_convert or speaker.hardware in NON_LOSSLESS_HARDWARE)
            self.audio_format = "mp3" if needs_mp3 else "wav"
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
            cmd = ("shairport-sync", "-c", "/dev/null", "-a", self.name,
                   "-p", str(self.config.airplay_port), "-o", "stdout")
            if self.audio_format == "wav":
                source = await asyncio.create_subprocess_exec(
                    *cmd, stdout=asyncio.subprocess.PIPE)
                self._children.append(source)
                reader = source.stdout
            else:
                read_fd, write_fd = os.pipe()
                try:
                    source = await asyncio.create_subprocess_exec(*cmd, stdout=write_fd)
                    self._children.append(source)
                    encoder = await asyncio.create_subprocess_exec(
                        *ENCODER, stdin=read_fd, stdout=asyncio.subprocess.PIPE)
                    self._children.append(encoder)
                    reader = encoder.stdout
                finally:
                    os.close(read_fd)
                    os.close(write_fd)
            log.info("AirPlay 接收器就绪 · %s → %s · %s",
                     self.name, self.player.speaker.name, self.audio_format)
            self._task = asyncio.create_task(self._run(reader))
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
                if self.audio_format == "wav":
                    # 4 字节是一个立体声采样帧，重连或跳过旧数据后必须保持对齐。
                    data = carry + data
                    end = len(data) - len(data) % 4
                    data, carry = data[:end], data[end:]
                # 网页停止或手动点歌后，持续到来的旧音频不应重新抢占音箱。
                self.stream.write(data)
                if (not self._delivery and not self.stream.closed
                        and self.stream.buffered >= self.stream.byte_rate // 4):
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
