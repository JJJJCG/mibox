"""媒体服务：URL 生成、时长探测、按需转码与缓存

音箱播放的都是 HTTP URL（由音箱自己拉取），因此本模块负责把本地文件
变成"能被音箱直接吃的 URL"，并在必要时先转码。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import subprocess
import time
import uuid
from urllib.parse import quote, unquote

from .config import Config, Speaker
from .const import BROWSER_PLAY_FORMATS, DIRECT_PLAY_FORMATS

log = logging.getLogger("mibox")

# 歌手/专辑标签在不同容器里键名各不相同：ID3 是 TPE1、MP4 是 ©ART、ASF 是
# Author、Vorbis 与 APEv2 用小写的 artist/Artist。这里按优先级逐个试。
_ARTIST_KEYS = (
    "artist", "TPE1", "ARTIST", "Author", "\xa9ART",
    "albumartist", "album_artist", "TPE2", "WM/AlbumArtist",
)
_ALBUM_KEYS = ("album", "TALB", "ALBUM", "WM/AlbumTitle", "\xa9alb")

# FFprobe codec_name -> (音频扩展名, FFmpeg 封装器)。AAC 使用 ADTS，
# 避免让音箱再解析 MP4 容器。
_COPY_FORMATS = {
    "aac": ("aac", "adts"), "mp3": ("mp3", "mp3"),
    "flac": ("flac", "flac"), "opus": ("ogg", "ogg"),
    "vorbis": ("ogg", "ogg"), "alac": ("m4a", "ipod"),
    "pcm_s16le": ("wav", "wav"), "pcm_s24le": ("wav", "wav"),
    "pcm_s32le": ("wav", "wav"), "pcm_u8": ("wav", "wav"),
}


def _first_text(tags, keys) -> str:
    """从标签里按 keys 顺序取第一个非空值，统一成字符串"""
    if not tags:
        return ""
    for k in keys:
        try:
            v = tags.get(k)
        except Exception:
            continue
        if v is None:
            continue
        # ID3 返回的是帧对象，正文在 .text 里
        if hasattr(v, "text"):
            v = v.text
        if isinstance(v, (list, tuple)):
            v = v[0] if v else ""
        s = str(v).strip()
        if s:
            return s
    return ""


class MediaService:
    def __init__(self, config: Config):
        self.config = config
        os.makedirs(config.cache_dir, exist_ok=True)

    # ---------------- URL ----------------
    def music_url(self, rel_path: str) -> str:
        """本地音乐文件的对外 URL（rel_path 相对 music_path）"""
        return f"{self.config.base_url()}/music/{quote(rel_path)}"

    def proxy_url(self, token: str) -> str:
        """DLNA 推送内容的缓冲代理 URL"""
        return f"{self.config.base_url()}/proxy/{token}"

    # ---------------- 浏览器（本机播放） ----------------
    @staticmethod
    def browser_playable(abs_path: str) -> bool:
        """浏览器能否直接解码这个文件"""
        ext = os.path.splitext(abs_path)[1].lstrip(".").lower()
        return ext in BROWSER_PLAY_FORMATS

    async def ensure_browser_playable(self, abs_path: str) -> str:
        """本地播放用的可播路径：能直解就返回空串，否则转码后返回缓存文件路径

        返回空串表示"直接用原文件"，调用方据此拼 /music/ 地址。
        """
        if self.browser_playable(abs_path):
            return ""
        return await self._transcode(abs_path) or ""

    async def browser_url(self, song) -> str:
        """浏览器直连同源地址，避免音箱断流影响本机与其他标签页。"""
        if not self.browser_playable(song.path):
            cache = await self.ensure_browser_playable(song.path)
            if cache:
                return "/browser/cache/" + quote(os.path.basename(cache))
        return "/browser/music/" + quote(song.rel)

    # ---------------- 元数据 ----------------
    def get_meta(self, abs_path: str) -> dict:
        """一次读时长 + 歌手/专辑，返回 {"duration","artist","album"}

        mutagen 只读文件头，不整file解码，所以这里顺手把标签一起取了，
        避免为了时长和歌手把同一个文件开两遍。任何异常都退化成空值。
        """
        meta = {"duration": 0, "artist": "", "album": ""}
        try:
            from mutagen import File
        except Exception as e:  # 缺依赖时不影响播放
            log.debug(f"未安装 mutagen，跳过元数据: {e}")
            return meta

        f = None
        for kw in ({"easy": True}, {}):
            try:
                f = File(abs_path, **kw)
            except Exception:
                f = None
            if f is not None:
                break
        if f is None:
            return meta

        try:
            info = getattr(f, "info", None)
            if info is not None:
                meta["duration"] = int(info.length)
        except Exception:
            pass

        tags = getattr(f, "tags", None)
        meta["artist"] = _first_text(tags, _ARTIST_KEYS)
        meta["album"] = _first_text(tags, _ALBUM_KEYS)

        # easy 模式个别容器（APE/WMA 等）拿不到，用原始标签再试一轮
        if not meta["artist"] or not meta["album"]:
            try:
                raw = File(abs_path)
                raw_tags = getattr(raw, "tags", None) if raw is not None else None
                if raw_tags:
                    if not meta["artist"]:
                        meta["artist"] = _first_text(raw_tags, _ARTIST_KEYS)
                    if not meta["album"]:
                        meta["album"] = _first_text(raw_tags, _ALBUM_KEYS)
            except Exception:
                pass

        return meta

    def get_duration(self, abs_path: str) -> int:
        """返回秒，失败返回 0"""
        return self.get_meta(abs_path)["duration"]

    # ---------------- 转码 ----------------
    def needs_conversion(self, speaker: Speaker, abs_path: str) -> bool:
        ext = os.path.splitext(abs_path)[1].lstrip(".").lower()
        if ext in DIRECT_PLAY_FORMATS:
            return False
        return speaker.needs_conversion(ext)

    async def ensure_playable(self, speaker: Speaker, abs_path: str) -> str:
        """返回可直接投递给音箱的 URL，必要时先转码。

        转码产物按 "路径 + 型号" 哈希缓存，同名文件不重复转。
        """
        if not self.needs_conversion(speaker, abs_path):
            rel = os.path.relpath(abs_path, self.config.music_path)
            return self.music_url(rel)

        cache = await self._transcode(abs_path)
        if cache is None:
            # 转码失败就退回原文件，让音箱自己决定能不能播
            rel = os.path.relpath(abs_path, self.config.music_path)
            return self.music_url(rel)
        return f"{self.config.base_url()}/cache/{os.path.basename(cache)}"

    def _cache_path(self, abs_path: str) -> str:
        key = f"{abs_path}|{os.path.getmtime(abs_path)}|{os.path.getsize(abs_path)}"
        digest = hashlib.md5(key.encode()).hexdigest()
        return os.path.join(self.config.cache_dir, f"{digest}.mp3")

    async def _transcode(self, abs_path: str) -> str | None:
        out = self._cache_path(abs_path)
        if os.path.exists(out) and os.path.getsize(out) > 0:
            return out

        tmp = out + "." + uuid.uuid4().hex + ".part"
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error", "-i", abs_path,
            "-vn", "-codec:a", "libmp3lame", "-b:a", "192k", "-f", "mp3", tmp,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                log.error(f"转码失败 {abs_path}: {stderr.decode(errors='ignore')[:300]}")
                return None
            os.replace(tmp, out)
            log.info(f"转码完成: {os.path.basename(abs_path)} -> {os.path.basename(out)}")
            return out
        except FileNotFoundError:
            log.error("未找到 ffmpeg，无法转码")
            return None
        except Exception as e:
            log.error(f"转码异常: {e}")
            return None
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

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
        return self.get_duration(path)

    def save_buffer(self, token: str, data: bytes) -> str:
        """把已下载完的音频写入缓存并返回本地路径"""
        path = os.path.join(self.config.cache_dir, f"buf_{token}.mp3")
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
        root = self.config.cache_dir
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
