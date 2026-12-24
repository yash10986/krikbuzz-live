from datetime import datetime, timezone
from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey, UniqueConstraint
from database import Base


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    name = Column(String, nullable=False)
    password_hash = Column(String, nullable=False)
    role = Column(String, default="fan", nullable=False)  # "fan" or "admin"
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class Match(Base):
    __tablename__ = "matches"

    id = Column(String, primary_key=True, index=True)
    title = Column(String, nullable=False)
    team_a = Column(String, nullable=False)
    team_b = Column(String, nullable=False)
    status = Column(String, default="live")
    current_innings = Column(Integer, default=1)
    toss_winner = Column(String, nullable=True)
    toss_decision = Column(String, nullable=True)


class Ball(Base):
    __tablename__ = "balls"

    id = Column(Integer, primary_key=True, index=True)
    match_id = Column(String, ForeignKey("matches.id"), index=True, nullable=False)
    seq = Column(Integer, index=True, nullable=False)
    innings = Column(Integer, nullable=False)
    over = Column(Integer, nullable=False)
    ball_in_over = Column(Integer, nullable=False)
    batter = Column(String, nullable=False)
    bowler = Column(String, nullable=False)
    runs = Column(Integer, default=0)
    extra_type = Column(String, nullable=True)
    is_legal = Column(Boolean, default=True)
    is_wicket = Column(Boolean, default=False)
    wicket_type = Column(String, nullable=True)
    commentary = Column(String, default="")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    __table_args__ = (UniqueConstraint("match_id", "seq", name="uq_match_seq"),)


class Prediction(Base):
    __tablename__ = "predictions"

    id = Column(Integer, primary_key=True, index=True)
    match_id = Column(String, ForeignKey("matches.id"), index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    innings = Column(Integer, nullable=False)
    over = Column(Integer, nullable=False)
    bucket = Column(String, nullable=False)
    points = Column(Integer, default=0)
    scored = Column(Boolean, default=False)

    __table_args__ = (
        UniqueConstraint("match_id", "user_id", "innings", "over", name="uq_user_over_pred"),
    )


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True, index=True)
    match_id = Column(String, ForeignKey("matches.id"), index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    user_name = Column(String, nullable=False)
    text = Column(String, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
