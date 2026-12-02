"""kilnfire-11 · 争用失败测（锁假绿）。

题面：停用（retire）与装窑（load）两路抢「停用装窑互斥」；
若无同事务串行化/互斥，并发双请求会「无锁双成」——停用返回成功的同时
正式装窑行照样插入，三假绿（写口/页面/锁）之一的锁假绿。

本测用 Barrier 把两路请求同时放出，多轮夹具并发压测，断言互斥不变量：

* 每轮停用必成功且窑次落 ``retired``（带 ``retired_at``）；
* 不存在 ``created_at >= retired_at`` 的正式装窑行
  （即停用提交之后不得再有正式行；停用前已提交的行属合法先装）；
* 装窑响应只可能是 ``200``（抢在停用前落行）或 ``409``（被停用态拦截），
  且 ``409`` 时正式装窑册零新增行。

P6 级 >110 轮的压迫由 ``scripts/race_kf_f11_retire.py`` 承担；
本文件保留快速但真实的线程并发断言。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from backend import db

ROUNDS = 24
BURST_AFTER_RETIRE = 12


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kf_f11_race_ret.db"
    monkeypatch.setenv("KILNFIRE_DB", str(dbfile))

    from backend import auth
    from app import create_app, seed_if_empty

    conn = db.connect()
    db.init_schema(conn)
    auth.ensure_users(conn)
    seed_if_empty(conn)
    conn.commit()
    conn.close()

    application = create_app()
    with TestClient(application) as c:
        yield c


def _login(client: TestClient, username: str) -> dict:
    r = client.post("/api/login", json={"username": username, "password": "kiln-demo"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _create_firing(client: TestClient, h: dict, run_no: str) -> int:
    r = client.post(
        "/api/firings",
        headers=h,
        json={"kiln_id": 1, "cart_id": 1, "run_no": run_no, "target_peak_c": 1260},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _firing_row(firing_id: int) -> dict:
    conn = db.connect()
    try:
        row = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        assert row is not None
        return row
    finally:
        conn.close()


def _lines(firing_id: int) -> list[dict]:
    conn = db.connect()
    try:
        return db.rows(conn, "SELECT * FROM loading_lines WHERE firing_id=? ORDER BY id", (firing_id,))
    finally:
        conn.close()


def _race_one_round(client: TestClient, h_chief: dict, h_firer: dict, idx: int) -> dict:
    """同一窑次上同时发 retire 与 load 双请求。"""
    fid = _create_firing(client, h_chief, f"F-KF11-RACE-{idx:03d}")
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def do_retire() -> None:
        barrier.wait(timeout=20)
        outcomes["retire"] = client.post(
            f"/api/firings/{fid}/retire",
            headers=h_chief,
            json={"reason": f"race-round-{idx}"},
        )

    def do_load() -> None:
        barrier.wait(timeout=20)
        outcomes["load"] = client.post(
            "/api/loading",
            headers=h_firer,
            json={
                "cart_id": 1,
                "firing_id": fid,
                "sagger_code": f"SG-RACE-{idx:03d}",
                "tier": 1,
                "piece_count": 3,
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fr = pool.submit(do_retire)
        fl = pool.submit(do_load)
        fr.result(timeout=40)
        fl.result(timeout=40)

    rr = outcomes["retire"]
    lr = outcomes["load"]
    assert isinstance(rr, object) and hasattr(rr, "status_code")
    assert isinstance(lr, object) and hasattr(lr, "status_code")

    row = _firing_row(fid)
    lines = _lines(fid)
    violation: str | None = None

    if rr.status_code != 200:
        violation = f"retire 失败 status={rr.status_code} body={rr.text}"
    elif row["state"] != "retired":
        violation = f"retire 后状态为 {row['state']!r}，非 retired"
    elif not row.get("retired_at"):
        violation = "retired 行缺少 retired_at"
    else:
        for ln in lines:
            if ln["created_at"] >= row["retired_at"]:
                violation = (
                    f"停用后仍落正式装窑行 line_id={ln['id']} "
                    f"line_created={ln['created_at']} >= retired_at={row['retired_at']}"
                )
                break
        if lr.status_code == 200 and not lines:
            violation = "load 返回 200 但 loading_lines 无行"
        if lr.status_code not in (200, 409):
            violation = f"load 出现非预期状态 {lr.status_code}: {lr.text}"
        if lr.status_code == 409 and lines:
            violation = f"load 被 409 拒绝但仍有 {len(lines)} 行正式装窑"

    return {
        "idx": idx,
        "fid": fid,
        "retire_status": rr.status_code,
        "load_status": lr.status_code,
        "line_count": len(lines),
        "violation": violation,
    }


def test_concurrent_retire_and_load_satisfy_mutex_invariant(client):
    h_chief = _login(client, "chief")
    h_firer = _login(client, "firer")
    results = [_race_one_round(client, h_chief, h_firer, i) for i in range(ROUNDS)]

    violations = [r for r in results if r["violation"]]
    assert not violations, "争用出现无锁双成/错位:\n" + "\n".join(
        f"round {r['idx']} fid={r['fid']}: {r['violation']}" for r in violations
    )

    blocked = sum(1 for r in results if r["load_status"] == 409)
    load_first = sum(1 for r in results if r["load_status"] == 200)
    assert blocked + load_first == ROUNDS
    # 两种串行化结局都允许，但每轮不得违例；打印分布便于压测脚本对齐口径
    print(f"\n[kf_f11_race] rounds={ROUNDS} retire_won_blocked={blocked} load_won_first={load_first}")


def test_burst_loads_against_already_retired_firing_all_blocked(client):
    """停用态已落库后，12 路并发装窑必须全部被互斥拦截且零行。"""
    h = _login(client, "chief")
    fid = _create_firing(client, h, "F-KF11-RACE-BURST")
    rr = client.post(f"/api/firings/{fid}/retire", headers=h, json={"reason": "burst"})
    assert rr.status_code == 200, rr.text

    barrier = threading.Barrier(BURST_AFTER_RETIRE)
    statuses: list[int] = []
    lock = threading.Lock()

    def one_load(i: int) -> None:
        barrier.wait(timeout=20)
        r = client.post(
            "/api/loading",
            headers=h,
            json={
                "cart_id": 1,
                "firing_id": fid,
                "sagger_code": f"SG-BURST-{i:02d}",
                "tier": 1,
                "piece_count": 1,
            },
        )
        with lock:
            statuses.append(r.status_code)

    with ThreadPoolExecutor(max_workers=BURST_AFTER_RETIRE) as pool:
        list(pool.map(one_load, range(BURST_AFTER_RETIRE)))

    assert len(statuses) == BURST_AFTER_RETIRE
    assert all(s == 409 for s in statuses), f"并发装窑状态分布异常: {sorted(statuses)}"
    assert _lines(fid) == []


def test_f11_contention_traces_are_visible_on_lock_surface(client):
    """争用锁面（/api/locks → contention_traces）必须能看到 f11 互斥键痕迹。"""
    h = _login(client, "chief")
    hf = _login(client, "firer")
    _race_one_round(client, h, hf, 900)
    locks = client.get("/api/locks", headers=h).json()
    keys = {t["lock_key"] for t in locks["traces"]}
    assert any(k.startswith("f11-retire-load:") for k in keys), f"争用痕缺少 f11 互斥键: {keys}"


def test_generic_lock_service_still_serializes_second_holder(client):
    """锁争用服务既有语义不被破坏：同一锁键第二持锁人 409。"""
    h_chief = _login(client, "chief")
    h_firer = _login(client, "firer")
    key = "f11-lock-service-smoke"
    first = client.post("/api/locks/acquire", headers=h_chief, json={"lock_key": key, "ttl_seconds": 60})
    assert first.status_code == 200, first.text
    second = client.post("/api/locks/acquire", headers=h_firer, json={"lock_key": key, "ttl_seconds": 60})
    assert second.status_code == 409, second.text
    # 清理持锁，避免影响同库其他用例（独立临时库，非必须，保持整洁）
    client.post("/api/locks/release", headers=h_chief, params={"lock_key": key})
