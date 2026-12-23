import asyncio
import os
import re
import time
from dotenv import load_dotenv
from google import genai

load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip().strip('"').strip("'")
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

# Reserve free-tier quota (15 RPM on gemini-3.5-flash-lite) for Ask AI and chat moderation.
_KEY_EVENT_COOLDOWN_SEC = 15.0
_REGULAR_BALL_COOLDOWN_SEC = 30.0
_last_commentary_at = 0.0
_quota_backoff_until = 0.0

ABUSE_PATTERNS = [
    r"\b(idiot|stupid|moron|shut up|loser|trash|scum|bastard|bitch|fuck|shit|asshole|dick|cunt|kill yourself|die)\b",
]


def _local_abuse_check(text: str) -> bool:
    lower = text.lower()
    return any(re.search(pat, lower) for pat in ABUSE_PATTERNS)


def _generate_text(prompt: str) -> str:
    if not _client:
        return ""
    resp = _client.models.generate_content(model=MODEL_NAME, contents=prompt)
    return (resp.text or "").strip()


def _handle_ai_error(func_name: str, exc: Exception) -> None:
    global _quota_backoff_until
    msg = str(exc)
    if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
        match = re.search(r"retry in (\d+(?:\.\d+)?)s", msg, re.IGNORECASE)
        delay = float(match.group(1)) if match else 60.0
        delay = max(10.0, min(delay + 1.0, 65.0))
        _quota_backoff_until = max(_quota_backoff_until, time.monotonic() + delay)
        print(f"[AI RATE LIMIT] {func_name} ({MODEL_NAME}): backing off {delay:.0f}s", flush=True)
        return
    print(f"[AI ERROR] {func_name} ({MODEL_NAME}): {type(exc).__name__}: {exc}", flush=True)


def _local_match_answer(question: str, stats: dict) -> str:
    q = question.lower()
    if "top scorer" in q or "most runs" in q:
        ts = stats["top_scorer"]
        return f"The top scorer is {ts['name']} with {ts['runs']} runs." if ts else "No runs have been scored yet."
    if "wicket" in q or "top bowler" in q:
        tb = stats["top_bowler"]
        return f"The leading bowler is {tb['name']} with {tb['wickets']} wicket(s)." if tb else "No wickets have fallen yet."
    if "score" in q or "run rate" in q or "over" in q:
        return f"Current score is {stats['total_runs']}/{stats['total_wickets']} in {stats['overs']} overs (RR: {stats['run_rate']})."
    return "I can only answer questions based on the recorded live match data."


async def is_abusive_message(text: str) -> bool:
    if _local_abuse_check(text):
        return True
    if not _client or time.monotonic() < _quota_backoff_until:
        return False
    try:
        prompt = (
            "You are a strict chat moderator for a live sports app. "
            "Reply with ONLY 'BLOCK' if the message contains abuse, profanity, hate speech, harassment, or threats. "
            "Otherwise reply with ONLY 'ALLOW'.\n\n"
            f"Message: {text}"
        )
        verdict = (await asyncio.to_thread(_generate_text, prompt)).upper()
        return verdict.startswith("BLOCK")
    except Exception as exc:
        _handle_ai_error("is_abusive_message", exc)
        return False


async def generate_ball_commentary(ball_data: dict) -> str:
    global _last_commentary_at
    if not _client:
        return ball_data["commentary"]

    now = time.monotonic()
    if now < _quota_backoff_until:
        return ball_data["commentary"]

    runs = ball_data.get("runs") or 0
    is_key_event = bool(ball_data.get("is_wicket")) or runs >= 4
    cooldown = _KEY_EVENT_COOLDOWN_SEC if is_key_event else _REGULAR_BALL_COOLDOWN_SEC
    if (now - _last_commentary_at) < cooldown:
        return ball_data["commentary"]

    _last_commentary_at = now
    try:
        prompt = (
            "Write ONE short, punchy cricket commentary line (max 18 words) using ONLY the facts below. "
            "Do not invent any player stats, shot details, or numbers not given.\n"
            f"Bowler: {ball_data['bowler']}, Batter: {ball_data['batter']}, "
            f"Runs: {ball_data['runs']}, Extra: {ball_data['extra_type']}, "
            f"Wicket: {ball_data['is_wicket']} ({ball_data['wicket_type']}), "
            f"Over: {ball_data['over']}.{ball_data['ball_in_over']}."
        )
        text = await asyncio.to_thread(_generate_text, prompt)
        lines = text.splitlines()
        line = lines[0].strip() if lines else ""
        return line if line else ball_data["commentary"]
    except Exception as exc:
        _handle_ai_error("generate_ball_commentary", exc)
        return ball_data["commentary"]


def build_match_stats(balls: list) -> dict:
    batter_runs: dict[str, int] = {}
    batter_balls: dict[str, int] = {}
    bowler_wickets: dict[str, int] = {}
    bowler_runs: dict[str, int] = {}

    total_runs = 0
    total_wickets = 0
    legal_balls = 0

    for b in balls:
        total_runs += b.runs
        if b.is_wicket:
            total_wickets += 1
            bowler_wickets[b.bowler] = bowler_wickets.get(b.bowler, 0) + 1
        if b.is_legal:
            legal_balls += 1
            batter_balls[b.batter] = batter_balls.get(b.batter, 0) + 1
        if not b.extra_type:
            batter_runs[b.batter] = batter_runs.get(b.batter, 0) + b.runs
        bowler_runs[b.bowler] = bowler_runs.get(b.bowler, 0) + b.runs

    top_scorer = max(batter_runs.items(), key=lambda x: x[1]) if batter_runs else None
    top_bowler = max(bowler_wickets.items(), key=lambda x: x[1]) if bowler_wickets else None

    return {
        "total_runs": total_runs,
        "total_wickets": total_wickets,
        "overs": f"{legal_balls // 6}.{legal_balls % 6}",
        "run_rate": round((total_runs / legal_balls) * 6, 2) if legal_balls > 0 else 0.0,
        "top_scorer": {"name": top_scorer[0], "runs": top_scorer[1]} if top_scorer else None,
        "top_bowler": {"name": top_bowler[0], "wickets": top_bowler[1]} if top_bowler else None,
        "batter_runs": batter_runs,
        "bowler_wickets": bowler_wickets,
    }


async def answer_match_question(question: str, stats: dict) -> str:
    if not _client or time.monotonic() < _quota_backoff_until:
        return _local_match_answer(question, stats)

    try:
        prompt = (
            "You are a cricket match assistant. Answer the user's question using ONLY the JSON match data below. "
            "STRICT RULES:\n"
            "1. Never invent or guess any number, player, or stat not present in the JSON.\n"
            "2. If the JSON does not contain enough data to answer, clearly refuse by saying: "
            "'I cannot answer that from the available match data.'\n"
            "3. Keep the answer concise (1-2 sentences).\n\n"
            f"MATCH DATA: {stats}\n\n"
            f"QUESTION: {question}"
        )
        answer = await asyncio.to_thread(_generate_text, prompt)
        return answer if answer else _local_match_answer(question, stats)
    except Exception as exc:
        _handle_ai_error("answer_match_question", exc)
        return _local_match_answer(question, stats)
