# Krikbuzz Live — Architecture & Design Decisions

## High-Level Flow
```text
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
