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
import uuid
from pathlib import Path
from urllib.parse import quote
from weakref import WeakValueDictionary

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
        self._encode_locks = WeakValueDictionary()
        os.makedirs(config.cache_dir, exist_ok=True)

    # ---------------- URL ----------------
    def music_url(self, rel_path: str) -> str:
        """本地音乐文件的对外 URL（rel_path 相对 music_path）"""
        return f"{self.config.base_url()}/music/{quote(rel_path)}"

    # ---------------- 浏览器（本机播放） ----------------
    @staticmethod
    def browser_playable(abs_path: str) -> bool:
        """优先尝试浏览器直解，实际能力以播放结果为准。"""
        ext = os.path.splitext(abs_path)[1].lstrip(".").lower()
        return ext in BROWSER_PLAY_FORMATS

    async def browser_mp3_url(self, song) -> str | None:
        """仅为音乐库内的文件准备兼容版本，不替换音箱播放地址。"""
        # 旧页面也可能主动请求转换。FLAC 连已有的 MP3 缓存也不使用。
        if Path(song.path).suffix.lower() == ".flac":
            return None
        source = Path(song.path).resolve()
        if not source.is_relative_to(Path(self.config.music_path).resolve()) or not source.is_file():
            return None
        cache = await self._transcode(song.path)
        if cache:
            return "/browser/cache/" + quote(os.path.basename(cache))
        return None

    async def browser_url(self, song) -> str:
        """浏览器直连同源地址，避免音箱断流影响本机与其他标签页。"""
        if not self.browser_playable(song.path):
            url = await self.browser_mp3_url(song)
            if url:
                return url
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

        转码产物按路径、修改时间和大小缓存，音箱与浏览器可共享。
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
        # 同一首歌的并发请求只启动一次 FFmpeg，最后一个等待者退出时释放锁。
        lock = self._encode_locks.setdefault(out, asyncio.Lock())
        async with lock:
            return await self._encode_mp3(abs_path, out)

    async def _encode_mp3(self, abs_path: str, out: str) -> str | None:
        if os.path.exists(out) and os.path.getsize(out) > 0:
            return out

        tmp = out + "." + uuid.uuid4().hex + ".part"
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error", "-i", abs_path,
            "-map", "0:a:0", "-vn", "-ar", "44100", "-ac", "2",
            "-codec:a", "libmp3lame", "-b:a", "192k", "-f", "mp3", tmp,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0 or not os.path.isfile(tmp) or not os.path.getsize(tmp):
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
