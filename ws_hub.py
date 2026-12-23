import asyncio
from collections import defaultdict
from fastapi import WebSocket


class ConnectionManager:
    def __init__(self):
        self.rooms: dict[str, dict[WebSocket, int]] = defaultdict(dict)

    async def connect(self, match_id: str, websocket: WebSocket, missed_balls: list[dict]):
        await websocket.accept()
        last_seq = 0
        for ball in missed_balls:
            await websocket.send_json(ball)
            last_seq = ball["seq"]
        self.rooms[match_id][websocket] = last_seq

    def disconnect(self, match_id: str, websocket: WebSocket):
        self.rooms[match_id].pop(websocket, None)

    async def broadcast_ball(self, match_id: str, ball_payload: dict):
        clients = list(self.rooms.get(match_id, {}).items())
        if not clients:
            return

        seq = ball_payload["seq"]
        dead = []

        async def send_one(ws: WebSocket, last_seq: int):
            if seq <= last_seq:
                return
            try:
                await ws.send_json(ball_payload)
                self.rooms[match_id][ws] = seq
            except Exception:
                dead.append(ws)

        await asyncio.gather(*(send_one(ws, last_seq) for ws, last_seq in clients))
        for ws in dead:
            self.disconnect(match_id, ws)

    async def broadcast_event(self, match_id: str, payload: dict):
        clients = list(self.rooms.get(match_id, {}).keys())
        if not clients:
            return
        dead = []

        async def send_one(ws: WebSocket):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)

        await asyncio.gather(*(send_one(ws) for ws in clients))
        for ws in dead:
            self.disconnect(match_id, ws)


hub = ConnectionManager()
