import asyncio
import random
from sqlalchemy import func
from sqlalchemy.orm import Session
from database import SessionLocal
from models import Match, Ball, Prediction
from ws_hub import hub
from predictions import score_completed_over
from ai_service import generate_ball_commentary

BATTERS_A = [
    "R. Sharma", "Y. Jaiswal", "V. Kohli", "S. Yadav", "R. Pant",
    "H. Pandya", "R. Jadeja", "A. Patel", "J. Bumrah", "M. Siraj", "A. Singh",
]
BOWLERS_B = ["M. Starc", "P. Cummins", "J. Hazlewood", "A. Zampa", "G. Maxwell"]

BATTERS_B = [
    "T. Head", "M. Marsh", "S. Smith", "G. Maxwell", "J. Inglis",
    "T. David", "M. Stoinis", "P. Cummins", "M. Starc", "A. Zampa", "J. Hazlewood",
]
BOWLERS_A = ["J. Bumrah", "M. Siraj", "A. Singh", "K. Yadav", "H. Pandya"]

OUTCOMES = [
    (0, None, True, False, None),
    (0, None, True, False, None),
    (1, None, True, False, None),
    (1, None, True, False, None),
    (1, None, True, False, None),
    (2, None, True, False, None),
    (4, None, True, False, None),
    (4, None, True, False, None),
    (6, None, True, False, None),
    (1, "wide", False, False, None),
    (1, "noball", False, False, None),
    (0, None, True, True, "caught"),
    (0, None, True, True, "bowled"),
]

BALL_DELAY_SECONDS = 2.5
INNINGS_BREAK_SECONDS = 10
MATCH_RESET_SECONDS = 12


def pick_toss(team_a: str, team_b: str) -> tuple[str, str]:
    winner = random.choice([team_a, team_b])
    # team_a always bats first in Innings 1, keeping the toss decision consistent.
    decision = "bat" if winner == team_a else "bowl"
    return winner, decision


def is_innings_complete(board: dict) -> bool:
    target = board.get("target")
    chased = board.get("innings") == 2 and target is not None and board["runs"] >= target
    return board["legal_balls"] >= 120 or board["wickets"] >= 10 or chased


def ensure_demo_match(db: Session):
    match = db.query(Match).filter(Match.id == "demo").first()
    if not match:
        toss_winner, toss_decision = pick_toss("IND", "AUS")
        match = Match(
            id="demo",
            title="IND vs AUS · T20 Live",
            team_a="IND",
            team_b="AUS",
            status="live",
            current_innings=1,
            toss_winner=toss_winner,
            toss_decision=toss_decision,
        )
        db.add(match)
        db.commit()
        db.refresh(match)
    elif not match.toss_winner or not match.toss_decision:
        toss_winner, toss_decision = pick_toss(match.team_a, match.team_b)
        match.toss_winner = toss_winner
        match.toss_decision = toss_decision
        db.commit()
        db.refresh(match)
    return match


def compute_scoreboard(db: Session, match_id: str, innings: int) -> dict:
    balls = (
        db.query(Ball)
        .filter(Ball.match_id == match_id, Ball.innings == innings)
        .order_by(Ball.seq.asc())
        .all()
    )
    runs = sum(b.runs for b in balls)
    wickets = sum(1 for b in balls if b.is_wicket)
    legal_balls = sum(1 for b in balls if b.is_legal)
    overs_completed = legal_balls // 6
    balls_in_current_over = legal_balls % 6
    overs_str = f"{overs_completed}.{balls_in_current_over}"
    run_rate = round((runs / legal_balls) * 6, 2) if legal_balls > 0 else 0.0
    balls_left = max(0, 120 - legal_balls)

    target = None
    runs_needed = None
    required_run_rate = None
    if innings == 2:
        inn1_count = (
            db.query(func.count(Ball.id))
            .filter(Ball.match_id == match_id, Ball.innings == 1)
            .scalar()
            or 0
        )
        if inn1_count > 0:
            inn1_runs = (
                db.query(func.coalesce(func.sum(Ball.runs), 0))
                .filter(Ball.match_id == match_id, Ball.innings == 1)
                .scalar()
                or 0
            )
            target = int(inn1_runs) + 1
            runs_needed = max(0, target - runs)
            if runs_needed == 0:
                required_run_rate = 0.0
            elif balls_left > 0 and wickets < 10:
                required_run_rate = round((runs_needed / balls_left) * 6, 2)

    return {
        "innings": innings,
        "runs": runs,
        "wickets": wickets,
        "legal_balls": legal_balls,
        "balls_left": balls_left,
        "overs": overs_str,
        "current_over": overs_completed,
        "run_rate": run_rate,
        "target": target,
        "runs_needed": runs_needed,
        "required_run_rate": required_run_rate,
    }


def serialize_ball(ball: Ball, scoreboard: dict) -> dict:
    return {
        "type": "ball",
        "seq": ball.seq,
        "match_id": ball.match_id,
        "innings": ball.innings,
        "over": ball.over,
        "ball_in_over": ball.ball_in_over,
        "batter": ball.batter,
        "bowler": ball.bowler,
        "runs": ball.runs,
        "extra_type": ball.extra_type,
        "is_legal": ball.is_legal,
        "is_wicket": ball.is_wicket,
        "wicket_type": ball.wicket_type,
        "commentary": ball.commentary,
        "scoreboard": scoreboard,
    }


async def _enrich_commentary_async(ball_id: int, match_id: str, ball_payload: dict):
    ai_line = await generate_ball_commentary(ball_payload)
    if not ai_line or ai_line == ball_payload["commentary"]:
        return

    updated = False
    db = SessionLocal()
    try:
        b = db.query(Ball).filter(Ball.id == ball_id).first()
        if b:
            b.commentary = ai_line
            db.commit()
            updated = True
    finally:
        db.close()

    if updated:
        await hub.broadcast_event(match_id, {
            "type": "commentary",
            "seq": ball_payload["seq"],
            "commentary": ai_line,
        })


async def simulate_next_ball(match_id: str = "demo") -> dict:
    did_reset = False
    reset_toss_winner = None
    reset_toss_decision = None
    db = SessionLocal()
    try:
        match = db.query(Match).filter(Match.id == match_id).first()
        if not match:
            match = ensure_demo_match(db)
        elif not match.toss_winner or not match.toss_decision:
            match.toss_winner, match.toss_decision = pick_toss(match.team_a, match.team_b)
            db.commit()

        innings = match.current_innings
        board = compute_scoreboard(db, match_id, innings)

        if is_innings_complete(board):
            if innings == 1:
                match.current_innings = 2
                db.commit()
                innings = 2
            else:
                db.query(Ball).filter(Ball.match_id == match_id).delete()
                db.query(Prediction).filter(Prediction.match_id == match_id).delete()
                match.current_innings = 1
                match.toss_winner, match.toss_decision = pick_toss(match.team_a, match.team_b)
                reset_toss_winner = match.toss_winner
                reset_toss_decision = match.toss_decision
                db.commit()
                innings = 1
                did_reset = True
            board = compute_scoreboard(db, match_id, innings)

        max_seq = db.query(func.max(Ball.seq)).filter(Ball.match_id == match_id).scalar() or 0
        next_seq = max_seq + 1

        runs, extra_type, is_legal, is_wicket, wicket_type = random.choice(OUTCOMES)
        over_num = board["legal_balls"] // 6
        ball_in_over = (board["legal_balls"] % 6) + 1

        batters = BATTERS_A if innings == 1 else BATTERS_B
        bowlers = BOWLERS_B if innings == 1 else BOWLERS_A
        batter = batters[min(board["wickets"], len(batters) - 1)]
        bowler = bowlers[over_num % len(bowlers)]

        fallback_comm = (
            f"OUT! {batter} is {wicket_type} off {bowler}."
            if is_wicket
            else f"{bowler} to {batter}, {runs} run(s){' (' + extra_type + ')' if extra_type else ''}."
        )

        ball = Ball(
            match_id=match_id,
            seq=next_seq,
            innings=innings,
            over=over_num,
            ball_in_over=ball_in_over,
            batter=batter,
            bowler=bowler,
            runs=runs,
            extra_type=extra_type,
            is_legal=is_legal,
            is_wicket=is_wicket,
            wicket_type=wicket_type,
            commentary=fallback_comm,
        )
        db.add(ball)
        db.commit()
        db.refresh(ball)
        ball_id = ball.id

        updated_board = compute_scoreboard(db, match_id, innings)
        if is_legal and updated_board["legal_balls"] > 0 and updated_board["legal_balls"] % 6 == 0:
            score_completed_over(db, match_id, innings, over_num)
        payload = serialize_ball(ball, updated_board)
    finally:
        db.close()

    if did_reset:
        await hub.broadcast_event(match_id, {
            "type": "reset",
            "match_id": match_id,
            "innings": 1,
            "toss_winner": reset_toss_winner,
            "toss_decision": reset_toss_decision,
        })

    await hub.broadcast_ball(match_id, payload)
    asyncio.create_task(_enrich_commentary_async(ball_id, match_id, payload))
    return payload


async def run_demo_simulator_loop():
    while True:
        delay = BALL_DELAY_SECONDS
        try:
            payload = await simulate_next_ball("demo")
            sb = payload.get("scoreboard") or {}
            if is_innings_complete(sb):
                delay = INNINGS_BREAK_SECONDS if sb.get("innings") == 1 else MATCH_RESET_SECONDS
        except Exception as e:
            print(f"[simulator] error: {e}")
        await asyncio.sleep(delay)
