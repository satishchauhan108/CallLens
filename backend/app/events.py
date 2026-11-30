import asyncio
import json
import logging
from datetime import datetime, timezone

from fastapi import WebSocket, WebSocketDisconnect

logger = logging.getLogger(__name__)

class EventHub:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def connect(self, websocket: WebSocket) -> None:
        try:
            await websocket.accept()
            async with self._lock:
                self._clients.add(websocket)
            await websocket.send_json(
                {
                    "type": "connection.ready",
                    "occurred_at": datetime.now(timezone.utc).isoformat(),
                    "data": {"message": "Connected to CallLens event stream"},
                }
            )
        except (WebSocketDisconnect, RuntimeError, OSError):
            await self.disconnect(websocket)
            raise

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(websocket)

    async def publish(self, event_type: str, data: dict) -> None:
        message = json.dumps(
            {
                "type": event_type,
                "occurred_at": datetime.now(timezone.utc).isoformat(),
                "data": data,
            },
            default=str,
        )
        async with self._lock:
            clients = tuple(self._clients)
        stale: list[WebSocket] = []
        for client in clients:
            try:
                await client.send_text(message)
            except (WebSocketDisconnect, RuntimeError, OSError):
                stale.append(client)
        if stale:
            async with self._lock:
                self._clients.difference_update(stale)
            logger.debug("Removed %d disconnected WebSocket client(s)", len(stale))


event_hub = EventHub()
