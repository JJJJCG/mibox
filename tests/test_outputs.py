"""播放、投屏与语音边界。测试不访问小米或第三方账号。"""

import asyncio
import io
import shutil
import socket
import tempfile
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from airplay.receiver import AirPlayReceiver, ENCODER, LiveStream
from airplay.routes import live_audio
from core.config import Config, Speaker
from core.media import MediaService
from core.player import Player, QueueItem
from core.streams import StreamManager
from library.catalog import MusicLibrary, Song
from library.routes import api_library
from playback.files import speaker_audio
from playback.local import LocalController, LocalPlayer
from playback.routes import api_browser_mp3, api_mirror, api_player_sync, api_start, api_volume
from voice.dispatcher import CommandDispatcher


class OutputTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cfg = Config(hostname="localhost")
        self.cfg.music_path = self.cfg.conf_path = temp.name
        self.media = MediaService(self.cfg)
        sp = Speaker(did="test", name="客厅")
        self.p = Player(sp, LocalController(sp), self.cfg, self.media)
        self.addAsyncCleanup(self.p.close)
        self.songs = [Song(name, str(Path(temp.name, name)), name, "", duration=60)
                      for name in ["one.mp3", "two.mp3"]]
        self.state = SimpleNamespace(player=lambda did: self.p, media=self.media, config=self.cfg,
                                     players={"test": self.p}, streams=StreamManager())
        self.receiver = AirPlayReceiver(self.cfg, {"test": self.p})
        self.addAsyncCleanup(self.receiver.stop)

    def test_default_volume_migration(self):
        with patch.dict("os.environ", {"MIBOX_CONF_PATH": self.cfg.conf_path}):
            path = Path(self.cfg.config_file)
            self.assertEqual(Config.load().default_volume, 20)
            path.write_text('{"default_volume": 38}')
            self.assertEqual(Config.load().default_volume, 20)
            path.write_text('{"default_volume": 16}')
            self.assertEqual(Config.load().default_volume, 16)
            self.cfg.default_volume = 38
            self.cfg.save()
            self.assertEqual(Config.load().default_volume, 38)

    async def test_speaker_volume_initialized_once_and_manual_changes_win(self):
        controller = self.p.controller
        controller.set_volume = AsyncMock(return_value=True)
        await self.p.play_songs(self.songs)
        controller.set_volume.assert_awaited_once_with(20)
        await self.p.next()
        controller.set_volume.assert_awaited_once()
        await self.p.set_volume(0)
        await self.p.prev()
        self.assertEqual(self.p.volume, 0)
        self.assertEqual(controller.set_volume.await_count, 2)
        controller.set_volume.assert_awaited_with(0)

    async def test_preselected_volume_and_local_isolation(self):
        self.p.controller.set_volume = AsyncMock(return_value=True)
        await self.p.set_volume(13)
        await self.p.play_songs(self.songs)
        self.p.controller.set_volume.assert_awaited_once_with(13)
        local = LocalPlayer(self.cfg, self.media)
        self.addAsyncCleanup(local.close)
        local.controller.set_volume = AsyncMock()
        await local.play_songs(self.songs)
        request = Mock(json=AsyncMock(return_value={"volume": 29}))
        with self.assertRaises(HTTPException) as error:
            await api_volume(SimpleNamespace(player=lambda did: local), "local", request)
        self.assertEqual(error.exception.status_code, 400)
        local.controller.set_volume.assert_not_awaited()
        self.assertIsNone(local.status()["volume"])

    async def test_voice_retains_ai_without_music_commands(self):
        bridge = SimpleNamespace(handle=AsyncMock())
        dispatcher = CommandDispatcher(self.cfg, {"test": self.p}, bridge)
        await self.p.play_songs(self.songs)
        for query in ["播放歌曲 two", "随机播放歌单通勤", "上一首", "下一首", "暂停", "问问天气"]:
            await dispatcher.handle("test", query)
        bridge.handle.assert_awaited_with("问问天气")
        self.assertEqual((self.p.index, self.p.play_id, self.p.state), (0, 1, "playing"))

    async def test_search_paginates_without_playing(self):
        lib = MusicLibrary(self.cfg)
        lib.songs = [Song(str(i), "", str(i), "", artist="Band") for i in range(550)]
        results = await api_library(SimpleNamespace(library=lib), q="band", offset=500, limit=200)
        self.assertEqual(results["total"], 550)
        self.assertEqual(len(results["songs"]), 50)
        self.assertEqual(self.p.play_id, 0)

    async def test_mirror_is_read_only_and_replay_changes_id(self):
        await self.p.play_songs(self.songs)
        result = await api_mirror(self.state, "test", 1)
        self.assertEqual(result["url"], "/browser/music/one.mp3")
        self.assertEqual(self.p.index, 0)
        request = Mock(json=AsyncMock(return_value={"event": "ended"}))
        with self.assertRaises(HTTPException):
            await api_player_sync(self.state, "test", request)
        self.p.set_mode("REPEAT_ONE")
        await self.p.next(auto=True)
        self.assertEqual(self.p.play_id, 2)
        with self.assertRaises(HTTPException):
            await api_mirror(self.state, "test", 1)
        await self.p.pause()
        await self.p.resume()
        self.assertEqual(self.p.play_id, 2)
        await self.p.next()
        self.assertEqual((await api_mirror(self.state, "test", 3))["url"], "/browser/music/two.mp3")
        await self.p.stop()
        with self.assertRaises(HTTPException):
            await api_mirror(self.state, "test", 3)

    async def _pull(self, stream, method="GET", byte_range=None):
        _, _, token, name = stream.path.split("/")
        req = SimpleNamespace(method=method, headers={"Range": byte_range})
        return await speaker_audio(self.state, token, name, req)

    async def test_only_first_real_chunk_starts_clock_and_replays_are_isolated(self):
        Path(self.songs[0].path).write_bytes(b"x" * 150000)
        await self.p.play_songs(self.songs)
        stream = self.p.stream
        self.assertTrue(self.p.cur_item.url.endswith(stream.path))
        self.assertEqual((await self._pull(stream, "HEAD")).status_code, 200)
        self.assertEqual((await self._pull(stream, byte_range="bytes=200000-")).status_code, 416)
        for rng in ("bytes=0-1", "bytes=0-1023", "bytes=-8192", "bytes=120000-"):
            response = await self._pull(stream, byte_range=rng)
            self.assertEqual(response.status_code, 206)
            self.assertTrue([data async for data in response.body_iterator])
        self.assertIsNone(stream.first_pull)
        waiting = asyncio.create_task(api_start(self.state, "test", 1))
        await asyncio.sleep(0)
        response = await self._pull(stream, byte_range="bytes=0-")
        self.assertFalse(waiting.done())
        self.assertIsNone(stream.first_pull)
        self.assertTrue([data async for data in response.body_iterator])
        self.assertEqual((await waiting)["source"], "stream")
        origin = stream.first_pull
        retry = await self._pull(stream)
        self.assertTrue([data async for data in retry.body_iterator])
        self.assertEqual(stream.first_pull, origin)
        self.p.set_mode("REPEAT_ONE")
        await self.p.next(auto=True)
        self.assertNotEqual(stream.path, self.p.stream.path)
        self.assertIsNone(self.p.stream.first_pull)
        with self.assertRaises(HTTPException) as err:
            await self._pull(stream)
        self.assertEqual(err.exception.status_code, 404)

    async def test_pull_before_ack_and_resume(self):
        Path(self.songs[0].path).write_bytes(b"x" * 8192)

        async def deliver(url):
            response = await self._pull(self.p.stream)
            self.assertTrue([data async for data in response.body_iterator])
            self.p.stream.first_pull -= 1
            return True

        self.p.controller.play_url = deliver
        await self.p.play_songs(self.songs)
        start = await api_start(self.state, "test", 1)
        self.assertEqual(start["source"], "stream")
        self.assertGreaterEqual(start["position"], 1)
        await self.p.pause()
        self.p.stream.first_pull -= 10
        await self.p.resume()
        self.assertEqual((await api_start(self.state, "test", 1))["source"], "player")
        self.assertLess(self.p.position(), 5)

    async def test_start_timeout_is_final_and_late_callbacks_cannot_switch_song(self):
        await self.p.play_songs(self.songs)
        stream = self.p.stream
        stream.deadline = time.monotonic() + 0.01
        self.assertEqual((await api_start(self.state, "test", 1))["source"], "player")
        stream.mark_started()
        self.assertIsNone(stream.first_pull)
        await self.p.next()
        stream = self.p.stream
        waiting = asyncio.create_task(api_start(self.state, "test", 2))
        await asyncio.sleep(0)
        await self.p.prev()
        stream.mark_started()
        with self.assertRaises(HTTPException) as err:
            await waiting
        self.assertEqual(err.exception.status_code, 409)
        self.assertIsNone(self.p.stream.first_pull)

    async def test_flac_ignores_forced_conversion_and_existing_mp3_cache(self):
        source = Path(self.cfg.music_path, "original.FLAC")
        source.write_bytes(b"fLaC")
        song = Song(source.name, str(source), source.name, "", duration=60)
        Path(self.media._cache_path(song.path)).write_bytes(b"old MP3")
        self.media._transcode = AsyncMock()
        self.p.speaker.hardware = "L05B"
        self.p.speaker.force_convert = True
        await self.p.play_songs([song])
        self.assertEqual(self.p.stream.source, "/music/original.FLAC")
        self.assertEqual((await api_mirror(self.state, "test", 1))["url"], "/browser/music/original.FLAC")
        with self.assertRaises(HTTPException) as err:
            await api_browser_mp3(self.state, "test", 1)
        self.assertEqual(err.exception.status_code, 422)
        self.media._transcode.assert_not_awaited()

    async def test_local_failure_cannot_stop_a_new_track(self):
        local = LocalPlayer(self.cfg, self.media)
        self.addAsyncCleanup(local.close)
        state = SimpleNamespace(player=lambda did: local)
        await local.play_songs(self.songs)
        failed = Mock(json=AsyncMock(return_value={"event": "error", "play_id": 1}))
        await api_player_sync(state, "local", failed)
        self.assertEqual((local.index, local.state), (0, "idle"))
        await local.next()
        await api_player_sync(state, "local", failed)
        self.assertEqual((local.index, local.state), (1, "playing"))

    async def test_browser_compatibility_is_bound_to_current_play(self):
        await self.p.play_songs(self.songs)
        speaker_url = self.p.cur_item.url
        self.media.browser_mp3_url = AsyncMock(return_value="/browser/cache/test.mp3")
        with self.assertRaises(HTTPException):
            await api_browser_mp3(self.state, "test", 0)
        self.media.browser_mp3_url.assert_not_awaited()
        result = await api_browser_mp3(self.state, "test", 1)
        self.assertEqual(result["url"], "/browser/cache/test.mp3")
        self.assertEqual(self.p.cur_item.url, speaker_url)
        self.assertEqual(self.p.play_id, 1)

        async def switched(song):
            await self.p.next()
            return "/browser/cache/old.mp3"

        self.media.browser_mp3_url.side_effect = switched
        with self.assertRaises(HTTPException) as err:
            await api_browser_mp3(self.state, "test", 1)
        self.assertEqual(err.exception.status_code, 409)

    async def test_local_ended_event_is_idempotent(self):
        local = LocalPlayer(self.cfg, self.media)
        self.addAsyncCleanup(local.close)
        state = SimpleNamespace(player=lambda did: local)
        await local.play_songs(self.songs)
        self.assertIsNone(local._timer)
        request = Mock(json=AsyncMock(return_value={"event": "ended", "play_id": 1}))
        for advanced in (True, False):
            result = await api_player_sync(state, "local", request)
            self.assertEqual(result["advanced"], advanced)
        self.assertEqual(local.index, 1)

    async def test_live_session_no_timer_and_cannot_stop_next_source(self):
        receiver = self.receiver
        stream = receiver.stream = LiveStream()
        stream.write(b"mp3")
        await receiver._deliver(stream)
        self.assertIsNone(self.p._timer)
        self.assertIn(stream.token, self.p.cur_item.url)
        self.assertEqual(await anext(stream.read()), b"mp3")
        await self.p.play_songs(self.songs)
        self.assertTrue(stream.closed)
        await receiver._finish()
        self.assertEqual(self.p.state, "playing")
        self.assertEqual(self.p.cur_item.song, self.songs[0])
        stream = receiver.stream = LiveStream()
        await receiver._deliver(stream)
        await self.p.pause()
        self.assertTrue(stream.closed)
        self.assertFalse(self.p.queue)

    async def test_missing_speaker_does_not_fall_back(self):
        self.cfg.airplay_did = "missing"
        receiver = AirPlayReceiver(self.cfg, {"test": self.p})
        await receiver.start()
        self.assertFalse(receiver.status()["running"])
        self.assertTrue(receiver.error)

    def test_airplay_format_selection(self):
        self.assertEqual(self.receiver.audio_format, "wav")
        self.p.speaker.hardware = "L05B"
        self.assertEqual(AirPlayReceiver(self.cfg, self.state.players).audio_format, "mp3")
        self.cfg.airplay_format = "wav"
        self.assertEqual(AirPlayReceiver(self.cfg, self.state.players).audio_format, "wav")

    async def test_airplay_reconnect_after_idle_report_and_input_gap(self):
        receiver = self.receiver
        self.state.airplay = receiver
        pcm = b"\x00\x01\x00\x02" * 22050
        reader = asyncio.StreamReader()
        receiver._task = asyncio.create_task(receiver._run(reader))
        reader.feed_data(pcm[:4095])
        await asyncio.sleep(0)
        self.assertIsNone(self.p.cur_item)
        reader.feed_data(pcm[4095:])
        async with asyncio.timeout(2):
            while not self.p.cur_item:
                await asyncio.sleep(0.01)
        filename = self.p.cur_item.url.rsplit("/", 1)[1]
        self.assertTrue(filename.endswith(".wav"))
        head = await live_audio(self.state, filename, SimpleNamespace(method="HEAD"))
        self.assertNotIn("content-length", head.headers)
        self.assertEqual(head.headers["content-type"], "audio/wav")
        self.p.controller.get_status = AsyncMock(return_value={"status": 0})
        self.p._deliver_at = time.time() - 20
        self.p._poll_interval = lambda: 0.05
        self.p.start_monitor()
        for attempt in (1, 2):
            if attempt == 2:
                await asyncio.sleep(3.1)  # 旧的三秒超时和普通播放器 idle 都会导致 404
                reader.feed_data(pcm)
            response = await live_audio(self.state, filename, SimpleNamespace(method="GET"))
            self.assertEqual(response.status_code, 200)
            chunks = response.body_iterator
            header = await anext(chunks)
            data = await anext(chunks)
            with wave.open(io.BytesIO(header + data), "rb") as audio:
                self.assertEqual((audio.getframerate(), audio.getnchannels(), audio.getsampwidth()),
                                 (44100, 2, 2))
                self.assertEqual(audio.readframes(64), pcm[:256])
            await anext(chunks)
            await chunks.aclose()
            self.assertEqual(receiver.status()["clients"], 0)
            self.assertEqual(receiver.stream.requests, attempt)
            self.assertGreater(receiver.status()["sent_bytes"], 0)
        self.assertEqual(self.p.play_id, 1)
        await self.p.stop()
        with self.assertRaises(HTTPException) as err:
            await live_audio(self.state, filename, SimpleNamespace(method="GET"))
        self.assertEqual(err.exception.status_code, 404)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    async def test_pcm_is_encoded_and_live_url_is_delivered(self):
        self.receiver.audio_format = "mp3"
        proc = await asyncio.create_subprocess_exec(
            *ENCODER, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        mp3, _ = await proc.communicate(bytes(44100 * 4))
        self.assertEqual(proc.returncode, 0)
        self.assertGreater(len(mp3), 16000)
        reader = asyncio.StreamReader()
        self.receiver._task = asyncio.create_task(self.receiver._run(reader))
        reader.feed_data(mp3)
        async with asyncio.timeout(3):
            while not self.p.cur_item:
                await asyncio.sleep(0.01)
        self.assertTrue(self.p.cur_item.live)
        self.assertTrue(self.p.cur_item.url.endswith(".mp3"))
        self.assertEqual(await anext(self.receiver.stream.read()), mp3[:4096])
        await self.receiver.stop()
        self.assertIsNone(self.p.cur_item)

    @unittest.skipUnless(shutil.which("shairport-sync") and shutil.which("ffmpeg"), "requires receiver")
    async def test_classic_receiver_rtsp_and_shutdown(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.cfg.airplay_port = sock.getsockname()[1]
        await self.receiver.start()
        async with asyncio.timeout(8):
            while True:
                self.assertTrue(self.receiver.status()["running"], self.receiver.error)
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", self.cfg.airplay_port)
                    break
                except ConnectionRefusedError:
                    await asyncio.sleep(0.1)
            try:
                writer.write(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n")
                await writer.drain()
                reply = await reader.readuntil(b"\r\n\r\n")
                self.assertIn(b"200 OK", reply)
                self.assertIn(b"ANNOUNCE", reply)
            finally:
                writer.close()
                await writer.wait_closed()
        await self.receiver.stop()
        self.assertFalse(self.receiver.status()["running"])
        self.assertFalse(self.receiver._children)
        self.assertEqual(self.p.play_id, 0)
