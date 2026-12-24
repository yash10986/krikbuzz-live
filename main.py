import asyncio
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, HTTPException, status, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from database import Base, engine, get_db, SessionLocal
from models import User, Match, Ball, Prediction, ChatMessage
from auth import hash_password, verify_password, create_access_token, get_current_user, require_admin
from ws_hub import hub
from predictions import BUCKETS, get_match_leaderboard
from chat import check_rate_limit
from ai_service import is_abusive_message, build_match_stats, answer_match_question
from simulator import (
    ensure_demo_match,
    compute_scoreboard,
    serialize_ball,
    simulate_next_ball,
    run_demo_simulator_loop,
)


def ensure_match_columns():
    inspector = inspect(engine)
    if "matches" not in inspector.get_table_names():
        return
    existing = {col["name"] for col in inspector.get_columns("matches")}
    with engine.begin() as conn:
        if "toss_winner" not in existing:
            conn.execute(text("ALTER TABLE matches ADD COLUMN toss_winner VARCHAR"))
        if "toss_decision" not in existing:
            conn.execute(text("ALTER TABLE matches ADD COLUMN toss_decision VARCHAR"))


def seed_initial_data():
    db = SessionLocal()
    try:
        if not db.query(User).filter(User.email == "admin@krikbuzz.live").first():
            admin_password = os.getenv("ADMIN_PASSWORD", "admin123")
            db.add(User(
                email="admin@krikbuzz.live",
                name="Match Admin",
                password_hash=hash_password(admin_password),
                role="admin",
            ))
            db.commit()
        ensure_demo_match(db)
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    ensure_match_columns()
    seed_initial_data()
    sim_task = asyncio.create_task(run_demo_simulator_loop())
    try:
        yield
    finally:
        sim_task.cancel()
        try:
            await sim_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Krikbuzz Live", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class SignupRequest(BaseModel):
    email: str
    password: str
    name: str


class LoginRequest(BaseModel):
    email: str
    password: str


class PredictionRequest(BaseModel):
    innings: int
    over: int
    bucket: str


class ChatRequest(BaseModel):
    text: str


class AskRequest(BaseModel):
    question: str


def serialize_user(user: User) -> dict:
    return {"id": user.id, "email": user.email, "name": user.name, "role": user.role}


@app.get("/")
def serve_frontend():
    return FileResponse("static/index.html")


@app.head("/", include_in_schema=False)
def head_frontend():
    return Response(status_code=200)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)


@app.get("/api/health")
def health_check():
    return {"status": "ok"}


@app.post("/api/auth/signup", status_code=status.HTTP_201_CREATED)
def signup(req: SignupRequest, db: Session = Depends(get_db)):
    email = req.email.strip().lower()
    name = req.name.strip()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Please enter a valid email address")
    if not name or len(name) > 60:
        raise HTTPException(status_code=400, detail="Name must be between 1 and 60 characters")
    if not req.password:
        raise HTTPException(status_code=400, detail="Password cannot be empty")
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=400, detail="Email already registered")

    user = User(
        email=email,
        name=name,
        password_hash=hash_password(req.password),
        role="fan",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"token": create_access_token(user), "user": serialize_user(user)}


@app.post("/api/auth/login")
def login(req: LoginRequest, db: Session = Depends(get_db)):
    email = req.email.strip().lower()
    user = db.query(User).filter(User.email == email).first()
    if not user or not verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return {"token": create_access_token(user), "user": serialize_user(user)}


@app.get("/api/auth/me")
def me(current_user: User = Depends(get_current_user)):
    return {"user": serialize_user(current_user)}


@app.get("/api/matches")
def list_matches(db: Session = Depends(get_db)):
    matches = db.query(Match).all()
    result = []
    for m in matches:
        result.append({
            "id": m.id,
            "title": m.title,
            "team_a": m.team_a,
            "team_b": m.team_b,
            "status": m.status,
            "current_innings": m.current_innings,
            "toss_winner": m.toss_winner,
            "toss_decision": m.toss_decision,
            "scoreboard": compute_scoreboard(db, m.id, m.current_innings),
        })
    return {"matches": result}


@app.get("/api/matches/{match_id}/balls")
def get_match_balls(match_id: str, since: int = Query(0, ge=0), db: Session = Depends(get_db)):
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    balls = (
        db.query(Ball)
        .filter(Ball.match_id == match_id, Ball.seq > since)
        .order_by(Ball.seq.asc())
        .all()
    )
    board = compute_scoreboard(db, match_id, match.current_innings)
    return {"balls": [serialize_ball(b, board) for b in balls]}


@app.post("/api/matches/{match_id}/simulate")
async def trigger_simulate(match_id: str, admin: User = Depends(require_admin)):
    ball = await simulate_next_ball(match_id)
    return {"ball": ball}


@app.post("/api/matches/{match_id}/predictions", status_code=status.HTTP_201_CREATED)
def submit_prediction(
    match_id: str,
    req: PredictionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if req.bucket not in BUCKETS:
        raise HTTPException(status_code=400, detail="Bucket must be one of: 0-5, 6-10, 11+")

    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    board = compute_scoreboard(db, match_id, match.current_innings)
    if req.innings < match.current_innings or (
        req.innings == match.current_innings and req.over <= board["current_over"]
    ):
        raise HTTPException(status_code=400, detail="Predictions are locked once the over starts")

    existing = (
        db.query(Prediction)
        .filter(
            Prediction.match_id == match_id,
            Prediction.user_id == current_user.id,
            Prediction.innings == req.innings,
            Prediction.over == req.over,
        )
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail="You already predicted this over")

    pred = Prediction(
        match_id=match_id,
        user_id=current_user.id,
        innings=req.innings,
        over=req.over,
        bucket=req.bucket,
    )
    db.add(pred)
    db.commit()
    db.refresh(pred)
    return {
        "prediction": {
            "id": pred.id,
            "match_id": pred.match_id,
            "innings": pred.innings,
            "over": pred.over,
            "bucket": pred.bucket,
        }
    }


@app.get("/api/matches/{match_id}/leaderboard")
def match_leaderboard(match_id: str, db: Session = Depends(get_db)):
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    return {"leaderboard": get_match_leaderboard(db, match_id)}


@app.get("/api/matches/{match_id}/chat")
def get_chat_messages(match_id: str, db: Session = Depends(get_db)):
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    msgs = (
        db.query(ChatMessage)
        .filter(ChatMessage.match_id == match_id)
        .order_by(ChatMessage.id.desc())
        .limit(50)
        .all()
    )
    return {
        "messages": [
            {
                "id": m.id,
                "user_id": m.user_id,
                "user_name": m.user_name,
                "text": m.text,
                "created_at": m.created_at.isoformat(),
            }
            for m in reversed(msgs)
        ]
    }


@app.post("/api/matches/{match_id}/chat", status_code=status.HTTP_201_CREATED)
async def post_chat_message(
    match_id: str,
    req: ChatRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    text_msg = req.text.strip()
    if not text_msg:
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    if len(text_msg) > 500:
        raise HTTPException(status_code=400, detail="Message must be 500 characters or fewer")

    if not check_rate_limit(current_user.id):
        raise HTTPException(status_code=429, detail="Rate limit exceeded (max 5 messages per 10 seconds)")

    if await is_abusive_message(text_msg):
        raise HTTPException(status_code=422, detail="Message blocked by AI moderation")

    msg = ChatMessage(
        match_id=match_id,
        user_id=current_user.id,
        user_name=current_user.name,
        text=text_msg,
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)

    payload = {
        "type": "chat",
        "id": msg.id,
        "match_id": match_id,
        "user_id": msg.user_id,
        "user_name": msg.user_name,
        "text": msg.text,
        "created_at": msg.created_at.isoformat(),
    }
    await hub.broadcast_event(match_id, payload)
    return {"message": payload}


@app.post("/api/matches/{match_id}/ask")
async def ask_match(match_id: str, req: AskRequest, db: Session = Depends(get_db)):
    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    question = req.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question cannot be empty")
    if len(question) > 300:
        raise HTTPException(status_code=400, detail="Question must be 300 characters or fewer")

    # Fetch both innings so build_match_stats() can compute Innings 2 target & RRR.
    balls = (
        db.query(Ball)
        .filter(Ball.match_id == match_id)
        .order_by(Ball.seq.asc())
        .all()
    )
    stats = build_match_stats(balls)
    stats["toss_winner"] = match.toss_winner
    stats["toss_decision"] = match.toss_decision
    stats["toss_summary"] = (
        f"{match.toss_winner} won the toss and elected to {match.toss_decision} first."
        if match.toss_winner and match.toss_decision
        else None
    )
    answer = await answer_match_question(question, stats)
    return {"answer": answer}


@app.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    matchId: str = Query("demo"),
    since: int = Query(0, ge=0),
):
    db = SessionLocal()
    try:
        match = db.query(Match).filter(Match.id == matchId).first()
        if not match:
            await websocket.close(code=4004)
            return
        missed = (
            db.query(Ball)
            .filter(Ball.match_id == matchId, Ball.seq > since)
            .order_by(Ball.seq.asc())
            .all()
        )
        board = compute_scoreboard(db, matchId, match.current_innings)
        missed_payloads = [serialize_ball(b, board) for b in missed]
    finally:
        db.close()

    await hub.connect(matchId, websocket, missed_payloads)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        hub.disconnect(matchId, websocket)
