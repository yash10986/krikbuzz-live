from sqlalchemy import func
from sqlalchemy.orm import Session
from models import Ball, Prediction, User

BUCKETS = ["0-5", "6-10", "11+"]


def get_bucket(runs: int) -> str:
    if runs <= 5:
        return "0-5"
    if runs <= 10:
        return "6-10"
    return "11+"


def calculate_points(predicted: str, actual: str) -> int:
    if predicted == actual:
        return 10
    if abs(BUCKETS.index(predicted) - BUCKETS.index(actual)) == 1:
        return 3
    return 0


def score_completed_over(db: Session, match_id: str, innings: int, over_num: int):
    unscored = (
        db.query(Prediction)
        .filter(
            Prediction.match_id == match_id,
            Prediction.innings == innings,
            Prediction.over == over_num,
            Prediction.scored == False,
        )
        .all()
    )
    if not unscored:
        return

    over_runs = (
        db.query(func.coalesce(func.sum(Ball.runs), 0))
        .filter(
            Ball.match_id == match_id,
            Ball.innings == innings,
            Ball.over == over_num,
        )
        .scalar()
    )
    actual_bucket = get_bucket(int(over_runs))

    for pred in unscored:
        pred.points = calculate_points(pred.bucket, actual_bucket)
        pred.scored = True

    db.commit()


def get_match_leaderboard(db: Session, match_id: str) -> list[dict]:
    rows = (
        db.query(
            User.id,
            User.name,
            func.coalesce(func.sum(Prediction.points), 0).label("total_points"),
            func.count(Prediction.id).label("predictions_count"),
        )
        .join(Prediction, Prediction.user_id == User.id)
        .filter(Prediction.match_id == match_id)
        .group_by(User.id, User.name)
        .order_by(func.sum(Prediction.points).desc(), User.id.asc())
        .all()
    )
    return [
        {
            "rank": idx + 1,
            "user_id": row.id,
            "name": row.name,
            "points": int(row.total_points),
            "predictions": int(row.predictions_count),
        }
        for idx, row in enumerate(rows)
    ]
