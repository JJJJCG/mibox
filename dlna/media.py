"""投放缓冲、音轨提取、转码与临时文件清理。"""

import asyncio
import logging
import os
import subprocess
import time
import uuid
from urllib.parse import unquote, urlsplit

from core.media import MediaService

log = logging.getLogger("mibox")

# FFprobe codec_name -> (音频扩展名, FFmpeg 封装器)。AAC 使用 ADTS，
# 避免让音箱再解析 MP4 容器。
_COPY_FORMATS = {
    "aac": ("aac", "adts"), "mp3": ("mp3", "mp3"),
    "flac": ("flac", "flac"), "opus": ("ogg", "ogg"),
    "vorbis": ("ogg", "ogg"), "alac": ("m4a", "ipod"),
    "pcm_s16le": ("wav", "wav"), "pcm_s24le": ("wav", "wav"),
    "pcm_s32le": ("wav", "wav"), "pcm_u8": ("wav", "wav"),
}


class DLNAMedia:
    def __init__(self, media: MediaService):
        self.media = media

    # ---------------- 缓冲代理（DLNA 用） ----------------
    async def dlna_duration(self, path: str) -> int:
        if path.endswith(".aac"):
            # ADTS 没有总时长字段。按包走到末尾取时间戳，避免 VBR 音轨
            # 按文件大小和估计码率计算时长，导致播完后很久才停或提前截断。
            progress = await self._run_buffer_tool([
                "ffmpeg", "-v", "error", "-nostats", "-progress", "pipe:1",
                "-protocol_whitelist", "file", "-i", path, "-map", "0:a:0",
                "-c:a", "copy", "-f", "null", "-",
            ])
            for line in reversed((progress or b"").splitlines()):
                key, _, value = line.partition(b"=")
                if key == b"out_time_us" and value.isdigit() and int(value) > 0:
                    return (int(value) + 999999) // 1000000
        return self.media.get_duration(path)

    def save_buffer(self, token: str, data: bytes, *, uri="", content_type="") -> str:
        """把已下载完的音频写入缓存并返回本地路径"""
        mime = content_type.partition(";")[0].strip().lower()
        flac = (data.startswith(b"fLaC") or mime in ("audio/flac", "audio/x-flac")
                or unquote(urlsplit(uri).path).lower().endswith(".flac"))
        ext = "flac" if flac else "mp3"
        path = os.path.join(self.media.config.cache_dir, f"buf_{token}.{ext}")
        with open(path, "wb") as f:
            f.write(data)
        return path

    async def copy_buffer_audio(self, src: str, offset: int = 0) -> str | None:
        """只复制第一条音轨，按原始编码选封装；不支持时返回失败。"""
        probe = ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                 "-select_streams", "a:0", "-show_entries", "stream=codec_name",
                 "-of", "default=nw=1:nk=1", src]
        codec_bytes = await self._run_buffer_tool(probe)
        if codec_bytes is None:
            return None
        codec = codec_bytes.decode().strip()
        if codec not in _COPY_FORMATS:
            log.error("无法原样提取音轨: %s", codec or "没有音轨")
            return None
        ext, muxer = _COPY_FORMATS[codec]
        stem = os.path.splitext(src)[0]
        out = f"{stem}_audio_{offset}.{ext}"
        seek = ["-ss", str(offset)] if offset else []
        return await self._write_buffer_audio(
            src, out, [*seek, "-c:a", "copy", "-f", muxer])

    async def convert_buffer(self, src: str) -> str | None:
        """将第一条音轨转成可供音箱播放的 MP3。"""
        out = src.rsplit(".", 1)[0] + "_c.mp3"
        return await self._write_buffer_audio(
            src, out, ["-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", "-f", "mp3"])

    async def _write_buffer_audio(self, src: str, out: str, options: list[str]) -> str | None:
        if os.path.exists(out):
            return out
        tmp = f"{out}.{uuid.uuid4().hex}.part"
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-protocol_whitelist", "file",
               "-i", src, "-map", "0:a:0", "-vn", *options, tmp]
        try:
            if await self._run_buffer_tool(cmd) is None:
                return None
            os.replace(tmp, out)
            return out
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    @staticmethod
    async def _run_buffer_tool(cmd: list[str]) -> bytes | None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            try:
                output, err = await proc.communicate()
            except asyncio.CancelledError:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                await proc.communicate()
                raise
            if proc.returncode != 0:
                log.error("%s 处理缓冲失败: %s", cmd[0], err.decode(errors="ignore")[:200])
                return None
            return output
        except OSError as e:
            log.error("%s 处理缓冲异常: %s", cmd[0], e)
            return None

    # ---------------- 缓存清理 ----------------
    def cleanup_cache(self, max_age_hours: int = 24, max_files: int = 500) -> int:
        """清理 DLNA 推送产生的临时音频

        只清理 buf_*/_seek*/_c.mp3 这类一次性产物；
        本地音乐的转码结果（按内容哈希命名）保留复用，不受影响。
        """
        root = self.media.config.cache_dir
        if not os.path.isdir(root):
            return 0

        now = time.time()
        temps: list[tuple[float, str]] = []

        for name in os.listdir(root):
            p = os.path.join(root, name)
            # 转码中断残留
            if name.endswith(".part"):
                try:
                    if now - os.path.getmtime(p) > 3600:
                        os.remove(p)
                except OSError:
                    pass
                continue
            legacy_mp3 = name.endswith(".mp3") and ("_seek" in name or name.endswith("_c.mp3"))
            if not name.startswith("buf_") and not legacy_mp3:
                continue
            try:
                temps.append((os.path.getmtime(p), p))
            except OSError:
                continue

        removed = 0
        for mtime, p in temps:
            if now - mtime > max_age_hours * 3600:
                try:
                    os.remove(p)
                    removed += 1
                except OSError:
                    pass

        temps = [t for t in temps if os.path.exists(t[1])]
        if len(temps) > max_files:
            temps.sort()
            for _, p in temps[: len(temps) - max_files]:
                try:
                    os.remove(p)
                    removed += 1
                except OSError:
                    pass

        if removed:
            log.info(f"已清理临时缓存 {removed} 个文件")
        return removed
