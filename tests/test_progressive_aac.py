import asyncio
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestServer

from dlna.buffer import BufferManager
from core.media import MediaService
from dlna.media import DLNAMedia
from core.streams import audio_byte_range
from dlna.renderer import DLNARenderer
from dlna.server import DLNAServer


@unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
class ProgressiveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        video = Path(temp.name, "video.mp4")
        await asyncio.to_thread(subprocess.run, [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=24",
            "-f", "lavfi", "-i", "sine", "-t", "30", "-c:v", "mpeg4", "-q:v", "3",
            "-c:a", "aac", str(video),
        ], check=True)
        self.video = video.read_bytes()  # 默认 moov 在文件尾部
        self.reference = subprocess.check_output([
            "ffmpeg", "-v", "error", "-i", str(video), "-map", "0:a:0",
            "-c:a", "copy", "-f", "adts", "pipe:1",
        ])
        self.transferred = 0
        self.range_supported = True

        async def upstream(request):
            header = request.headers.get("Range")
            if not header or not self.range_supported:
                self.transferred += len(self.video)
                return web.Response(body=self.video, content_type="video/mp4")
            first, last = audio_byte_range(header, len(self.video))
            self.transferred += last - first + 1
            return web.Response(body=self.video[first:last+1], status=206, content_type="video/mp4",
                                headers={"Content-Range": f"bytes {first}-{last}/{len(self.video)}"})

        app = web.Application()
        app.router.add_get("/video", upstream)
        self.upstream = TestServer(app)
        await self.upstream.start_server()
        self.addAsyncCleanup(self.upstream.close)
        config = SimpleNamespace(cache_dir=temp.name, base_url=lambda: "http://mibox.test")
        self.server = DLNAServer.__new__(DLNAServer)
        self.server.config = config
        self.server.buffers = BufferManager()
        self.server.media = DLNAMedia(MediaService(config))
        player = SimpleNamespace(volume=10, state="playing", play_items=AsyncMock())
        self.r = DLNARenderer("id", "speaker", player)
        self.r.on_set_uri = self.server._on_set_uri
        self.r.on_play = self.server._on_play
        self.r.on_seek = self.server._on_seek
        self.server.renderers = {"id": self.r}
        self.addCleanup(self.server._release_buffer, self.r)

    async def play(self):
        await self.r.set_uri(str(self.upstream.make_url("/video")))
        await self.r.play()
        await self.r._play_task
        self.assertTrue(self.r.is_playing())

    async def test_read_before_full_download_and_seek(self):
        await self.play()
        audio = self.r.remote_aac
        self.assertIsNotNone(audio)
        self.assertEqual(audio.index.boundaries[-1], len(self.reference))
        first = b"".join([data async for data in audio.chunks(0, 18000)])
        self.assertEqual(first, self.reference[:18001])
        self.assertLess(self.transferred, len(self.video))
        full = b"".join([data async for data in audio.chunks(0, len(self.reference)-1)])
        self.assertEqual(full, self.reference)
        self.r.player.play_items.assert_awaited_once()
        self.assertTrue(await self.r.seek("REL_TIME", "00:00:20"))
        start = audio.index.start(20)
        tail = b"".join([part async for part in audio.chunks(start, len(full)-1)])
        self.assertEqual(tail, full[start:])
        self.assertTrue(self.r.player.play_items.await_args.args[0][0].url.endswith("/20.aac"))
        self.assertEqual(self.r.duration, audio.index.duration)

    async def test_no_range_keeps_whole_file_audio_copy(self):
        self.range_supported = False
        await self.play()
        self.assertIsNone(self.r.remote_aac)
        url = self.r.player.play_items.await_args.args[0][0].url
        output = Path(self.server.config.cache_dir, url.split("/")[-1])
        self.assertEqual(output.read_bytes(), self.reference)

    async def test_fast_start_and_fragmented_mp4(self):
        root = Path(self.server.config.cache_dir)
        for name, flags, progressive in (
            ("front", "+faststart", True),
            ("fragmented", "+frag_keyframe+empty_moov", False),
        ):
            with self.subTest(layout=name):
                path = root / f"{name}.mp4"
                await asyncio.to_thread(subprocess.run, [
                    "ffmpeg", "-v", "error", "-i", str(root / "video.mp4"),
                    "-c", "copy", "-movflags", flags, str(path),
                ], check=True)
                self.video = path.read_bytes()
                await self.play()
                self.assertEqual(self.r.remote_aac is not None, progressive)
                if progressive:
                    self.assertTrue(self.reference.startswith(self.r.remote_aac.intro))
                else:
                    url = self.r.player.play_items.await_args.args[0][0].url
                    self.assertEqual((root / url.split("/")[-1]).read_bytes(), self.reference)
