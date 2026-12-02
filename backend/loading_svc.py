"""装窑明细：匣钵/棚板占用（独立模块，便于 H2 跨模块）。"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend import auth, db
from backend import locks_svc

router = APIRouter(prefix="/api/loading", tags=["loading"])


def ensure_tables(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS loading_lines (
          id INTEGER PRIMARY KEY,
          cart_id INTEGER NOT NULL,
          firing_id INTEGER,
          sagger_code TEXT NOT NULL,
          tier INTEGER NOT NULL,
          piece_count INTEGER NOT NULL,
          created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_loading_lines_firing ON loading_lines(firing_id)"
    )


class LineIn(BaseModel):
    cart_id: int
    firing_id: int | None = None
    sagger_code: str
    tier: int = Field(ge=1, le=20)
    piece_count: int = Field(gt=0, le=500)


@router.get("")
def list_lines(cart_id: int | None = None, _user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        ensure_tables(conn)
        conn.commit()
        if cart_id is None:
            return {"items": db.rows(conn, "SELECT * FROM loading_lines ORDER BY id DESC LIMIT 200")}
        return {
            "items": db.rows(
                conn,
                "SELECT * FROM loading_lines WHERE cart_id=? ORDER BY tier, id",
                (cart_id,),
            )
        }
    finally:
        conn.close()


@router.post("")
def add_line(body: LineIn, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        ensure_tables(conn)
        conn.commit()  # DDL 先落盘，再进入写事务临界区
        # kilnfire-11 甲路径：BEGIN IMMEDIATE 立即取得 SQLite 写锁，
        # 停用态校验与正式装窑行插入在同一事务内；与 firing.retire 串行互斥。
        conn.execute("BEGIN IMMEDIATE")
        cart = db.one(conn, "SELECT * FROM carts WHERE id=?", (body.cart_id,))
        if not cart:
            conn.rollback()
            raise HTTPException(status_code=404, detail="窑车不存在")
        if body.tier > cart["shelf_tiers"]:
            conn.rollback()
            raise HTTPException(status_code=400, detail="层位超过窑车层数")

        if body.firing_id is not None:
            firing = db.one(
                conn,
                "SELECT id, run_no, state, retired_at FROM firings WHERE id=?",
                (body.firing_id,),
            )
            if not firing:
                conn.rollback()
                raise HTTPException(status_code=404, detail="窑次不存在")
            if firing["state"] == "retired":
                # 停用态同事务复读命中：正式装窑册一行不插。
                # 拦截事实单独提交审计/争用痕（本事务内尚无任何正式行写入）。
                db.audit(
                    conn,
                    user["username"],
                    "loading.blocked_retired",
                    f"firing:{body.firing_id}",
                    {
                        "run_no": firing["run_no"],
                        "cart_id": body.cart_id,
                        "sagger_code": body.sagger_code,
                        "tier": body.tier,
                        "piece_count": body.piece_count,
                    },
                )
                locks_svc.record_contention_trace(
                    conn, locks_svc.f11_mutex_key(body.firing_id), user["username"], "lost"
                )
                conn.commit()
                raise HTTPException(
                    status_code=409,
                    detail=f"窑次 {firing['run_no']} 已停用，禁止再写入正式装窑行",
                )

        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            """
            INSERT INTO loading_lines(cart_id, firing_id, sagger_code, tier, piece_count, created_at)
            VALUES (?,?,?,?,?,?)
            """,
            (body.cart_id, body.firing_id, body.sagger_code, body.tier, body.piece_count, now),
        )
        db.audit(conn, user["username"], "loading.add", f"cart:{body.cart_id}", body.model_dump())
        if body.firing_id is not None:
            locks_svc.record_contention_trace(
                conn, locks_svc.f11_mutex_key(body.firing_id), user["username"], "won"
            )
        conn.commit()
        return db.one(conn, "SELECT * FROM loading_lines WHERE id=?", (cur.lastrowid,))
    finally:
        conn.close()


@router.get("/density/{cart_id}")
def density(cart_id: int, _user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        ensure_tables(conn)
        conn.commit()
        cart = db.one(conn, "SELECT * FROM carts WHERE id=?", (cart_id,))
        if not cart:
            raise HTTPException(status_code=404, detail="窑车不存在")
        lines = db.rows(conn, "SELECT * FROM loading_lines WHERE cart_id=?", (cart_id,))
        pieces = sum(int(x["piece_count"]) for x in lines)
        return {
            "cart": cart,
            "line_count": len(lines),
            "piece_count": pieces,
            "avg_per_tier": round(pieces / max(cart["shelf_tiers"], 1), 2),
        }
    finally:
        conn.close()
