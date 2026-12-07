import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from core.buffer import BufferManager
from core.player import Player
from core.speaker import SpeakerController
from core.streams import StreamManager
from dlna.renderer import DLNARenderer
from dlna.server import DLNAServer
from voice.dispatcher import CommandDispatcher


class PlayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.renderer = DLNARenderer("speaker", "speaker", SimpleNamespace(volume=50))
        self.started = asyncio.Event()
        self.finish = asyncio.Event()

        async def prepare(renderer):
            self.started.set()
            await self.finish.wait()
            return True

        self.renderer.on_play = AsyncMock(side_effect=prepare)
        await self.renderer.set_uri("http://example.test/movie.mp4")

    async def start_play(self):
        self.assertTrue(await asyncio.wait_for(self.renderer.play(), timeout=1))
        await asyncio.wait_for(self.started.wait(), timeout=1)
        self.assertEqual(self.renderer.transport_state, "TRANSITIONING")

    async def test_retries_share_one_delivery(self):
        await self.start_play()
        await self.renderer.play()
        self.finish.set()
        await self.renderer._play_task
        await self.renderer.play()
        self.assertEqual(self.renderer.transport_state, "PLAYING")
        self.renderer.on_play.assert_awaited_once()

    async def test_startup_seek_to_zero_leaves_first_delivery_running(self):
        r = self.renderer
        r.on_seek = AsyncMock(return_value=True)
        self.assertTrue(await r.seek("REL_TIME", "00:00:00"))
        self.assertEqual(r.transport_state, "STOPPED")
        await self.start_play()
        pending = r._play_task
        self.assertTrue(await r.seek("REL_TIME", "00:00:00"))
        self.assertIs(r._play_task, pending)
        self.finish.set()
        await pending
        r.track_started = time.time() - 1.5
        started = r.track_started
        self.assertTrue(await r.seek("REL_TIME", "00:00:00"))
        self.assertEqual(r.track_started, started)
        self.assertTrue(await r.seek("TRACK_NR", "1"))
        self.assertFalse(await r.seek("TRACK_NR", "2"))
        r.on_seek.assert_not_awaited()
        r.on_play.assert_awaited_once()

        # 显式向前跳转，以及稍后回到开头，仍然需要重新投递。
        self.assertTrue(await r.seek("REL_TIME", "00:00:15"))
        r.on_seek.assert_awaited_once_with(r, 15)
        self.assertTrue(await r.seek("REL_TIME", "00:00:00"))
        r.on_seek.assert_awaited_with(r, 0)
        r.track_started = time.time() - 10
        self.assertTrue(await r.seek("REL_TIME", "00:00:00"))
        self.assertEqual(r.on_seek.await_count, 3)

    async def test_replace_uri_joins_old_work_before_releasing_files(self):
        await self.start_play()
        old_task = self.renderer._play_task

        async def release(renderer, uri, metadata):
            self.assertTrue(old_task.cancelled())

        self.renderer.on_set_uri = release
        await self.renderer.set_uri("http://example.test/next.mp4")
        self.assertEqual(self.renderer.transport_state, "STOPPED")

    async def test_stop_while_preparing(self):
        await self.start_play()
        pending = self.renderer._play_task
        await self.renderer.stop()
        self.assertTrue(pending.cancelled())
        self.assertEqual(self.renderer.transport_state, "NO_MEDIA_PRESENT")
        self.assertFalse(await self.renderer.play())

    async def test_pause_during_preparation_requires_new_uri(self):
        await self.start_play()
        pending = self.renderer._play_task
        await self.renderer.pause()
        self.assertTrue(pending.cancelled())
        self.assertEqual(self.renderer.transport_state, "NO_MEDIA_PRESENT")
        self.assertFalse(await self.renderer.play())
        await self.renderer.set_uri("http://example.test/new.mp4")
        self.finish.set()
        await self.renderer.play()
        await self.renderer._play_task
        self.assertEqual(self.renderer.transport_state, "PLAYING")

    async def test_conversion_failure_is_visible_to_control_point(self):
        self.renderer.on_play = AsyncMock(return_value=False)
        await self.renderer.play()
        await self.renderer._play_task
        self.assertEqual(self.renderer.transport_state, "STOPPED")
        self.assertEqual(self.renderer.transport_status, "ERROR_OCCURRED")


class EndOfTrackTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_end_clears_dlna_across_control_paths(self):
        with tempfile.TemporaryDirectory() as cache:
            config = SimpleNamespace(default_volume=50, delay_sec=0, cache_dir=cache,
                                     hostname="localhost", dlna_port=8200)
            speaker = SimpleNamespace(name="OH2", ensure_udn=lambda: "id",
                                      get_dlna_name=lambda: "speaker")
            ctl = Mock()
            ctl.play_url = AsyncMock(return_value=True)
            ctl.stop = AsyncMock()
            player = Player(speaker, ctl, config, None)
            self.addAsyncCleanup(player.close)
            server = DLNAServer(config, {"id": player}, None, BufferManager())
            server.register("id", player)
            r = server.renderers["id"]
            voice = CommandDispatcher(config, {"id": player}, None)
            for action in ("Pause", "Stop", "web pause", "web stop", "暂停播放", "停止播放"):
                with self.subTest(action=action):
                    token = "test"
                    r.uri, r.next_uri = "http://example.test/song", "http://example.test/next"
                    r.uri_metadata = r.next_uri_metadata = "metadata"
                    r.uri_token = token
                    audio = SimpleNamespace(closed=False, index=SimpleNamespace(duration=120))
                    r.remote_aac = audio
                    cache_file = Path(cache, "buf_test.mp3")
                    cache_file.touch()
                    server.buffers.create(token, r.uri)
                    await server._deliver(r, "http://example.test/cache/test/0.aac", 120)
                    r.transport_state = "PLAYING"
                    if action in ("Pause", "Stop"):
                        await server._avt_action(r, action, {})
                    elif action.startswith("web "):
                        await getattr(player, action.split()[1])()
                    else:
                        await voice.handle("id", action)
                    self.assertEqual(r.transport_state, "NO_MEDIA_PRESENT")
                    self.assertEqual(r.media_info()["NrTracks"], "0")
                    self.assertEqual(r.position_info()["TrackMetaData"], "")
                    self.assertFalse(any((r.uri, r.uri_metadata, r.next_uri, r.next_uri_metadata,
                                          r.uri_token, r.duration, r.offset, r.track_started)))
                    self.assertTrue(audio.closed)
                    self.assertIsNone(server.audio_for_session(token))
                    self.assertIsNone(server.buffers.get(token))
                    self.assertFalse(cache_file.exists())
                    self.assertIsNone(player._timer)
                    self.assertIsNone(player.cur_item)
                    self.assertEqual(player.queue, [])
                    self.assertEqual(player._order, [])
                    self.assertFalse(await r.play())
                    await player.resume()
                    ctl.stop.assert_awaited_once()
                    ctl.play_url.assert_awaited_once()
                    ctl.reset_mock()

    async def test_timer_stops_speaker_and_allows_explicit_replay(self):
        with tempfile.TemporaryDirectory() as cache:
            config = SimpleNamespace(default_volume=50, delay_sec=30, cache_dir=cache)
            streams = StreamManager()
            speaker = SimpleNamespace(name="OH2")
            ha = SimpleNamespace(configured=True, stop=AsyncMock(return_value=True))
            ctl = SpeakerController(speaker, None, streams=streams, ha=ha)
            ctl.play_url = AsyncMock(return_value=True)
            player = Player(speaker, ctl, config, None)
            self.addAsyncCleanup(player.close)
            player.set_mode("REPEAT_ONE")
            renderer = DLNARenderer("speaker", "speaker", player)
            server = DLNAServer.__new__(DLNAServer)
            server.config = config
            server.buffers = BufferManager()
            tokens = iter(["first", "second"])

            async def deliver(r):
                token = next(tokens)
                r.uri_token = token
                server.buffers.create(token, r.uri)
                path = Path(cache, f"buf_{token}_audio_0.aac")
                path.touch()
                return await server._deliver(r, f"http://test/cache/{path.name}", 1)

            renderer.on_play = deliver
            await renderer.set_uri("http://test/movie.mp4")
            await renderer.play()
            await renderer._play_task
            url = player.cur_item.url
            await asyncio.wait_for(asyncio.shield(player._timer), timeout=4)
            ha.stop.assert_awaited_once()
            ctl.play_url.assert_awaited_once_with(url)
            self.assertTrue(streams.is_blocked(url))
            self.assertEqual(player.state, "idle")
            self.assertEqual(renderer.transport_state, "STOPPED")
            self.assertFalse(list(Path(cache).iterdir()))

            await renderer.play()
            await renderer._play_task
            self.assertTrue(renderer.is_playing())
            self.assertEqual(ctl.play_url.await_count, 2)
            self.assertFalse(streams.is_blocked(player.cur_item.url))
