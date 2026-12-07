import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dlna.renderer import DLNARenderer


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
        self.assertEqual(self.renderer.transport_state, "STOPPED")

    async def test_pause_during_preparation_then_resume(self):
        await self.start_play()
        pending = self.renderer._play_task
        await self.renderer.pause()
        self.assertTrue(pending.cancelled())
        self.assertEqual(self.renderer.transport_state, "PAUSED_PLAYBACK")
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
