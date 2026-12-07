import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.media import MediaService


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
class AudioCopyTests(unittest.IsolatedAsyncioTestCase):
    async def test_aac_packets_survive_play_and_seek(self):
        with tempfile.TemporaryDirectory() as cache:
            media = MediaService(SimpleNamespace(cache_dir=cache))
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
