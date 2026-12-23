# Krikbuzz Live — Architecture & Design Decisions

## High-Level Flow

    Client (Mobile/Desktop Browser & Automated Test Clients)
       │
       ├── HTTP REST (/api/*) ──► FastAPI (main.py)
       │                             ├── auth.py (JWT + bcrypt + RBAC)
       │                             ├── predictions.py (Locking + Over scoring)
       │                             ├── chat.py (Sliding-window rate limiter)
       │                             └── ai_service.py (Gemini 2.5 Flash + fallbacks)
       │
       └── WebSocket (/ws?matchId&since) ──► ws_hub.py (ConnectionManager)
                                                  ▲
    Background Loop (simulator.py, 2.5s tick) ────┼──► SQLite / SQLAlchemy (models.py)
       └── Async task: _enrich_commentary_async() ┘

## Core Design Decisions
1. **Single-Origin Deployment:** FastAPI serves `static/index.html` at `/` alongside `/api/*` and `/ws`, avoiding CORS/cookie friction and keeping deployment to one live URL.
2. **Sequence-Based Replay (`seq`):** Every ball gets a monotonically increasing `seq` constrained by `UNIQUE(match_id, seq)`. On WebSocket connect with `?since=<seq>`, the server replays missed balls from the database before adding the socket to the active room and deduplicating against `last_seq`.
3. **Non-Blocking AI Commentary:** Simulated deliveries persist and broadcast immediately with deterministic fallback commentary. Gemini enrichment runs in a background `asyncio.create_task()` and pushes a `type: "commentary"` patch event once ready so LLM latency never blocks live ball delivery.
4. **Moderation Before Rate Limiting:** In `POST /api/matches/{match_id}/chat`, abuse detection returns `422` before decrementing the user's `5 msgs / 10s` sliding-window budget (`429`). In larger deployments, an outer burst limiter would sit ahead of the LLM moderation call to cap API spend.
5. **Grounded Match Q&A:** `build_match_stats()` aggregates totals, run rate, batter runs, and bowler wickets directly from persisted `Ball` rows. The prompt instructs Gemini to answer only from that JSON payload and refuse out-of-scope questions.

## Tradeoffs & Scaling Path
- **Database:** SQLite keeps local setup and single-instance hosting simple; for persistent multi-instance hosting, swap `DATABASE_URL` to PostgreSQL.
- **In-Memory Hub & Limiter:** `ConnectionManager` and the chat rate limiter run in-process, which delivered 50-client fan-out in `47.0 ms` on one worker. Scaling horizontally across multiple workers or servers would move pub/sub fan-out and rate-limit counters to Redis.
- **Auth Secrets:** `SECRET_KEY` and `GEMINI_API_KEY` load from environment variables; `.env` and `*.db` remain excluded via `.gitignore`.
- **Single-Match Loop:** The demo match auto-resets after innings 2 (20 overs or 10 wickets) while preserving strictly increasing `seq` numbers across balls to keep the demo always live.
