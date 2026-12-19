"""Classic AirPlay 接收。Shairport Sync 处理协议，FFmpeg 把 PCM 编成 MP3 直播流。"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
from collections import deque
from contextlib import suppress

from core.config import Config
from core.player import Player, QueueItem

log = logging.getLogger("mibox")

# stdout 的原始格式固定为 44.1 kHz / S16LE / 双声道。
ENCODER = (
    "ffmpeg", "-nostdin", "-loglevel", "error", "-probesize", "32",
    "-analyzeduration", "0", "-f", "s16le", "-ar", "44100", "-ac", "2", "-i", "pipe:0",
    "-c:a", "libmp3lame", "-b:a", "192k", "-reservoir", "0", "-write_xing", "0",
    "-id3v2_version", "0", "-flush_packets", "1", "-f", "mp3", "pipe:1",
)
GAP_SECONDS = 3.0


class LiveStream:
    """短环形缓冲。允许音箱先探测再重连，慢读者跳到剩余缓冲，不阻塞接收。"""

    def __init__(self):
        self.token = secrets.token_urlsafe(18)
        self.chunks = deque(maxlen=64)
        self.sequence = 0
        self.changed = asyncio.Event()
        self.closed = False

    def write(self, data: bytes):
        if not self.closed:
            self.chunks.append(data)
            self.sequence += 1
            self.changed.set()

    def close(self):
        self.closed = True
        self.chunks.clear()
        self.changed.set()

    async def read(self):
        cursor = self.sequence - len(self.chunks)
        while not self.closed:
            if cursor == self.sequence:
                self.changed.clear()
                await self.changed.wait()
                continue
            oldest = self.sequence - len(self.chunks)
            cursor = max(cursor, oldest)
            yield self.chunks[cursor - oldest]
            cursor += 1


class AirPlayReceiver:
    def __init__(self, config: Config, players: dict[str, Player]):
        self.config = config
        self.player = (players.get(config.airplay_did) if config.airplay_did
                       else next(iter(players.values()), None))
        self.name = config.airplay_name.strip() or "MiBox"
        self.stream: LiveStream | None = None
        self._task: asyncio.Task | None = None
        self._delivery: asyncio.Task | None = None
        self._children: list[asyncio.subprocess.Process] = []
        self.error = ""

    def status(self):
        return {
            "running": self._task is not None and not self._task.done(),
            "name": self.name,
            "speaker": self.player.speaker.name if self.player else "",
            "streaming": bool(self.stream and not self.stream.closed),
            "error": self.error,
        }

    async def start(self):
        if not self.player:
            self.error = "找不到目标音箱，请检查 AirPlay 配置"
            log.warning(self.error)
            return
        try:
            # 直接让两个子进程走管道，Python 只需要处理压缩后的字节流。
            read_fd, write_fd = os.pipe()
            try:
                source = await asyncio.create_subprocess_exec(
                    "shairport-sync", "-c", "/dev/null", "-a", self.name,
                    "-p", str(self.config.airplay_port), "-o", "stdout",
                    stdout=write_fd,
                )
                self._children.append(source)
                encoder = await asyncio.create_subprocess_exec(
                    *ENCODER, stdin=read_fd, stdout=asyncio.subprocess.PIPE,
                )
                self._children.append(encoder)
            finally:
                os.close(read_fd)
                os.close(write_fd)
            self._task = asyncio.create_task(self._run(encoder.stdout))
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
            url = f"{self.config.base_url()}/airplay/{stream.token}.mp3"
            item = QueueItem(name=f"AirPlay · {self.name}", url=url, source="airplay",
                             live=True, on_finished=stream.close)
            if not await player.play_items([item]) and player.cur_item is item:
                self.error = "AirPlay 音箱投递失败"
                await player.stop()
        except Exception:
            log.exception("AirPlay 投递失败")
            self.error = "AirPlay 音箱投递失败"
            stream.close()

    async def _finish(self):
        stream, self.stream = self.stream, None
        if stream is None:
            return
        stream.close()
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
        try:
            while True:
                try:
                    if self.stream:
                        data = await asyncio.wait_for(reader.read(4096), GAP_SECONDS)
                    else:
                        data = await reader.read(4096)
                except asyncio.TimeoutError:
                    await self._finish()
                    continue
                if not data:
                    self.error = "AirPlay 进程退出，请检查端口、mDNS 和日志"
                    log.warning(self.error)
                    break
                if self.stream is None:
                    self.error = ""
                    self.stream = LiveStream()
                    self._delivery = asyncio.create_task(self._deliver(self.stream))
                # 网页停止或手动点歌后，持续到来的旧音频不应重新抢占音箱。
                self.stream.write(data)
        finally:
            await self._finish()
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
