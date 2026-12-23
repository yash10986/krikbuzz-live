import time
from collections import defaultdict, deque

# Sliding window: max 5 messages per 10 seconds per user
RATE_LIMIT_MAX = 5
RATE_LIMIT_WINDOW_SEC = 10.0

_user_timestamps: dict[int, deque[float]] = defaultdict(deque)


def check_rate_limit(user_id: int) -> bool:
    now = time.monotonic()
    q = _user_timestamps[user_id]
    while q and (now - q[0]) > RATE_LIMIT_WINDOW_SEC:
        q.popleft()
    if len(q) >= RATE_LIMIT_MAX:
        return False
    q.append(now)
    return True
