#!/usr/bin/env python3
"""race_kf_f11_retire · kilnfire-11 P6 并发双请求压迫脚本。

每一轮对同一个窑次用 Barrier 同时放出两路请求：

  R 路（chief）：POST /api/firings/{id}/retire   —— 窑次档案标停用
  L 路（firer）：POST /api/loading                —— 窑车装窑口写正式装窑行

钉死甲路径后的互斥不变量（见 tests/kf_f11_race_ret.py）：
  1. retire 必 200，窑次落 state='retired' 且有 retired_at；
  2. 不存在 created_at >= retired_at 的 loading_lines
     （停用提交之后不得再写正式行；停用前已提交的行属合法先装）；
  3. load 只可能 200（抢在停用前提交，行时间早于 retired_at）
     或 409（被停用态同事务拦截，正式册零新增）。

P6 压迫目标：轮次 > 110（默认 130 轮 = 260 个并发双请求）。

用法：
  python scripts/race_kf_f11_retire.py
  python scripts/race_kf_f11_retire.py --rounds 130
  python scripts/race_kf_f11_retire.py --base-url http://127.0.0.1:12640
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

P6_TARGET = 110
BARRIER_TIMEOUT = 30


def _norm(status: int, text: str, data) -> dict:
    return {"status": int(status), "text": text or "", "json": data if isinstance(data, dict) else {}}


class InProcessHarness:
    """进程内 TestClient + 独立临时库，无需先起服务。"""

    mode = "in-process-testclient"

    def __init__(self) -> None:
        self.db_dir = Path(tempfile.mkdtemp(prefix="kf_f11_race_"))
        self.db_path = self.db_dir / "race_kf_f11.db"
        os.environ["KILNFIRE_DB"] = str(self.db_path)

        from fastapi.testclient import TestClient

        from backend import auth, db
        from app import create_app, seed_if_empty

        conn = db.connect()
        db.init_schema(conn)
        auth.ensure_users(conn)
        seed_if_empty(conn)
        conn.commit()
        conn.close()

        self._db = db
        self._test_client = TestClient(create_app())
        self._test_client.__enter__()

    def login(self, username: str) -> dict:
        r = self._test_client.post(
            "/api/login", json={"username": username, "password": "kiln-demo"}
        )
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['token']}"}

    def create_firing(self, h: dict, run_no: str) -> int:
        r = self._test_client.post(
            "/api/firings",
            headers=h,
            json={"kiln_id": 1, "cart_id": 1, "run_no": run_no, "target_peak_c": 1260},
        )
        assert r.status_code == 200, r.text
        return r.json()["id"]

    def retire(self, h: dict, fid: int, reason: str) -> dict:
        r = self._test_client.post(
            f"/api/firings/{fid}/retire", headers=h, json={"reason": reason}
        )
        return _norm(r.status_code, r.text, r.json() if r.content else None)

    def load(self, h: dict, payload: dict) -> dict:
        r = self._test_client.post("/api/loading", headers=h, json=payload)
        return _norm(r.status_code, r.text, r.json() if r.content else None)

    def snapshot(self, fid: int, h: dict | None = None) -> tuple[dict | None, list[dict]]:
        conn = self._db.connect()
        try:
            row = self._db.one(conn, "SELECT * FROM firings WHERE id=?", (fid,))
            lines = self._db.rows(
                conn,
                "SELECT * FROM loading_lines WHERE firing_id=? ORDER BY id",
                (fid,),
            )
            return row, lines
        finally:
            conn.close()

    def lock_trace_count(self, key_prefix: str, h: dict | None = None) -> int:
        conn = self._db.connect()
        try:
            row = self._db.one(
                conn,
                "SELECT COUNT(*) AS c FROM contention_traces WHERE lock_key LIKE ?",
                (f"{key_prefix}%",),
            )
            return int(row["c"]) if row else 0
        finally:
            conn.close()

    def close(self) -> None:
        try:
            self._test_client.__exit__(None, None, None)
        except Exception:
            pass


class LiveHttpHarness:
    """对已运行的 kilnfire 服务发真实 HTTP 并发请求。"""

    mode = "live-http"

    def __init__(self, base_url: str) -> None:
        import httpx

        self._http = httpx.Client(base_url=base_url.rstrip("/"), timeout=30.0)

    def login(self, username: str) -> dict:
        r = self._http.post(
            "/api/login", json={"username": username, "password": "kiln-demo"}
        )
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['token']}"}

    def create_firing(self, h: dict, run_no: str) -> int:
        r = self._http.post(
            "/api/firings",
            headers=h,
            json={"kiln_id": 1, "cart_id": 1, "run_no": run_no, "target_peak_c": 1260},
        )
        assert r.status_code == 200, r.text
        return r.json()["id"]

    def retire(self, h: dict, fid: int, reason: str) -> dict:
        r = self._http.post(f"/api/firings/{fid}/retire", headers=h, json={"reason": reason})
        try:
            data = r.json()
        except Exception:
            data = None
        return _norm(r.status_code, r.text, data)

    def load(self, h: dict, payload: dict) -> dict:
        r = self._http.post("/api/loading", headers=h, json=payload)
        try:
            data = r.json()
        except Exception:
            data = None
        return _norm(r.status_code, r.text, data)

    def snapshot(self, fid: int, h: dict | None = None) -> tuple[dict | None, list[dict]]:
        r = self._http.get(f"/api/firings/{fid}", headers=h)
        row = r.json() if r.status_code == 200 else None
        # 脚本所有装窑行都挂在 cart_id=1；按窑次过滤
        lr = self._http.get("/api/loading", params={"cart_id": 1}, headers=h)
        all_lines = lr.json().get("items", []) if lr.status_code == 200 else []
        lines = [ln for ln in all_lines if ln.get("firing_id") == fid]
        return row, lines

    def lock_trace_count(self, key_prefix: str, h: dict | None = None) -> int:
        r = self._http.get("/api/locks", headers=h)
        traces = r.json().get("traces", []) if r.status_code == 200 else []
        return sum(1 for t in traces if str(t.get("lock_key", "")).startswith(key_prefix))

    def close(self) -> None:
        self._http.close()


def _evaluate(res: dict, row: dict | None, lines: list[dict]) -> tuple[bool, str, str]:
    rr, lr = res["retire"], res["load"]
    if rr["status"] != 200:
        return False, f"retire 失败 status={rr['status']} body={rr['text'][:200]}", "retire_error"
    if not row or row.get("state") != "retired":
        return False, f"retire 后状态异常: {None if not row else row.get('state')!r}", "not_retired"
    retired_at = row.get("retired_at")
    if not retired_at:
        return False, "retired 行缺少 retired_at", "missing_retired_at"
    for ln in lines:
        if str(ln.get("created_at", "")) >= str(retired_at):
            return (
                False,
                f"无锁双成：停用后仍有正式装窑行 line_id={ln.get('id')} "
                f"created_at={ln.get('created_at')} >= retired_at={retired_at}",
                "double_success",
            )
    if lr["status"] == 409:
        if lines:
            return False, f"load 被 409 拒绝但正式册仍有 {len(lines)} 行", "reject_but_rows"
        return True, "retire 先取互斥：load 被停用态拦截且零行", "retire_won_blocked"
    if lr["status"] == 200:
        if not lines:
            return False, "load 返回 200 但查无正式行", "load_ok_but_no_row"
        return True, "load 先提交：正式行时间早于停用戳，属合法先装", "load_won_first"
    return False, f"load 非预期状态 {lr['status']}: {lr['text'][:200]}", "load_error"


def run_round(harness, h_chief: dict, h_firer: dict, idx: int) -> dict:
    run_no = f"F-KF11-P6-{idx:04d}"
    fid = harness.create_firing(h_chief, run_no)
    barrier = threading.Barrier(2)
    outcomes: dict[str, dict] = {}

    def do_retire() -> None:
        barrier.wait(timeout=BARRIER_TIMEOUT)
        outcomes["retire"] = harness.retire(h_chief, fid, f"p6-round-{idx}")

    def do_load() -> None:
        barrier.wait(timeout=BARRIER_TIMEOUT)
        outcomes["load"] = harness.load(
            h_firer,
            {
                "cart_id": 1,
                "firing_id": fid,
                "sagger_code": f"SG-P6-{idx:04d}",
                "tier": 1,
                "piece_count": 3,
            },
        )

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        fr = pool.submit(do_retire)
        fl = pool.submit(do_load)
        fr.result(timeout=60)
        fl.result(timeout=60)
    elapsed_ms = (time.perf_counter() - started) * 1000

    row, lines = harness.snapshot(fid, h_chief)
    ok, reason, kind = _evaluate(outcomes, row, lines)
    return {
        "idx": idx,
        "fid": fid,
        "ok": ok,
        "kind": kind,
        "reason": reason,
        "retire_status": outcomes["retire"]["status"],
        "load_status": outcomes["load"]["status"],
        "line_count": len(lines),
        "elapsed_ms": round(elapsed_ms, 1),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="kilnfire-11 停用/装窑互斥 P6 并发压迫")
    parser.add_argument("--rounds", type=int, default=130, help="并发双请求轮次（P6 目标 >110，默认 130）")
    parser.add_argument("--base-url", default="", help="可选：已运行服务地址（如 http://127.0.0.1:12640）；缺省进程内 TestClient")
    args = parser.parse_args()

    print("=" * 72)
    print("kilnfire-11 race_kf_f11_retire · P6 停用窑次禁再装窑 并发压迫")
    print(f"模式: {args.base_url or 'in-process TestClient + 临时库'}")
    print(f"轮次: {args.rounds}（P6 目标 > {P6_TARGET}）  每轮 2 路并发 = {args.rounds * 2} 个双请求")
    print("=" * 72)

    harness = LiveHttpHarness(args.base_url) if args.base_url else InProcessHarness()
    try:
        h_chief = harness.login("chief")
        h_firer = harness.login("firer")
        results: list[dict] = []
        violations: list[dict] = []
        wall_start = time.perf_counter()
        for idx in range(1, args.rounds + 1):
            r = run_round(harness, h_chief, h_firer, idx)
            results.append(r)
            if not r["ok"]:
                violations.append(r)
            if idx % 20 == 0 or idx == args.rounds:
                kinds = Counter(x["kind"] for x in results)
                print(
                    f"  进度 {idx:>4}/{args.rounds}  违例 {len(violations):>3}  "
                    f"结局分布 {dict(kinds)}"
                )
        wall = time.perf_counter() - wall_start
        kinds = Counter(r["kind"] for r in results)
        trace_count = harness.lock_trace_count("f11-retire-load:", h_chief)
    finally:
        harness.close()

    print("-" * 72)
    print(f"总耗时 {wall:.2f}s  平均每轮 {wall * 1000 / max(args.rounds, 1):.1f}ms")
    print(f"结局分布: {dict(kinds)}")
    print(f"f11-retire-load 争用痕条数: {trace_count}")
    if violations:
        print(f"违例 {len(violations)} 条，前 10 条：")
        for v in violations[:10]:
            print(f"  [round {v['idx']} fid={v['fid']}] {v['kind']}: {v['reason']}")

    p6_pressure_ok = args.rounds > P6_TARGET
    invariant_ok = not violations
    passed = p6_pressure_ok and invariant_ok
    print("-" * 72)
    print(f"KF_F11_P6_ROUNDS={args.rounds} P6_TARGET_GT={P6_TARGET} "
          f"PRESSURE_OK={int(p6_pressure_ok)} INVARIANT_OK={int(invariant_ok)} "
          f"VIOLATIONS={len(violations)}")
    print(f"KF_F11_P6_RESULT={'PASS' if passed else 'FAIL'}")
    if not p6_pressure_ok:
        print(f"P6 压迫目标未达：轮次 {args.rounds} 必须 > {P6_TARGET}（用 --rounds 130 重跑）")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
