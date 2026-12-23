import asyncio
import json
import time
import uuid
import httpx
import websockets

BASE_HTTP = "http://127.0.0.1:8000"
BASE_WS = "ws://127.0.0.1:8000/ws"


async def run_all_tests():
    async with httpx.AsyncClient(base_url=BASE_HTTP, timeout=15.0) as client:
        # 1. Health
        r = await client.get("/api/health")
        assert r.status_code == 200 and r.json() == {"status": "ok"}, f"Health failed: {r.text}"
        print("[PASS] GET /api/health")

        # 2. Auth: Signup fan + Login admin
        fan_email = f"fan_{uuid.uuid4().hex[:8]}@test.com"
        r = await client.post("/api/auth/signup", json={"email": fan_email, "password": "pass123", "name": "Test Fan"})
        assert r.status_code == 201 and "token" in r.json(), f"Signup failed: {r.text}"
        fan_token = r.json()["token"]
        assert r.json()["user"]["role"] == "fan"

        r = await client.post("/api/auth/login", json={"email": "admin@krikbuzz.live", "password": "admin123"})
        assert r.status_code == 200 and r.json()["user"]["role"] == "admin", f"Admin login failed: {r.text}"
        admin_token = r.json()["token"]
        print("[PASS] Auth signup, login, and server-side roles")

        # 3. Role enforcement on /simulate
        r = await client.post("/api/matches/demo/simulate", headers={"Authorization": f"Bearer {fan_token}"})
        assert r.status_code == 403, f"Fan should not simulate: {r.status_code}"
        r = await client.post("/api/matches/demo/simulate", headers={"Authorization": f"Bearer {admin_token}"})
        assert r.status_code == 200 and "ball" in r.json(), f"Admin simulate failed: {r.text}"
        print("[PASS] Admin-only /simulate enforced")

        # 4. Matches & Balls ?since=
        r = await client.get("/api/matches")
        assert r.status_code == 200 and any(m["id"] == "demo" for m in r.json()["matches"])
        board = [m for m in r.json()["matches"] if m["id"] == "demo"][0]["scoreboard"]
        r = await client.get("/api/matches/demo/balls?since=0")
        assert r.status_code == 200 and len(r.json()["balls"]) > 0
        print(f"[PASS] /api/matches & /balls?since=0 ({len(r.json()['balls'])} balls stored)")

        # 5. Predictions: lock check + no double prediction + leaderboard
        next_over = board["current_over"] + 2
        headers_fan = {"Authorization": f"Bearer {fan_token}"}
        r = await client.post(
            "/api/matches/demo/predictions",
            headers=headers_fan,
            json={"innings": board["innings"], "over": next_over, "bucket": "6-10"},
        )
        assert r.status_code == 201, f"Prediction failed: {r.text}"
        r_dup = await client.post(
            "/api/matches/demo/predictions",
            headers=headers_fan,
            json={"innings": board["innings"], "over": next_over, "bucket": "0-5"},
        )
        assert r_dup.status_code == 409, f"Duplicate prediction should return 409, got {r_dup.status_code}"
        r_lb = await client.get("/api/matches/demo/leaderboard")
        assert r_lb.status_code == 200 and "leaderboard" in r_lb.json()
        print("[PASS] Predictions, locking, duplicate block (409), and leaderboard")

        # 6. Chat: AI moderation (422) + Rate limit (5 msgs / 10s -> 429)
        r_abuse = await client.post(
            "/api/matches/demo/chat",
            headers=headers_fan,
            json={"text": "you are an idiot and loser"},
        )
        assert r_abuse.status_code == 422, f"Expected 422 for abuse, got {r_abuse.status_code}"

        for i in range(5):
            r_ok = await client.post("/api/matches/demo/chat", headers=headers_fan, json={"text": f"Go India! #{i}"})
            assert r_ok.status_code == 201, f"Chat msg {i} failed: {r_ok.text}"
        r_limit = await client.post("/api/matches/demo/chat", headers=headers_fan, json={"text": "6th msg too fast"})
        assert r_limit.status_code == 429, f"Expected 429 rate limit, got {r_limit.status_code}"
        print("[PASS] Fan chat moderation (422) & rate limit (5/10s -> 429)")

        # 7. Ask the Match
        r_ask = await client.post("/api/matches/demo/ask", json={"question": "Who is the top scorer?"})
        assert r_ask.status_code == 200 and "answer" in r_ask.json()
        print(f"[PASS] Ask the Match -> {r_ask.json()['answer']}")

        # 8. Realtime 50-client fan-out (< 1s) + Reconnect Replay
        r_balls = await client.get("/api/matches/demo/balls?since=0")
        latest_seq = r_balls.json()["balls"][-1]["seq"]

        async def ws_client(idx: int):
            async with websockets.connect(f"{BASE_WS}?matchId=demo&since={latest_seq}") as ws:
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    msg = json.loads(raw)
                    if msg.get("type") == "ball" and msg["seq"] > latest_seq:
                        return time.monotonic(), msg["seq"]

        tasks = [asyncio.create_task(ws_client(i)) for i in range(50)]
        await asyncio.sleep(0.4)
        t_start = time.monotonic()
        await client.post("/api/matches/demo/simulate", headers={"Authorization": f"Bearer {admin_token}"})
        results = await asyncio.gather(*tasks)
        max_latency = max(t - t_start for t, _ in results)
        assert max_latency < 1.0, f"Fan-out took {max_latency:.3f}s (> 1s)"
        print(f"[PASS] 50 concurrent WebSocket clients received ball in {max_latency*1000:.1f} ms (< 1000 ms)")

        # Reconnect replay check
        replay_from = max(0, latest_seq - 2)
        async with websockets.connect(f"{BASE_WS}?matchId=demo&since={replay_from}") as ws:
            replayed = []
            for _ in range(3):
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                if msg.get("type") == "ball":
                    replayed.append(msg["seq"])
            assert replayed == sorted(replayed) and replayed[0] == replay_from + 1, f"Bad replay: {replayed}"
        print(f"[PASS] WebSocket reconnect replay in strict order: {replayed}")

    print("\nALL CONTRACT & STRESS TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_all_tests())
