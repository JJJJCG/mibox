import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.config import Speaker
from core.media import MediaService
from dlna.buffer import BufferManager
from dlna.media import DLNAMedia
from dlna.renderer import DLNARenderer
from dlna.server import DLNAServer


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
class AudioCopyTests(unittest.IsolatedAsyncioTestCase):
    async def test_flac_is_not_converted_on_play_or_seek(self):
        with tempfile.TemporaryDirectory() as cache:
            source = Path(cache, "original.flac")
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=3",
                "-c:a", "flac", str(source),
            ], check=True)
            config = SimpleNamespace(cache_dir=cache, base_url=lambda: "http://mibox.test")
            server = DLNAServer.__new__(DLNAServer)
            server.config = config
            server.media = DLNAMedia(MediaService(config))
            server.buffers = BufferManager()
            player = SimpleNamespace(volume=20, state="playing", play_items=AsyncMock(),
                                     speaker=Speaker(hardware="L05B", force_convert=True))
            r = DLNARenderer("test", "speaker", player)
            r.uri_token, r.uri = "test", "http://example.test/audio"
            buf = server.buffers.create(r.uri_token, r.uri)
            buf.data.extend(source.read_bytes())
            buf.complete = True
            buf.content_type = "audio/flac"
            self.assertTrue(await server._on_play(r))
            original = Path(cache, player.play_items.await_args.args[0][0].url.rsplit("/", 1)[1])
            self.assertEqual(original.suffix, ".flac")
            self.assertEqual(original.read_bytes(), source.read_bytes())
            self.assertTrue(await server._on_seek(r, 1))
            tail = Path(cache, player.play_items.await_args.args[0][0].url.rsplit("/", 1)[1])
            self.assertEqual(tail.suffix, ".flac")
            self.assertTrue(tail.read_bytes().startswith(b"fLaC"))
            self.assertLess(tail.stat().st_size, original.stat().st_size)
            self.assertFalse(list(Path(cache).glob("*.mp3")))

    async def test_aac_packets_survive_play_and_seek(self):
        with tempfile.TemporaryDirectory() as cache:
            media = DLNAMedia(MediaService(SimpleNamespace(cache_dir=cache)))
            video = Path(cache, "video.mp4")
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:r=2",
                "-f", "lavfi", "-i", "sine", "-t", "3", "-c:v", "mpeg4", "-c:a", "aac",
                str(video),
            ], check=True)
            reference = subprocess.check_output([
                "ffmpeg", "-v", "error", "-i", str(video), "-map", "0:a:0",
                "-c:a", "copy", "-f", "adts", "pipe:1",
            ])
            src = media.save_buffer("test", video.read_bytes())
            full = Path(await media.copy_buffer_audio(src))
            tail = Path(await media.copy_buffer_audio(src, 1)).read_bytes()
            self.assertEqual(full.suffix, ".aac")
            self.assertEqual(full.read_bytes(), reference)
            self.assertTrue(tail)
            self.assertLess(len(tail), len(reference))
            self.assertTrue(reference.endswith(tail))
            # 以实际 AAC 帧计算截止时间，编码器的首尾填充也计入时长。
            frames = int(subprocess.check_output([
                "ffprobe", "-v", "error", "-count_packets", "-select_streams", "a:0",
                "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(full),
            ]))
            self.assertEqual(await media.dlna_duration(str(full)), (frames * 1024 + 44099) // 44100)
