"""Live seat updates. Each server keeps its own WebSocket connections; with REDIS_URL set, every
change is published to Redis and each server forwards it to its own sockets, so 2+ servers behind a
load balancer stay in sync."""
import asyncio
import json
import logging

from fastapi import WebSocket

from app.config import get_settings

log = logging.getLogger("seatrush.live")


class Hub:
    def __init__(self):
        self.rooms: dict[int, set[WebSocket]] = {}
        self.redis = None
        self._task = None

    async def start(self):
        url = get_settings().redis_url
        if not url:
            return
        import redis.asyncio as aioredis
        self.redis = aioredis.from_url(url)
        pubsub = self.redis.pubsub()
        await pubsub.psubscribe("seatrush:show:*")
        self._task = asyncio.create_task(self._listen(pubsub))

    async def stop(self):
        if self._task:
            self._task.cancel()
        if self.redis:
            await self.redis.aclose()

    async def _listen(self, pubsub):
        async for msg in pubsub.listen():
            if msg.get("type") != "pmessage":
                continue
            show_id = int(msg["channel"].decode().rsplit(":", 1)[1])
            await self._deliver(show_id, msg["data"].decode())

    def join(self, show_id: int, ws: WebSocket):
        self.rooms.setdefault(show_id, set()).add(ws)

    def leave(self, show_id: int, ws: WebSocket):
        self.rooms.get(show_id, set()).discard(ws)

    def viewers(self, show_id: int) -> int:
        return len(self.rooms.get(show_id, ()))

    async def publish(self, show_id: int, payload: dict):
        data = json.dumps(payload)
        if self.redis:
            await self.redis.publish(f"seatrush:show:{show_id}", data)
        else:
            await self._deliver(show_id, data)

    async def _deliver(self, show_id: int, data: str):
        dead = []
        for ws in list(self.rooms.get(show_id, ())):
            try:
                await ws.send_text(data)
            except Exception:  # client went away
                dead.append(ws)
        for ws in dead:
            self.leave(show_id, ws)


hub = Hub()
