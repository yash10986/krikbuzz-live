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

_REFUSAL_TEXT = "I can only answer questions based on the recorded live match data."

ABUSE_PATTERNS = [
    r"\b(idiot|stupid|moron|shut up|loser|trash|scum|bastard|bitch|fuck|shit|asshole|dick|cunt|kill yourself|die)\b",
]

_OUT_OF_SCOPE_PATTERN = re.compile(
    r"\b("
    r"career|all[- ]time|head[- ]to[- ]head|last match|previous match|previous game|previous series|"
    r"world record|career record|all[- ]time record|history|historical|average|in the world|"
    r"test match|test cricket|odi|ipl|world cup|weather|rain|stadium|pitch|venue|umpire|referee"
    r")\b",
    re.IGNORECASE,
)


def _local_abuse_check(text: str) -> bool:
    lower = (text or "").lower()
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


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return singular if count == 1 else (plural or f"{singular}s")


def _is_out_of_scope(question: str) -> bool:
    return bool(_OUT_OF_SCOPE_PATTERN.search(question or ""))


def _is_toss_query(q: str) -> bool:
    return bool(re.search(r"\btoss\b", q or "", re.IGNORECASE))


def _is_last_over_query(q: str) -> bool:
    return (
        any(
            phrase in q
            for phrase in ("last over", "previous over", "recent over", "over summary", "summarize the over", "summarise the over")
        )
        or (("summarize" in q or "summarise" in q or "summary" in q) and "over" in q)
    )


def _is_boundary_query(q: str) -> bool:
    return (
        "boundar" in q
        or bool(re.search(r"\b(fours?|4s|six(?:es)?|6s)\b", q))
    )


def _is_economy_query(q: str) -> bool:
    return "economy" in q or bool(re.search(r"\becon\b", q))


def _is_strike_rate_query(q: str) -> bool:
    return "strike rate" in q or bool(re.search(r"\bsr\b", q))


def _is_rrr_query(q: str) -> bool:
    return (
        "required run rate" in q
        or "required rate" in q
        or bool(re.search(r"\brrr\b", q))
        or "target" in q
        or "runs needed" in q
        or "need to win" in q
    )


def _is_extras_query(q: str) -> bool:
    return "extra" in q or bool(re.search(r"\b(wides?|no[- ]?balls?)\b", q))


def _is_dot_ball_query(q: str) -> bool:
    return "dot ball" in q or bool(re.search(r"\bdots\b", q))


def _has_direct_stat_data(question: str, stats: dict) -> bool:
    q = (question or "").lower()
    if _is_out_of_scope(q):
        return False
    if _is_toss_query(q):
        return bool(stats.get("toss_winner") and stats.get("toss_decision"))
    if "total_balls" in stats and stats["total_balls"] == 0:
        return True
    if "top scorer" in q or "most runs" in q:
        return bool(stats.get("batter_runs") or stats.get("top_scorer"))
    if "top bowler" in q or "leading bowler" in q or "most wickets" in q:
        return bool(stats.get("bowler_wickets") or stats.get("top_bowler"))
    if _is_economy_query(q):
        return "bowler_economy" in stats or "best_economy" in stats
    if _is_strike_rate_query(q):
        return "batter_strike_rates" in stats or "best_strike_rate" in stats
    if _is_boundary_query(q):
        return "fours" in stats or "sixes" in stats or "total_boundaries" in stats
    if _is_last_over_query(q):
        return bool(stats.get("last_over"))
    if _is_extras_query(q):
        return "extras" in stats
    if _is_dot_ball_query(q):
        return "dot_balls" in stats
    if _is_rrr_query(q):
        return stats.get("required_run_rate") is not None or stats.get("innings") == 1 or stats.get("target") is not None
    if "current run rate" in q or "run rate" in q or "current score" in q or "score" in q:
        return "total_runs" in stats or "run_rate" in stats
    return False


def _local_match_answer(question: str, stats: dict) -> str:
    q = (question or "").lower()
    if _is_out_of_scope(q):
        return _REFUSAL_TEXT

    if _is_toss_query(q):
        summary = stats.get("toss_summary")
        if summary:
            return summary
        winner = stats.get("toss_winner")
        decision = stats.get("toss_decision")
        if winner and decision:
            return f"{winner} won the toss and elected to {decision} first."
        return "Toss details are not recorded in the live match data."

    if "total_balls" in stats and stats["total_balls"] == 0:
        return "The match has just started — no balls have been bowled yet."

    if "top scorer" in q or "most runs" in q:
        batter_runs = stats.get("batter_runs") or {}
        if batter_runs:
            max_runs = max(batter_runs.values())
            if max_runs == 0:
                return "No runs have been scored yet."
            leaders = [name for name, runs in batter_runs.items() if runs == max_runs]
            unit = _plural(max_runs, "run")
            if len(leaders) == 1:
                return f"The top scorer is {leaders[0]} with {max_runs} {unit}."
            return f"The top scorers are {_format_names(leaders)} with {max_runs} {unit} each."
        ts = stats.get("top_scorer")
        if ts:
            unit = _plural(ts["runs"], "run")
            return f"The top scorer is {ts['name']} with {ts['runs']} {unit}."
        return "No runs have been scored yet."

    if "wicket" in q or "top bowler" in q or "leading bowler" in q:
        bowler_wickets = stats.get("bowler_wickets") or {}
        if bowler_wickets:
            max_wkts = max(bowler_wickets.values())
            if max_wkts == 0:
                return "No wickets have fallen yet."
            leaders = [name for name, wkts in bowler_wickets.items() if wkts == max_wkts]
            unit = _plural(max_wkts, "wicket")
            if len(leaders) == 1:
                return f"The leading bowler is {leaders[0]} with {max_wkts} {unit}."
            return f"The leading bowlers are {_format_names(leaders)} with {max_wkts} {unit} each."
        tb = stats.get("top_bowler")
        if tb:
            unit = _plural(tb["wickets"], "wicket")
            return f"The leading bowler is {tb['name']} with {tb['wickets']} {unit}."
        return "No wickets have fallen yet."

    if _is_economy_query(q):
        bowler_econ = stats.get("bowler_economy") or {}
        bowler_runs = stats.get("bowler_runs") or {}
        bowler_overs = stats.get("bowler_overs") or {}
        if bowler_econ:
            min_econ = min(bowler_econ.values())
            leaders = [name for name, econ in bowler_econ.items() if econ == min_econ]
            if len(leaders) == 1:
                name = leaders[0]
                runs = bowler_runs.get(name, 0)
                overs = bowler_overs.get(name, "0.0")
                return (
                    f"{name} has the best economy rate at {min_econ:.2f} "
                    f"({runs} {_plural(runs, 'run')} in {overs} overs)."
                )
            return f"{_format_names(leaders)} are tied for the best economy rate at {min_econ:.2f}."
        return "No legal deliveries have been bowled yet to calculate economy rates."

    if _is_strike_rate_query(q):
        sr_map = stats.get("batter_strike_rates") or {}
        batter_runs = stats.get("batter_runs") or {}
        batter_balls = stats.get("batter_balls") or {}
        if sr_map:
            max_sr = max(sr_map.values())
            leaders = [name for name, sr in sr_map.items() if sr == max_sr]
            if len(leaders) == 1:
                name = leaders[0]
                return (
                    f"{name} has the highest strike rate at {max_sr:.1f} "
                    f"({batter_runs.get(name, 0)} off {batter_balls.get(name, 0)} {_plural(batter_balls.get(name, 0), 'ball')})."
                )
            return f"{_format_names(leaders)} are tied for the highest strike rate at {max_sr:.1f}."
        return "No balls have been faced yet to calculate strike rates."

    if _is_boundary_query(q) and ("fours" in stats or "sixes" in stats):
        fours = int(stats.get("fours", 0) or 0)
        sixes = int(stats.get("sixes", 0) or 0)
        total_b = int(stats.get("total_boundaries", fours + sixes) or 0)
        wants_fours = bool(re.search(r"\b(fours?|4s)\b", q))
        wants_sixes = bool(re.search(r"\b(six(?:es)?|6s)\b", q))
        if wants_fours and not wants_sixes and "boundar" not in q:
            return f"There have been {fours} {_plural(fours, 'four')} hit in this innings."
        if wants_sixes and not wants_fours and "boundar" not in q:
            return f"There have been {sixes} {_plural(sixes, 'six', 'sixes')} hit in this innings."
        return (
            f"There have been {total_b} {_plural(total_b, 'boundary', 'boundaries')} hit in this innings "
            f"({fours} {_plural(fours, 'four')} and {sixes} {_plural(sixes, 'six', 'sixes')})."
        )

    if _is_last_over_query(q):
        ov = stats.get("last_over")
        if not ov:
            return "No over data has been recorded yet."
        status = "complete" if ov.get("is_complete") else "in progress"
        runs = int(ov.get("runs", 0) or 0)
        wkts = int(ov.get("wickets", 0) or 0)
        fours = int(ov.get("fours", 0) or 0)
        sixes = int(ov.get("sixes", 0) or 0)
        extras = int(ov.get("extras", 0) or 0)
        bowlers = ov.get("bowlers") or []
        bowler_part = f", bowled by {_format_names(bowlers)}" if bowlers else ""
        return (
            f"Over {ov['over']} ({status}): {runs} {_plural(runs, 'run')}, "
            f"{wkts} {_plural(wkts, 'wicket')}, {fours} {_plural(fours, 'four')}, "
            f"{sixes} {_plural(sixes, 'six', 'sixes')}, and {extras} {_plural(extras, 'extra')}{bowler_part}."
        )

    if _is_extras_query(q) and "extras" in stats:
        extras = int(stats.get("extras", 0) or 0)
        wides = int(stats.get("wides", 0) or 0)
        noballs = int(stats.get("noballs", 0) or 0)
        return (
            f"There have been {extras} {_plural(extras, 'extra')} in this innings "
            f"({wides} {_plural(wides, 'wide')}, {noballs} {_plural(noballs, 'no-ball')})."
        )

    if _is_dot_ball_query(q) and "dot_balls" in stats:
        dots = int(stats.get("dot_balls", 0) or 0)
        pct = float(stats.get("dot_ball_pct", 0.0) or 0.0)
        return f"There have been {dots} {_plural(dots, 'dot ball')} bowled so far ({pct:.1f}% of legal deliveries)."

    if _is_rrr_query(q):
        innings = stats.get("innings")
        if innings == 1 and stats.get("target") is None:
            return "No target is set yet because this is the first innings."
        target = stats.get("target")
        runs_needed = stats.get("runs_needed")
        balls_left = stats.get("balls_left")
        rrr = stats.get("required_run_rate")
        if target is not None:
            if runs_needed == 0:
                return f"The target of {target} has already been chased down."
            if rrr is not None and balls_left is not None:
                return (
                    f"Required run rate is {rrr:.2f} — {runs_needed} {_plural(runs_needed, 'run')} "
                    f"needed from {balls_left} {_plural(balls_left, 'ball')} (target {target})."
                )
            return f"The target is {target}, with {runs_needed} {_plural(runs_needed, 'run')} still needed."
        return _REFUSAL_TEXT

    if "score" in q or "run rate" in q or "over" in q:
        base = (
            f"Current score is {stats.get('total_runs', 0)}/{stats.get('total_wickets', 0)} "
            f"in {stats.get('overs', '0.0')} overs (RR: {stats.get('run_rate', 0.0)})."
        )
        target = stats.get("target")
        rrr = stats.get("required_run_rate")
        if target is not None and rrr is not None and (stats.get("runs_needed") or 0) > 0:
            return f"{base} Target {target}, RRR: {rrr:.2f}."
        return base

    return _REFUSAL_TEXT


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
    fallback = ball_data.get("commentary", "")
    if not _client:
        return fallback

    now = time.monotonic()
    if now < _quota_backoff_until:
        return fallback

    runs = ball_data.get("runs") or 0
    is_key_event = bool(ball_data.get("is_wicket")) or runs >= 4
    cooldown = _KEY_EVENT_COOLDOWN_SEC if is_key_event else _REGULAR_BALL_COOLDOWN_SEC
    if (now - _last_commentary_at) < cooldown:
        return fallback

    _last_commentary_at = now
    try:
        prompt = (
            "Write ONE short, punchy cricket commentary line (max 18 words) using ONLY the facts below. "
            "Do not invent any player stats, shot details, or numbers not given.\n"
            f"Bowler: {ball_data.get('bowler')}, Batter: {ball_data.get('batter')}, "
            f"Runs: {ball_data.get('runs')}, Extra: {ball_data.get('extra_type')}, "
            f"Wicket: {ball_data.get('is_wicket')} ({ball_data.get('wicket_type')}), "
            f"Over: {ball_data.get('over')}.{ball_data.get('ball_in_over')}."
        )
        text = await asyncio.to_thread(_generate_text, prompt)
        lines = text.splitlines()
        line = lines[0].strip() if lines else ""
        return line if line else fallback
    except Exception as exc:
        _handle_ai_error("generate_ball_commentary", exc)
        return fallback


def _serialize_over(over_num: int, data: dict, is_complete: bool) -> dict:
    return {
        "over": over_num,
        "runs": data["runs"],
        "wickets": data["wickets"],
        "fours": data["fours"],
        "sixes": data["sixes"],
        "extras": data["extras"],
        "legal_balls": data["legal_balls"],
        "bowlers": data["bowlers"],
        "is_complete": is_complete,
    }


def build_match_stats(balls: list) -> dict:
    ordered = sorted(balls or [], key=lambda b: getattr(b, "seq", 0))
    innings_values = {
        getattr(b, "innings", None)
        for b in ordered
        if getattr(b, "innings", None) is not None
    }
    active_innings = max(innings_values) if innings_values else None
    active_balls = (
        [b for b in ordered if getattr(b, "innings", None) == active_innings]
        if len(innings_values) > 1
        else ordered
    )

    batter_runs: dict[str, int] = {}
    batter_balls: dict[str, int] = {}
    batter_fours: dict[str, int] = {}
    batter_sixes: dict[str, int] = {}
    bowler_wickets: dict[str, int] = {}
    bowler_runs: dict[str, int] = {}
    bowler_legal_balls: dict[str, int] = {}
    over_map: dict[int, dict] = {}

    total_runs = 0
    total_wickets = 0
    legal_balls = 0
    fours = 0
    sixes = 0
    extras = 0
    wides = 0
    noballs = 0
    dot_balls = 0

    for b in active_balls:
        runs = int(b.runs or 0)
        extra = (getattr(b, "extra_type", None) or "").strip().lower()
        is_wide = extra == "wide"
        is_noball = extra in ("noball", "no_ball", "nb")
        is_legal = (
            bool(b.is_legal)
            if getattr(b, "is_legal", None) is not None
            else (not is_wide and not is_noball)
        )
        is_wicket = bool(getattr(b, "is_wicket", False))
        ov_num = int(getattr(b, "over", 0) or 0)
        batter = b.batter or "Unknown"
        bowler = b.bowler or "Unknown"

        total_runs += runs
        if extra:
            extras += 1
            if is_wide:
                wides += 1
            elif is_noball:
                noballs += 1
        if is_wicket:
            total_wickets += 1
            bowler_wickets[bowler] = bowler_wickets.get(bowler, 0) + 1
        if is_legal:
            legal_balls += 1
            bowler_legal_balls[bowler] = bowler_legal_balls.get(bowler, 0) + 1
            if not extra and not is_wicket and runs == 0:
                dot_balls += 1
        if not extra and not is_wicket:
            if runs == 4:
                fours += 1
                batter_fours[batter] = batter_fours.get(batter, 0) + 1
            elif runs >= 6:
                sixes += 1
                batter_sixes[batter] = batter_sixes.get(batter, 0) + 1
        if not is_wide:
            batter_balls[batter] = batter_balls.get(batter, 0) + 1
        if not extra:
            batter_runs[batter] = batter_runs.get(batter, 0) + runs
        bowler_runs[bowler] = bowler_runs.get(bowler, 0) + runs

        if ov_num not in over_map:
            over_map[ov_num] = {
                "runs": 0,
                "wickets": 0,
                "fours": 0,
                "sixes": 0,
                "extras": 0,
                "legal_balls": 0,
                "bowlers": [],
            }
        ov = over_map[ov_num]
        ov["runs"] += runs
        if is_wicket:
            ov["wickets"] += 1
        if extra:
            ov["extras"] += 1
        if not extra and not is_wicket:
            if runs == 4:
                ov["fours"] += 1
            elif runs >= 6:
                ov["sixes"] += 1
        if is_legal:
            ov["legal_balls"] += 1
        if bowler not in ov["bowlers"]:
            ov["bowlers"].append(bowler)

    batter_strike_rates = {
        name: round((batter_runs.get(name, 0) / faced) * 100, 1)
        for name, faced in batter_balls.items()
        if faced > 0
    }
    bowler_overs = {
        name: f"{b_legal // 6}.{b_legal % 6}"
        for name, b_legal in bowler_legal_balls.items()
    }
    bowler_economy = {
        name: round((bowler_runs.get(name, 0) / b_legal) * 6, 2)
        for name, b_legal in bowler_legal_balls.items()
        if b_legal > 0
    }

    top_scorer = max(batter_runs.items(), key=lambda x: x[1]) if batter_runs else None
    top_bowler = max(bowler_wickets.items(), key=lambda x: x[1]) if bowler_wickets else None
    best_econ_pair = min(bowler_economy.items(), key=lambda x: x[1]) if bowler_economy else None
    best_sr_pair = max(batter_strike_rates.items(), key=lambda x: x[1]) if batter_strike_rates else None

    completed_overs = [ov for ov in sorted(over_map.keys()) if over_map[ov]["legal_balls"] >= 6]
    latest_over_num = max(over_map.keys()) if over_map else None
    last_completed_over = (
        _serialize_over(completed_overs[-1], over_map[completed_overs[-1]], True)
        if completed_overs
        else None
    )
    current_over_summary = (
        _serialize_over(
            latest_over_num,
            over_map[latest_over_num],
            over_map[latest_over_num]["legal_balls"] >= 6,
        )
        if latest_over_num is not None
        else None
    )
    last_over = last_completed_over or current_over_summary

    innings_1_runs = None
    target = None
    runs_needed = None
    balls_left = max(0, 120 - legal_balls)
    required_run_rate = None
    if len(innings_values) > 1 and active_innings == 2 and 1 in innings_values:
        innings_1_runs = sum(int(b.runs or 0) for b in ordered if getattr(b, "innings", None) == 1)
        target = innings_1_runs + 1
        runs_needed = max(0, target - total_runs)
        if runs_needed == 0:
            required_run_rate = 0.0
        elif balls_left > 0 and total_wickets < 10:
            required_run_rate = round((runs_needed / balls_left) * 6, 2)

    return {
        "innings": active_innings,
        "total_balls": len(active_balls),
        "legal_balls": legal_balls,
        "balls_left": balls_left,
        "total_runs": total_runs,
        "total_wickets": total_wickets,
        "overs": f"{legal_balls // 6}.{legal_balls % 6}",
        "run_rate": round((total_runs / legal_balls) * 6, 2) if legal_balls > 0 else 0.0,
        "innings_1_runs": innings_1_runs,
        "target": target,
        "runs_needed": runs_needed,
        "required_run_rate": required_run_rate,
        "fours": fours,
        "sixes": sixes,
        "total_boundaries": fours + sixes,
        "extras": extras,
        "wides": wides,
        "noballs": noballs,
        "dot_balls": dot_balls,
        "dot_ball_pct": round((dot_balls / legal_balls) * 100, 1) if legal_balls > 0 else 0.0,
        "top_scorer": {"name": top_scorer[0], "runs": top_scorer[1]} if top_scorer else None,
        "top_bowler": {"name": top_bowler[0], "wickets": top_bowler[1]} if top_bowler else None,
        "best_economy": (
            {
                "name": best_econ_pair[0],
                "economy": best_econ_pair[1],
                "runs": bowler_runs.get(best_econ_pair[0], 0),
                "overs": bowler_overs.get(best_econ_pair[0], "0.0"),
            }
            if best_econ_pair
            else None
        ),
        "best_strike_rate": (
            {
                "name": best_sr_pair[0],
                "strike_rate": best_sr_pair[1],
                "runs": batter_runs.get(best_sr_pair[0], 0),
                "balls": batter_balls.get(best_sr_pair[0], 0),
            }
            if best_sr_pair
            else None
        ),
        "batter_runs": batter_runs,
        "batter_balls": batter_balls,
        "batter_fours": batter_fours,
        "batter_sixes": batter_sixes,
        "batter_strike_rates": batter_strike_rates,
        "bowler_wickets": bowler_wickets,
        "bowler_runs": bowler_runs,
        "bowler_overs": bowler_overs,
        "bowler_economy": bowler_economy,
        "last_over": last_over,
        "last_completed_over": last_completed_over,
        "current_over_summary": current_over_summary,
    }


async def answer_match_question(question: str, stats: dict) -> str:
    if _is_out_of_scope(question):
        return _REFUSAL_TEXT
    if "total_balls" in stats and stats["total_balls"] == 0 and not _is_toss_query(question):
        return "The match has just started — no balls have been bowled yet."
    if not _client or time.monotonic() < _quota_backoff_until:
        return _local_match_answer(question, stats)

    try:
        stats_json = json.dumps(stats)
        prompt = (
            "You are a cricket match assistant. Answer the user's question using ONLY the JSON match data below. "
            "STRICT RULES:\n"
            "1. Never invent or guess any number, player, or stat not present in the JSON.\n"
            "2. If the JSON does not contain enough data to answer, clearly refuse by saying: "
            f"'{_REFUSAL_TEXT}'\n"
            "3. Keep the answer concise (1-2 sentences).\n"
            "4. If multiple players are tied for top scorer, most wickets, best economy, or highest strike rate, "
            "list all tied players and their value instead of refusing.\n"
            "5. Field guide: use toss_winner/toss_decision/toss_summary for toss results, "
            "batter_runs/top_scorer for runs, bowler_wickets/top_bowler for wickets, "
            "bowler_economy/bowler_overs/bowler_runs for economy rate, batter_strike_rates/batter_balls for strike rate, "
            "fours/sixes/total_boundaries for boundaries, extras/wides/noballs for extras, dot_balls/dot_ball_pct for dot balls, "
            "last_over/last_completed_over/current_over_summary for over summaries, and target/runs_needed/required_run_rate for chase info.\n"
            "6. If innings is 1 and target is null, state that no target is set yet because it is the first innings.\n\n"
            f"MATCH DATA: {stats_json}\n\n"
            f"QUESTION: {question}"
        )
        answer = await asyncio.to_thread(_generate_text, prompt)
        if not answer:
            return _local_match_answer(question, stats)
        low = answer.lower()
        if (
            "cannot answer that from the available match data" in low
            or "can only answer questions based on the recorded live match data" in low
        ) and _has_direct_stat_data(question, stats):
            return _local_match_answer(question, stats)
        return answer
    except Exception as exc:
        _handle_ai_error("answer_match_question", exc)
        return _local_match_answer(question, stats)
