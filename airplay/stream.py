"""AirPlay 会话的短音频缓冲。各 HTTP 连接独立读取，断开不销毁会话。"""

import asyncio
import logging
import secrets
import struct
from collections import deque

log = logging.getLogger("mibox")

PCM_RATE = 44100
PCM_BYTES_PER_SECOND = PCM_RATE * 4  # 16 位、双声道
MP3_BYTES_PER_SECOND = 192000 // 8


def wav_header():
    # 直播无法预知最终长度，RIFF 头声明较大的音频区，HTTP 传输以流关闭为准。
    size = 0x7FFFFF00
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI", b"RIFF", size + 36, b"WAVE", b"fmt ", 16, 1, 2,
        PCM_RATE, PCM_BYTES_PER_SECOND, 4, 16, b"data", size,
    )


class LiveStream:
    def __init__(self, audio_format: str = "mp3"):
        self.token = secrets.token_urlsafe(18)
        self.format = audio_format
        self.byte_rate = PCM_BYTES_PER_SECOND if audio_format == "wav" else MP3_BYTES_PER_SECOND
        self.chunks = deque()
        self.buffered = 0
        self.sequence = 0
        self.changed = asyncio.Event()
        self.closed = False
        self.received = self.sent = self.clients = self.requests = 0

    def write(self, data: bytes):
        if self.closed or not data:
            return
        self.chunks.append(data)
        self.sequence += 1
        self.received += len(data)
        self.buffered += len(data)
        # 管道每次读取的字节数不固定，按实际音频时长保留约 1.5 秒。
        while self.buffered > self.byte_rate * 1.5 and len(self.chunks) > 1:
            self.buffered -= len(self.chunks.popleft())
        self.changed.set()

    def close(self, reason="手动停止或其他播放源接管"):
        if self.closed:
            return
        self.closed = True
        self.chunks.clear()
        self.buffered = 0
        self.changed.set()
        log.info("AirPlay 会话结束 · %s · %s · 已接收 %d 字节，已发送 %d 字节，共 %d 次取流",
                 reason, self.format, self.received, self.sent, self.requests)

    async def read(self):
        if self.closed:
            return
        cursor = self.sequence - len(self.chunks)
        self.requests += 1
        self.clients += 1
        number = self.requests
        written = 0
        log.info("AirPlay 取流 #%d · %s · 缓冲 %d 字节", number, self.format, self.buffered)
        try:
            # 每次重连都需要从新的 WAV 文件头开始，包括同一地址的二次探测。
            if self.format == "wav":
                yield wav_header()
            while not self.closed:
                if cursor == self.sequence:
                    self.changed.clear()
                    if self.format == "wav":
                        try:
                            async with asyncio.timeout(0.5):
                                await self.changed.wait()
                        except TimeoutError:
                            if not self.closed and cursor == self.sequence:
                                # 输入短暂停顿时维持音箱连接，静音不计入实际音频字节数。
                                yield bytes(PCM_BYTES_PER_SECOND // 2)
                    else:
                        await self.changed.wait()
                    continue
                oldest = self.sequence - len(self.chunks)
                cursor = max(cursor, oldest)
                data = self.chunks[cursor - oldest]
                cursor += 1
                yield data
                written += len(data)
                self.sent += len(data)
                if written - len(data) < self.byte_rate <= written:
                    log.info("AirPlay 取流 #%d 已发送 1 秒音频 · %d 字节", number, written)
        finally:
            self.clients -= 1
            log.info("AirPlay 取流 #%d 断开 · 已发送 %d 字节", number, written)
