"""GitHub Actions 浏览器测试用的空白容器，只有合成音频和内存音箱。"""

import tempfile
import os
import wave
from pathlib import Path

import uvicorn


def main():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(MIBOX_MUSIC_PATH=tmp, MIBOX_CONF_PATH=tmp, MIBOX_HOSTNAME="127.0.0.1")
        from app import app, state
        from core.config import Speaker
        from core.player import Player
        from playback.local import LocalController

        folder = Path(tmp, "流行")
        folder.mkdir()
        for name in ("晴天", "夜曲"):
            with wave.open(str(folder / f"歌手甲 - {name}.wav"), "wb") as f:
                f.setparams((1, 2, 8000, 0, "NONE", ""))
                f.writeframes(bytes(16000 * 30))
        state.library.create_playlist("通勤")
        sp = Speaker(did="test", name="客厅")
        state.players[sp.did] = Player(sp, LocalController(sp), state.config, state.media)
        uvicorn.run(app, host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
