"""Actions 容器内的回环测试。使用真实 Shairport、HTTP 服务和解码器，不连接外部设备。"""

import asyncio
import io
import json
import math
import re
import socket
import struct
import time
import unittest
import wave
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import uvicorn
from fastapi import FastAPI
from miservice import MiNAService

from airplay.receiver import AirPlayReceiver
from airplay.routes import router
from airplay.stream import PCM_RATE
from core.config import Config, Speaker
from core.player import Player
from core.speaker import SpeakerController

HOST = "127.0.0.1"
FRAMES = 352
FREQUENCY = PCM_RATE * 4 / FRAMES
# 每个包 4 个周期。立体声同步，L16 在网络上是大端。
TONE = b"".join(struct.pack(">hh", value, value) for value in
                (round(12000 * math.sin(8 * math.pi * i / FRAMES)) for i in range(FRAMES)))


def ntp():
    return int((time.time() + 2208988800) * (1 << 32))


class Timing(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if len(data) == 32 and data[1] == 0xd2:
            reply = struct.pack(">BBH4x8sQQ", 0x80, 0xd3, 7, data[24:], ntp(), ntp())
            self.transport.sendto(reply, addr)


async def send_tone(port):
    loop = asyncio.get_running_loop()
    while True:
        try:
            reader, writer = await asyncio.open_connection(HOST, port)
            break
        except ConnectionRefusedError:
            await asyncio.sleep(0.05)

    async def request(method, seq, headers="", body=b""):
        msg = (f"{method} rtsp://{HOST}/12345 RTSP/1.0\r\nCSeq: {seq}\r\n"
               f"User-Agent: MiBoxTest\r\n{headers}Content-Length: {len(body)}\r\n\r\n")
        writer.write(msg.encode() + body)
        await writer.drain()
        reply = (await reader.readuntil(b"\r\n\r\n")).decode()
        if not reply.startswith("RTSP/1.0 200"):
            raise AssertionError(reply)
        return reply

    timing, _ = await loop.create_datagram_endpoint(Timing, local_addr=(HOST, 0))
    control, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, local_addr=(HOST, 0))
    try:
        await request("ANNOUNCE", 1, "Content-Type: application/sdp\r\n",
                      b"v=0\r\no=iTunes 12345 0 IN IP4 127.0.0.1\r\ns=MiBoxTest\r\n"
                      b"c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 0 RTP/AVP 96\r\n"
                      b"a=rtpmap:96 L16/44100/2\r\n")
        setup = await request("SETUP", 2, "Transport: RTP/AVP/UDP;unicast;mode=record;"
                              f"control_port={control.get_extra_info('sockname')[1]};"
                              f"timing_port={timing.get_extra_info('sockname')[1]}\r\n")
        ports = dict(re.findall(r"(\w+)_port=(\d+)", setup))
        audio_port = int(ports["server"])
        sync_port = int(ports["control"])
        await request("RECORD", 3, "Session: 1\r\nRange: npt=0-\r\nRTP-Info: seq=100;rtptime=1000000\r\n")
        await request("SET_PARAMETER", 4, "Session: 1\r\nContent-Type: text/parameters\r\n",
                      b"volume: -12.000000\r\n")
        start = loop.time()
        for i in range(1400):
            await asyncio.sleep(max(0, start + i * FRAMES / PCM_RATE - loop.time()))
            stamp = 1000000 + i * FRAMES
            if i % 32 == 0:
                sync = struct.pack(">BBHIQI", 0x80, 0xd4, 4, stamp - 88200, ntp(), stamp)
                control.sendto(sync, (HOST, sync_port))
            header = struct.pack(">BBHII", 0x80, 0x60 if i else 0xe0, 100 + i, stamp, 12345)
            control.sendto(header + TONE, (HOST, audio_port))
    finally:
        timing.close()
        control.close()
        writer.close()
        await writer.wait_closed()


class AirPlayPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        cfg = self.cfg = Config(hostname=HOST)
        with socket.socket() as port:
            port.bind((HOST, 0))
            cfg.airplay_port = port.getsockname()[1]
        sp = Speaker(did="test", device_id="speaker", hardware="OH2")
        # 保留实际 MiService 的序列化逻辑，只截获最后发往小米的请求。
        self.mina = MiNAService.__new__(MiNAService)
        self.mina.ubus_request = AsyncMock(return_value={"code": 0, "data": {"code": 0}})
        auth = Mock(ensure_login=AsyncMock(), get_mina=Mock(return_value=self.mina))
        self.player = Player(sp, SpeakerController(sp, auth), cfg, None)
        self.player.controller.stop = AsyncMock()
        self.addAsyncCleanup(self.player.close)
        self.receiver = AirPlayReceiver(cfg, {"test": self.player})
        app = FastAPI()
        app.state.runtime = SimpleNamespace(airplay=self.receiver)
        app.include_router(router)
        sock = socket.socket()
        sock.bind((HOST, 0))
        cfg.web_port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None, access_log=False))
        task = asyncio.create_task(server.serve(sockets=[sock]))

        async def shutdown():
            server.should_exit = True
            await task

        self.addAsyncCleanup(shutdown)
        self.addAsyncCleanup(self.receiver.stop)
        async with asyncio.timeout(4):
            while not server.started:
                await asyncio.sleep(0.02)

    async def pull(self, size):
        async with aiohttp.ClientSession() as session:
            async with session.get(self.player.cur_item.url) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Connection"].lower(), "close")
                self.assertEqual(response.headers["Transfer-Encoding"], "chunked")
                return await response.content.readexactly(size)

    def check_tone(self, pcm):
        # 跳过可能的编码器起始填充。检查实际峰值、过零频率，静音数据不能通过。
        samples = memoryview(pcm).cast("h")[::2][-17640:]
        peak = max(samples)
        crossings = sum(x <= 0 < y for x, y in zip(samples, samples[1:]))
        frequency = crossings * PCM_RATE / len(samples)
        self.assertGreater(peak, 500)
        self.assertAlmostEqual(frequency, FREQUENCY, delta=12)
        return peak

    async def test_raop_to_http_wav(self):
        await self.receiver.start()
        sender = asyncio.create_task(send_tone(self.cfg.airplay_port))
        try:
            async with asyncio.timeout(12):
                while self.player.state != "playing":
                    if sender.done():
                        await sender
                        self.fail("发送完毕仍未投递")
                    self.assertFalse(self.receiver.error, self.receiver.error)
                    await asyncio.sleep(0.02)
                self.assertTrue(self.player.cur_item.url.endswith(".wav"))
                args = self.mina.ubus_request.await_args.args
                self.assertEqual(args[1], "player_play_music")
                payload = json.loads(args[3]["music"])["payload"]
                self.assertEqual(payload["audio_type"], "")
                self.assertEqual(payload["audio_items"][0]["stream"]["url"], self.player.cur_item.url)
                data = await self.pull(44 + PCM_RATE * 4)
                with wave.open(io.BytesIO(data), "rb") as audio:
                    self.assertEqual((audio.getframerate(), audio.getnchannels()), (PCM_RATE, 2))
                    peak = self.check_tone(audio.readframes(PCM_RATE))
                self.assertAlmostEqual(peak, 12000 * 10 ** (-12 / 20), delta=500)
                self.assertIsNotNone(self.receiver.status()["peak_db"])
        finally:
            sender.cancel()
            with suppress(asyncio.CancelledError):
                await sender

    async def test_direct_url_mp3_reconnect(self):
        self.cfg.airplay_direct_url = True
        self.receiver.audio_format = "mp3"
        reader = asyncio.StreamReader()
        self.receiver._task = asyncio.create_task(self.receiver._run(reader))
        reader.feed_data(bytes(44100 * 4))
        await asyncio.sleep(0.02)
        self.assertIsNone(self.player.cur_item)
        self.assertIsNone(self.receiver.status()["peak_db"])
        pcm = bytearray(TONE)
        pcm[::2], pcm[1::2] = pcm[1::2], pcm[::2]
        reader.feed_data(pcm * 180)
        async with asyncio.timeout(9):
            while self.player.state != "playing":
                await asyncio.sleep(0.02)
            args = self.mina.ubus_request.await_args.args
            self.assertEqual(args[1], "player_play_url")
            self.assertEqual(args[3]["url"], self.player.cur_item.url)
            for _ in range(2):
                data = await self.pull(12000)
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-v", "error", "-f", "mp3", "-i", "pipe:0",
                    "-ac", "2", "-ar", "44100", "-f", "s16le", "pipe:1",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
                decoded, _ = await proc.communicate(data)
                self.assertEqual(proc.returncode, 0)
                self.check_tone(decoded)
            self.assertEqual(self.player.play_id, 1)
            self.assertEqual(self.receiver.stream.requests, 2)
