"""GitHub Actions 浏览器测试用的空白容器，只有合成音频和内存音箱。"""

import asyncio
import os
import subprocess
import tempfile
import wave
from pathlib import Path

import aiohttp
import uvicorn


def main():
    with tempfile.TemporaryDirectory() as tmp:
        music = Path(tmp, "music")
        os.environ.update(MIBOX_MUSIC_PATH=str(music), MIBOX_CONF_PATH=tmp, MIBOX_HOSTNAME="127.0.0.1")
        from app import app, state
        from core.config import Speaker
        from core.player import Player
        from playback.local import LocalController

        class TestSpeaker(LocalController):
            async def play_url(self, url, continue_play=True):
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, headers={"Range": "bytes=0-1"}) as response:
                        if response.status != 206 or len(await response.read()) != 2:
                            return False
                self.pull = asyncio.create_task(self._pull(url))
                return True

            async def _pull(self, url):
                await asyncio.sleep(0.7)
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, headers={"Range": "bytes=0-"}) as response:
                        response.raise_for_status()
                        await response.read()

        folder = music / "流行"
        folder.mkdir(parents=True)
        with wave.open(str(folder / "歌手甲 - 夜曲.wav"), "wb") as f:
            f.setparams((1, 2, 8000, 0, "NONE", ""))
            f.writeframes(bytes(16000 * 30))
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:sample_rate=96000:duration=30", "-sample_fmt", "s32",
                        "-c:a", "flac", str(folder / "歌手甲 - 晴天.flac")], check=True)
        state.library.create_playlist("通勤")
        sp = Speaker(did="test", name="客厅")
        state.players[sp.did] = Player(sp, TestSpeaker(sp), state.config, state.media)
        uvicorn.run(app, host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
