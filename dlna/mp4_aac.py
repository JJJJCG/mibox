"""按 MP4 样本表提供可随机读取的 ADTS 音轨，不下载完整视频。"""

import asyncio
import bisect
import re
import struct
from array import array
from collections import OrderedDict
from dataclasses import dataclass

import aiohttp


_BLOCK = 512 * 1024
_MAX_INDEX = 16 * 1024 * 1024
_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050,
          16000, 12000, 11025, 8000, 7350)


def _boxes(data):
    pos = 0
    while pos < len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        header = 8
        if size == 1:
            size, = struct.unpack_from(">Q", data, pos + 8)
            header = 16
        elif size == 0:
            size = len(data) - pos
        if size < header or pos + size > len(data):
            raise ValueError("无效的 MP4 box 长度")
        yield kind, data[pos + header:pos + size]
        pos += size


def _child(data, kind):
    for name, payload in _boxes(data):
        if name == kind:
            return payload
    raise ValueError(f"没有 {kind!r}")


def _descriptor(data, expected):
    if not data or data[0] != expected:
        raise ValueError("不支持的 ES 描述符")
    size = 0
    for pos in range(1, min(len(data), 5)):
        size = (size << 7) | (data[pos] & 127)
        if data[pos] < 128:
            if pos + 1 + size > len(data):
                break
            return data[pos + 1:pos + 1 + size]
    raise ValueError("无效的 ES 描述符")


@dataclass
class AudioIndex:
    positions: array     # 每帧在源视频中的起始字节
    boundaries: array    # 每个 ADTS 帧的起始字节，含末尾哨兵
    rate_index: int
    channels: int

    @property
    def duration(self):
        rate = _RATES[self.rate_index]
        return ((len(self.positions) * 1024) + rate - 1) // rate

    def start(self, seconds):
        frame = min(len(self.positions), seconds * _RATES[self.rate_index] // 1024)
        return self.boundaries[frame]

    def header(self, size):
        return bytes((0xff, 0xf1, 0x40 | self.rate_index << 2 | self.channels >> 2,
                      (self.channels & 3) << 6 | size >> 11, (size >> 3) & 255,
                      ((size & 7) << 5) | 31, 0xfc))


def _audio_index(moov, file_size):
    # 仅处理常见、未加密、非分片的 AAC-LC。其它文件交回 FFmpeg。
    view = memoryview(moov)
    if any(kind == b"mvex" for kind, _ in _boxes(view)):
        raise ValueError("分片 MP4 使用完整缓冲")
    for kind, track in _boxes(view):
        if kind != b"trak":
            continue
        mdia = _child(track, b"mdia")
        if _child(mdia, b"hdlr")[8:12] == b"soun":
            break
    else:
        raise ValueError("没有音轨")
    tables = dict(_boxes(_child(_child(mdia, b"minf"), b"stbl")))
    # 此读取器使用连续的 AAC 帧时间轴。剪辑、变速或延时轨交由原解封装器。
    for kind, edits in _boxes(track):
        if kind == b"edts":
            elst = _child(edits, b"elst")
            if struct.unpack_from(">I", elst, 4)[0] != 1:
                raise ValueError("多段编辑时间轴")
            layout = ">Qqi" if elst[0] == 1 else ">Iii"
            _, media_start, speed = struct.unpack_from(layout, elst, 8)
            if not 0 <= media_start <= 1024 or speed != 65536:
                raise ValueError("非连续音频时间轴")
    stsd = tables[b"stsd"]
    if struct.unpack_from(">I", stsd, 4)[0] != 1:
        raise ValueError("音轨包含多个编码配置")
    entry = _child(stsd[8:], b"mp4a")
    if entry[8:10] != b"\x00\x00":
        raise ValueError("不支持的音频样本条目")
    es = _descriptor(_child(entry[28:], b"esds")[4:], 3)
    if len(es) < 3 or es[2] & 0xe0:
        raise ValueError("不支持的 ES 标记")
    decoder = _descriptor(es[3:], 4)
    if not decoder or decoder[0] != 0x40:
        raise ValueError("不是 MPEG-4 AAC")
    config, = struct.unpack_from(">H", _descriptor(decoder[13:], 5))
    rate = (config >> 7) & 15
    channels = (config >> 3) & 15
    if config >> 11 != 2 or rate >= len(_RATES) or not 1 <= channels <= 7 or config & 7:
        raise ValueError("不支持的 AAC 配置")

    default_size, count = struct.unpack_from(">II", tables[b"stsz"], 4)
    if not 0 < count <= 2_000_000 or (not default_size and len(tables[b"stsz"]) != 12 + 4 * count):
        raise ValueError("无效的 AAC 样本表")
    sizes = tables[b"stsz"]
    mdhd = _child(mdia, b"mdhd")
    timescale, = struct.unpack_from(">I", mdhd, 20 if mdhd[0] == 1 else 12)
    samples = 0
    for n, delta in struct.iter_unpack(">II", tables[b"stts"][8:]):
        samples += n
        if delta * _RATES[rate] != 1024 * timescale and not (samples == count and n == 1):
            raise ValueError("非标准 AAC 帧时长")
    if samples != count:
        raise ValueError("音轨时间表不完整")
    # stsc 描述「从哪个 chunk 开始，每个 chunk 含多少帧」。
    runs = iter(struct.iter_unpack(">III", tables[b"stsc"][8:]))
    upcoming = next(runs, None)
    if not upcoming or upcoming[0] != 1:
        raise ValueError("没有首个 chunk 映射")
    offsets = (struct.iter_unpack(">Q", tables[b"co64"][8:]) if b"co64" in tables
               else struct.iter_unpack(">I", tables[b"stco"][8:]))
    positions, boundaries = array("Q"), array("Q", [0])
    per_chunk = 0
    for chunk, (pos,) in enumerate(offsets, 1):
        if upcoming and chunk == upcoming[0]:
            _, per_chunk, description = upcoming
            upcoming = next(runs, None)
            if not per_chunk or description != 1 or (upcoming and upcoming[0] <= chunk):
                raise ValueError("无效的 chunk 映射")
        for _ in range(per_chunk):
            i = len(positions)
            if i >= count:
                raise ValueError("多余的 AAC 样本")
            size = default_size or struct.unpack_from(">I", sizes, 12 + 4 * i)[0]
            if not 0 < size <= 8184 or pos + size > file_size:
                raise ValueError("无效的 AAC 帧")
            positions.append(pos)
            boundaries.append(boundaries[-1] + 7 + size)
            pos += size
    if len(positions) != count or upcoming:
        raise ValueError("AAC 样本不完整")
    return AudioIndex(positions, boundaries, rate, channels)


class RemoteAAC:
    """同一投放共享少量源文件数据块，每个 HTTP 读取器有独立游标。"""

    def __init__(self, url):
        self.url = url
        self.size = 0
        self.validator = None
        self.blocks = OrderedDict()
        self.lock = asyncio.Lock()
        self.closed = False
        self.index: AudioIndex
        self.intro = b""

    async def _fetch_block(self, session, start):
        end = start + _BLOCK - 1
        headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
        if self.validator:
            headers["If-Range"] = self.validator
        async with session.get(self.url, headers=headers) as resp:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", resp.headers.get("Content-Range", ""))
            if resp.status != 206 or not match or resp.headers.get("Content-Encoding", "identity") != "identity":
                raise ValueError("源站不支持按字节读取")
            first, last, total = map(int, match.groups())
            if (first != start or last != min(end, total - 1) or last < start
                    or (self.size and self.size != total)):
                raise ValueError("源站返回的字节范围不一致")
            data = await resp.content.readexactly(last - first + 1)
            if not self.size:
                self.size = total
                etag = resp.headers.get("ETag", "")
                self.validator = etag if etag.startswith('"') else resp.headers.get("Last-Modified")
            return data

    async def _block(self, session, start):
        async with self.lock:
            if self.closed:
                raise ValueError("投放已结束")
            if start in self.blocks:
                self.blocks.move_to_end(start)
                return self.blocks[start]
            try:
                data = await self._fetch_block(session, start)
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, EOFError, TimeoutError):
                if self.closed:
                    raise
                data = await self._fetch_block(session, start)
            if len(self.blocks) >= 4:
                self.blocks.popitem(last=False)
            self.blocks[start] = data
            return data

    async def _read(self, session, pos, size):
        parts = []
        while size:
            start = pos // _BLOCK * _BLOCK
            block = await self._block(session, start)
            part = block[pos - start:pos - start + size]
            if not part:
                raise ValueError("源文件提前结束")
            parts.append(part)
            pos += len(part)
            size -= len(part)
        return b"".join(parts)

    @classmethod
    async def open(cls, url, session):
        source = cls(url)
        pos = 0
        for _ in range(128):
            header = await source._read(session, pos, 8)
            size, kind = struct.unpack(">I4s", header)
            length = 8
            if size == 1:
                size, = struct.unpack(">Q", await source._read(session, pos + 8, 8))
                length = 16
            if size < length or pos + size > source.size:
                raise ValueError("无效的顶层 MP4 box")
            if kind == b"moov":
                if size > _MAX_INDEX:
                    raise ValueError("MP4 索引过大")
                moov = await source._read(session, pos + length, size - length)
                source.index = await asyncio.to_thread(_audio_index, moov, source.size)
                # 先准备好前两秒。音箱读这段时，长连接即可接着提取后面的帧。
                last = source.index.start(2) - 1
                source.intro = b"".join([data async for data in source._packets(session, 0, last)])
                return source
            pos += size
            if pos >= source.size:
                break
        raise ValueError("未找到普通 MP4 音轨索引")

    async def chunks(self, first, last):
        if first < len(self.intro) and not self.closed:
            end = min(last + 1, len(self.intro))
            yield self.intro[first:end]
            first = end
        if first > last or self.closed:
            return
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async for data in self._packets(session, first, last):
                yield data

    async def _packets(self, session, first, last):
        index = self.index
        frame = bisect.bisect_right(index.boundaries, first) - 1
        output = bytearray()
        while not self.closed and first <= last:
            begin, end = index.boundaries[frame], index.boundaries[frame + 1]
            size = end - begin
            payload = await self._read(session, index.positions[frame], size - 7)
            packet = index.header(size) + payload
            output.extend(packet[first - begin:min(end, last + 1) - begin])
            first = end
            frame += 1
            if len(output) >= 16 * 1024 or first > last:
                yield bytes(output)
                output.clear()
