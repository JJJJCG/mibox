import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.media import MediaService
from dlna.media import DLNAMedia


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
class AudioCopyTests(unittest.IsolatedAsyncioTestCase):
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
