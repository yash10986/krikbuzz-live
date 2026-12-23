# Krikbuzz Live

**Live Demo:** https://krikbuzz-live-j76l.onrender.com/

Real-time T20 cricket scoreboard, ball-by-ball simulator, over predictions, moderated fan chat, and grounded AI assistant built with **FastAPI**, **WebSockets**, **SQLAlchemy**, **Tailwind CSS**, and **Gemini API**.

## Key Features
- **Always-Live Demo Match (`demo`):** Background simulator generates deliveries every 2.5s, tracking legal balls, wides/noballs, wickets, run rate, and automatic innings transitions.
- **Real-Time WebSocket Hub + Replay:** Supports `/ws?matchId=demo&since=<seq>` with strict sequence ordering and missed-ball catch-up on reconnect.
- **JWT Auth & Roles:** `bcrypt` password hashing, JWT bearer auth, and server-side roles (`fan` and `admin`). Admin-only trigger for manual ball simulation.
- **Over Predictions & Leaderboard:** Fans predict next-over run buckets (`0-5`, `6-10`, `11+`). Locked once the over starts, duplicate predictions return `409 Conflict`, and points auto-score when an over completes (10 pts exact, 3 pts adjacent, 0 pts otherwise).
- **Moderated & Rate-Limited Fan Chat:** AI abuse filtering runs first (`422`), followed by a sliding-window rate limit of 5 messages per 10 seconds (`429`). Valid messages broadcast live over WebSockets.
- **AI Commentary & Grounded Ask:** Uses `gemini-2.5-flash` (with deterministic fallback when `GEMINI_API_KEY` is unset or rate-limited) for non-blocking ball commentary and match Q&A grounded strictly in recorded ball data.
- **Mobile-First UI:** Dark responsive dashboard served directly from `/` so one URL powers both UI and API/WebSocket routes.

## Verified Test Results
Run locally with `venv\Scripts\python test_contract.py` (all passed):
- Health, signup/login, and server-side role enforcement (`403` for fan on `/simulate`)
- Match listing, `/balls?since=0`, predictions, duplicate block (`409`), and leaderboard
- Chat AI moderation (`422`) and rate limit (`5/10s -> 429`)
- Grounded `POST /api/matches/demo/ask`
- **50 concurrent WebSocket clients** received simulated ball in **47.0 ms** (`< 1000 ms`)
- WebSocket reconnect replay delivered in strict sequence order

## API Endpoints
| Method | Endpoint | Access | Purpose |
| :--- | :--- | :--- | :--- |
| `GET` | `/` | Public | Serves mobile-first web UI |
| `GET` | `/api/health` | Public | Health check (`{"status": "ok"}`) |
| `POST` | `/api/auth/signup` | Public | Register fan account |
| `POST` | `/api/auth/login` | Public | Authenticate and receive JWT |
| `GET` | `/api/auth/me` | Auth | Current user profile |
| `GET` | `/api/matches` | Public | List matches + live scoreboard |
| `GET` | `/api/matches/{match_id}/balls?since=0` | Public | Fetch balls after sequence number |
| `POST` | `/api/matches/{match_id}/simulate` | Admin | Manually advance one ball |
| `POST` | `/api/matches/{match_id}/predictions` | Auth | Submit upcoming over prediction |
| `GET` | `/api/matches/{match_id}/leaderboard` | Public | Match prediction rankings |
| `GET` | `/api/matches/{match_id}/chat` | Public | Recent 50 chat messages |
| `POST` | `/api/matches/{match_id}/chat` | Auth | Post moderated, rate-limited chat |
| `POST` | `/api/matches/{match_id}/ask` | Public | Grounded Q&A over live match data |
| `WS` | `/ws?matchId=demo&since=0` | Public | Live ball, commentary & chat stream |

## Local Setup

    python -m venv venv
    # Windows
    venv\Scripts\activate
    # macOS / Linux
    source venv/bin/activate

    pip install -r requirements.txt
    uvicorn main:app --reload

Open `http://127.0.0.1:8000` for the live app and `http://127.0.0.1:8000/docs` for Swagger UI.

## Environment Variables
Create a `.env` file in the project root:

    SECRET_KEY=replace-with-a-strong-random-secret
    DATABASE_URL=sqlite:///./krikbuzz.db
    GEMINI_API_KEY=your-gemini-api-key-optional

`GEMINI_API_KEY` is optional for local runs; without it, commentary, moderation, and Ask the Match fall back to deterministic local logic.

## Running Contract & Stress Tests
While `uvicorn main:app --reload` is running in one terminal, run this in a second terminal:

    # Windows (without activating venv)
    venv\Scripts\python test_contract.py

    # With venv activated
    python test_contract.py

Default seeded admin account for local testing: `admin@krikbuzz.live` / `admin123` (change or rotate before any sensitive production use).

## Documentation & Deployment
- **Architecture:** See `ARCHITECTURE.md` for system flow, replay logic, non-blocking AI enrichment, and scaling tradeoffs.
- **Deployment:** Configured for Render via `render.yaml` (`uvicorn main:app --host 0.0.0.0 --port $PORT`, health check at `/api/health`).
