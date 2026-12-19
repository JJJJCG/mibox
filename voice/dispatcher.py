"""语音仅用于 AI 问答与结束 DLNA 投放，不访问音乐库或操作歌曲队列。"""

from __future__ import annotations

from core.player import Player


class CommandDispatcher:
    def __init__(self, config, players: dict[str, Player], ai_bridge=None):
        self.players = players
        self.ai_bridge = ai_bridge

    async def handle(self, did: str, query: str):
        query = query.strip()
        player = self.players.get(did)
        if not player or not query:
            return
        if query.rstrip("。！! ") in (
            "暂停", "停止", "暂停播放", "停止播放", "暂停投屏", "停止投屏", "结束投屏",
        ):
            if player.end_dlna and await player.end_dlna():
                return
        if self.ai_bridge is not None:
            await self.ai_bridge.handle(query)
