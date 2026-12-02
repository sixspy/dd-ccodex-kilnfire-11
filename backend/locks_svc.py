"""窑次写口争用锁。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend import auth, db

router = APIRouter(prefix="/api/locks", tags=["locks"])


class AcquireIn(BaseModel):
    lock_key: str
    ttl_seconds: int = 120


@router.get("")
def list_locks(_user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        return {
            "holders": db.rows(conn, "SELECT * FROM lock_holders"),
            "traces": db.rows(conn, "SELECT * FROM contention_traces ORDER BY id DESC LIMIT 50"),
        }
    finally:
        conn.close()


@router.post("/acquire")
def acquire(body: AcquireIn, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        now = datetime.now(timezone.utc)
        holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (body.lock_key,))
        if holder and holder["holder"] != user["username"]:
            exp = holder.get("expires_at")
            if exp and datetime.fromisoformat(exp) > now:
                conn.execute(
                    "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
                    (body.lock_key, user["username"], "lost", now.isoformat()),
                )
                conn.commit()
                raise HTTPException(status_code=409, detail="锁被占用")
        gen = (holder["generation"] + 1) if holder else 1
        expires = (now + timedelta(seconds=body.ttl_seconds)).isoformat()
        conn.execute(
            """
            INSERT INTO lock_holders(lock_key, holder, generation, expires_at)
            VALUES (?,?,?,?)
            ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
              generation=excluded.generation, expires_at=excluded.expires_at
            """,
            (body.lock_key, user["username"], gen, expires),
        )
        conn.execute(
            "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
            (body.lock_key, user["username"], "won", now.isoformat()),
        )
        conn.commit()
        return {"lock_key": body.lock_key, "holder": user["username"], "generation": gen, "expires_at": expires}
    finally:
        conn.close()


@router.post("/release")
def release(lock_key: str, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (lock_key,))
        if not holder:
            return {"ok": True}
        if holder["holder"] != user["username"]:
            raise HTTPException(status_code=403, detail="非持锁人")
        conn.execute("DELETE FROM lock_holders WHERE lock_key=?", (lock_key,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def require_holder(conn, lock_key: str, username: str) -> dict:
    holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (lock_key,))
    if not holder or holder["holder"] != username:
        raise HTTPException(status_code=409, detail="未持锁不得写正式")
    return holder


# ---------------------------------------------------------------------------
# kilnfire-11：停用窑次 ↔ 正式装窑 的互斥键与争用痕
#
# 甲路径下，真正的互斥由「BEGIN IMMEDIATE 同事务 + 停用态复读」保证
# （firing_svc.retire_firing 与 loading_svc.add_line 共用同一临界区口径）；
# 这里只提供统一的锁键命名与 contention_traces 落痕，让争用锁页可观测，
# 不再另起影子装窑簿（禁半写两路）。
# ---------------------------------------------------------------------------

F11_RETIRE_LOAD_PREFIX = "f11-retire-load:"


def f11_mutex_key(firing_id: int) -> str:
    """停用/装窑两路争抢的「停用装窑互斥」键。"""
    return f"{F11_RETIRE_LOAD_PREFIX}{int(firing_id)}"


def record_contention_trace(conn, lock_key: str, actor: str, result: str) -> None:
    """记录一条争用痕（result: won 进入临界区 / lost 被互斥拦下）。"""
    conn.execute(
        "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
        (lock_key, actor, result, datetime.now(timezone.utc).isoformat()),
    )
