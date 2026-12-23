import asyncio
import json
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

_OUT_OF_SCOPE_TERMS = (
    "career",
    "history",
    "previous",
    "last match",
    "all-time",
    "record",
    "average",
    "in the world",
    "test match",
    "test cricket",
    "ipl",
    "odi",
    "world cup",
    "toss",
    "weather",
    "stadium",
    "pitch",
    "venue",
    "umpire",
    "economy",
    "strike rate",
)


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


def _format_names(names: list[str]) -> str:
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return f"{', '.join(names[:-1])}, and {names[-1]}"


def _has_direct_stat_data(question: str, stats: dict) -> bool:
    q = question.lower()
    if any(term in q for term in _OUT_OF_SCOPE_TERMS):
        return False
    if "top scorer" in q or "most runs" in q:
        return bool(stats.get("batter_runs") or stats.get("top_scorer"))
    if "top bowler" in q or "leading bowler" in q or "most wickets" in q:
        return bool(stats.get("bowler_wickets") or stats.get("top_bowler"))
    if "current run rate" in q or "current score" in q:
        return "total_runs" in stats or "run_rate" in stats
    return False


def _local_match_answer(question: str, stats: dict) -> str:
    q = question.lower()
    if "top scorer" in q or "most runs" in q:
        batter_runs = stats.get("batter_runs") or {}
        if batter_runs:
            max_runs = max(batter_runs.values())
            if max_runs == 0:
                return "No runs have been scored yet."
            leaders = [name for name, runs in batter_runs.items() if runs == max_runs]
            unit = "run" if max_runs == 1 else "runs"
            if len(leaders) == 1:
                return f"The top scorer is {leaders[0]} with {max_runs} {unit}."
            return f"The top scorers are {_format_names(leaders)} with {max_runs} {unit} each."
        ts = stats.get("top_scorer")
        if ts:
            unit = "run" if ts["runs"] == 1 else "runs"
            return f"The top scorer is {ts['name']} with {ts['runs']} {unit}."
        return "No runs have been scored yet."

    if "wicket" in q or "top bowler" in q or "leading bowler" in q:
        bowler_wickets = stats.get("bowler_wickets") or {}
        if bowler_wickets:
            max_wkts = max(bowler_wickets.values())
            if max_wkts == 0:
                return "No wickets have fallen yet."
            leaders = [name for name, wkts in bowler_wickets.items() if wkts == max_wkts]
            unit = "wicket" if max_wkts == 1 else "wickets"
            if len(leaders) == 1:
                return f"The leading bowler is {leaders[0]} with {max_wkts} {unit}."
            return f"The leading bowlers are {_format_names(leaders)} with {max_wkts} {unit} each."
        tb = stats.get("top_bowler")
        if tb:
            unit = "wicket" if tb["wickets"] == 1 else "wickets"
            return f"The leading bowler is {tb['name']} with {tb['wickets']} {unit}."
        return "No wickets have fallen yet."

    if "score" in q or "run rate" in q or "over" in q:
        return (
            f"Current score is {stats.get('total_runs', 0)}/{stats.get('total_wickets', 0)} "
            f"in {stats.get('overs', '0.0')} overs (RR: {stats.get('run_rate', 0.0)})."
        )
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
        stats_json = json.dumps(stats)
        prompt = (
            "You are a cricket match assistant. Answer the user's question using ONLY the JSON match data below. "
            "STRICT RULES:\n"
            "1. Never invent or guess any number, player, or stat not present in the JSON.\n"
            "2. If the JSON does not contain enough data to answer, clearly refuse by saying: "
            "'I cannot answer that from the available match data.'\n"
            "3. Keep the answer concise (1-2 sentences).\n"
            "4. If multiple players are tied for top scorer or most wickets, list all tied players and their count instead of refusing.\n"
            "5. For 'top bowler' or 'most wickets', use bowler_wickets or top_bowler; for 'top scorer' or 'most runs', use batter_runs or top_scorer.\n\n"
            f"MATCH DATA: {stats_json}\n\n"
            f"QUESTION: {question}"
        )
        answer = await asyncio.to_thread(_generate_text, prompt)
        if not answer:
            return _local_match_answer(question, stats)
        if "cannot answer that from the available match data" in answer.lower() and _has_direct_stat_data(question, stats):
            return _local_match_answer(question, stats)
        return answer
    except Exception as exc:
        _handle_ai_error("answer_match_question", exc)
        return _local_match_answer(question, stats)
