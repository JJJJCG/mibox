"""持有少量立体声 PCM，每次 HTTP 取流从完整的 WAV 头或 MP3 帧开始。"""

import asyncio
import logging
import math
import secrets
import struct
import time
from collections import deque
from contextlib import aclosing, suppress

log = logging.getLogger("mibox")

PCM_RATE = 44100
PCM_BYTES_PER_SECOND = PCM_RATE * 4
MP3_BYTES_PER_SECOND = 128000 // 8
PREBUFFER = PCM_BYTES_PER_SECOND // 4
SIGNAL_MIN = 8  # 约 -72 dBFS，跳过启动填零和量化噪声
ENCODER = (
    "ffmpeg", "-nostdin", "-loglevel", "error", "-probesize", "32",
    "-analyzeduration", "0", "-f", "s16le", "-ar", "44100", "-ac", "2", "-i", "pipe:0",
    "-c:a", "libmp3lame", "-compression_level", "0", "-b:a", "128k", "-reservoir", "0",
    "-write_xing", "0", "-id3v2_version", "0", "-flush_packets", "1", "-f", "mp3", "pipe:1",
)


def wav_header():
    # 直播无法预知最终长度，HTTP 传输以流关闭为准。
    size = 0x7FFFFF00
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI", b"RIFF", size + 36, b"WAVE", b"fmt ", 16, 1, 2,
        PCM_RATE, PCM_BYTES_PER_SECOND, 4, 16, b"data", size,
    )


class LiveStream:
    def __init__(self, audio_format: str):
        self.token = secrets.token_urlsafe(18)
        self.format = audio_format
        self.chunks = deque()
        self.buffered = self.sequence = 0
        self.changed = asyncio.Event()
        self.closed = False
        self.received = self.sent = self.clients = self.requests = 0
        self.has_signal = False
        self._peak = 0
        self._window_start = time.monotonic()
        self._last_peak = 0
        self._silent_warning = False

    @property
    def peak_db(self):
        """最近一秒左右的 PCM 峰值。没有有效输入时返回空值。"""
        age = time.monotonic() - self._window_start
        peak = max(self._peak, self._last_peak if age < 1 else 0)
        if age > 2 or peak < SIGNAL_MIN:
            return None
        return round(20 * math.log10(peak / 32768), 1)

    def write(self, data: bytes):
        if self.closed or not data:
            return
        self.received += len(data)
        # 镜像只面向小端 amd64。检测在编码之前进行，两个输出格式的读数一致。
        samples = memoryview(data).cast("h")
        peak = max(max(samples), -min(samples))
        now = time.monotonic()
        if now - self._window_start >= 1:
            self._last_peak = self._peak if now - self._window_start < 2 else 0
            self._peak = 0
            self._window_start = now
        self._peak = max(self._peak, peak)
        if not self.has_signal:
            if peak < SIGNAL_MIN:
                if not self._silent_warning and self.received >= 3 * PCM_BYTES_PER_SECOND:
                    log.warning("AirPlay 输入持续静音，等待有效音频。请检查投送端音量和静音状态")
                    self._silent_warning = True
                return
            self.has_signal = True
            log.info("AirPlay 检测到有效 PCM · 输入峰值 %.1f dBFS", self.peak_db)

        self.chunks.append(data)
        self.sequence += 1
        self.buffered += len(data)
        while self.buffered > PCM_BYTES_PER_SECOND * 1.5 and len(self.chunks) > 1:
            self.buffered -= len(self.chunks.popleft())
        self.changed.set()

    def close(self, reason="手动停止或其他播放源接管"):
        if self.closed:
            return
        self.closed = True
        self.chunks.clear()
        self.buffered = 0
        self.changed.set()
        log.info("AirPlay 会话结束 · %s · %s · 接收 PCM %d 字节，已发送 %d 字节，共 %d 次取流",
                 reason, self.format, self.received, self.sent, self.requests)

    async def _pcm(self):
        cursor = self.sequence - len(self.chunks)
        # 先发 250 ms 供解码器起播，后续按采样数发送，避免瞬间灌入整段缓冲。
        deadline = time.monotonic() - PREBUFFER / PCM_BYTES_PER_SECOND
        while not self.closed:
            if cursor == self.sequence:
                self.changed.clear()
                try:
                    async with asyncio.timeout(0.2):
                        await self.changed.wait()
                    continue
                except TimeoutError:
                    if self.closed or cursor != self.sequence:
                        continue
                    data = bytes(PCM_BYTES_PER_SECOND // 5)
            else:
                oldest = self.sequence - len(self.chunks)
                cursor = max(cursor, oldest)
                data = self.chunks[cursor - oldest]
                cursor += 1
            now = time.monotonic()
            if deadline > now:
                await asyncio.sleep(deadline - now)
            if self.closed:
                return
            deadline = max(deadline, now - 0.25) + len(data) / PCM_BYTES_PER_SECOND
            yield data

    async def _mp3(self):
        # 每个取流连接从 PCM 重新编码，重连时绝不会从旧 MP3 帧的中间开始。
        proc = await asyncio.create_subprocess_exec(
            *ENCODER, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)

        async def feed():
            try:
                async with aclosing(self._pcm()) as chunks:
                    async for data in chunks:
                        proc.stdin.write(data)
                        await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

        feeder = asyncio.create_task(feed())
        try:
            while data := await proc.stdout.read(4096):
                yield data
            if not self.closed:
                log.warning("AirPlay MP3 编码器提前退出")
        finally:
            feeder.cancel()
            with suppress(ProcessLookupError):
                if proc.returncode is None:
                    proc.kill()
            await asyncio.gather(feeder, proc.wait(), return_exceptions=True)

    async def read(self):
        if self.closed:
            return
        self.requests += 1
        self.clients += 1
        number = self.requests
        written = 0
        rate = PCM_BYTES_PER_SECOND if self.format == "wav" else MP3_BYTES_PER_SECOND
        log.info("AirPlay 取流 #%d · %s · PCM 缓冲 %d 字节 · 峰值 %s dBFS",
                 number, self.format, self.buffered, self.peak_db)
        try:
            if self.format == "wav":
                yield wav_header()
            async with aclosing(self._pcm() if self.format == "wav" else self._mp3()) as chunks:
                async for data in chunks:
                    if self.closed:
                        return
                    yield data
                    written += len(data)
                    self.sent += len(data)
                    if written - len(data) < rate <= written or written - len(data) < 5 * rate <= written:
                        log.info("AirPlay 取流 #%d 已发送约 %d 秒 · %d 字节 · 输入峰值 %s dBFS",
                                 number, written // rate, written, self.peak_db)
        finally:
            self.clients -= 1
            log.info("AirPlay 取流 #%d 断开 · 已发送 %d 字节", number, written)
