"""kilnfire-11 · 失败测甲（写口假绿）。

题面：窑次档案已标「停用」，窑车装窑口却仍写入正式装窑行。
本测钉死 **甲路径**：停用态校验与正式装窑在同一事务内完成；
窑次停用后，``POST /api/loading`` 必须被拒绝，且正式装窑册
（``loading_lines``）不得出现该窑次的新行。

红证要求：本文件在修复前运行必须先红（停用端点缺失 / 停用态不校验）。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend import db


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kf_f11_retire_load.db"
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


def _login(client: TestClient, username: str = "chief") -> dict:
    r = client.post("/api/login", json={"username": username, "password": "kiln-demo"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _create_firing(client: TestClient, h: dict, run_no: str) -> dict:
    r = client.post(
        "/api/firings",
        headers=h,
        json={
            "kiln_id": 1,
            "cart_id": 1,
            "run_no": run_no,
            "target_peak_c": 1260,
            "note": "kilnfire-11 夹具",
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _lines_for_firing(firing_id: int) -> list[dict]:
    conn = db.connect()
    try:
        return db.rows(conn, "SELECT * FROM loading_lines WHERE firing_id=? ORDER BY id", (firing_id,))
    finally:
        conn.close()


def test_active_firing_can_take_formal_line_as_control(client):
    """正对照：未停用窑次的正式装窑行应正常落库。"""
    h = _login(client)
    firing = _create_firing(client, h, "F-KF11-RET-CTRL")
    r = client.post(
        "/api/loading",
        headers=h,
        json={
            "cart_id": 1,
            "firing_id": firing["id"],
            "sagger_code": "SG-CTRL-01",
            "tier": 1,
            "piece_count": 4,
        },
    )
    assert r.status_code == 200, r.text
    lines = _lines_for_firing(firing["id"])
    assert len(lines) == 1
    assert lines[0]["sagger_code"] == "SG-CTRL-01"


def test_retired_firing_blocks_formal_loading_and_adds_no_row(client):
    """甲路径核心：停用后装窑写口拒绝，正式装窑册无新行。"""
    h = _login(client)
    firing = _create_firing(client, h, "F-KF11-RET-AFTER")
    fid = firing["id"]

    # 停用前已有一笔合法正式行
    ok = client.post(
        "/api/loading",
        headers=h,
        json={"cart_id": 1, "firing_id": fid, "sagger_code": "SG-BEFORE", "tier": 1, "piece_count": 4},
    )
    assert ok.status_code == 200, ok.text
    assert len(_lines_for_firing(fid)) == 1

    # 窑次档案标停用（窑次看板/停用动作落库）
    retired = client.post(
        f"/api/firings/{fid}/retire",
        headers=h,
        json={"reason": "kilnfire-11：窑次档案停用，禁再装窑"},
    )
    assert retired.status_code == 200, retired.text
    body = retired.json()
    assert body["state"] == "retired"
    assert body.get("retired_at")  # 停用态必须有时间戳，供装窑口读态/争用判定

    # 停用后装窑口仍尝试写正式行 -> 必须同事务拦截
    blocked = client.post(
        "/api/loading",
        headers=h,
        json={"cart_id": 1, "firing_id": fid, "sagger_code": "SG-AFTER-RETIRE", "tier": 2, "piece_count": 6},
    )
    assert blocked.status_code in (400, 409), blocked.text
    detail = blocked.json().get("detail", "")
    assert "停用" in detail, f"拦截文案必须点明停用态: {detail!r}"

    # 甲路径铁证：正式装窑册仍只有停用前那一行，无停用后新行
    lines = _lines_for_firing(fid)
    assert len(lines) == 1, f"停用窑次不得新增正式装窑行，实际: {lines}"
    assert lines[0]["sagger_code"] == "SG-BEFORE"

    # 审计可追：停用动作与拦截动作都要在操作审计页落痕
    audited = client.get("/api/audit?limit=500", headers=h).json()["items"]
    assert any(a["action"] == "firing.retire" and a["entity"] == f"firing:{fid}" for a in audited)
    assert any(
        a["action"] == "loading.blocked_retired" and a["entity"] == f"firing:{fid}" for a in audited
    ), "停用后装窑被拦截应写审计，供收工审计页核对"


def test_retire_is_terminal_and_repeated_retire_conflicts(client):
    h = _login(client)
    firing = _create_firing(client, h, "F-KF11-RET-DUP")
    first = client.post(f"/api/firings/{firing['id']}/retire", headers=h, json={"reason": "x"})
    assert first.status_code == 200, first.text
    second = client.post(f"/api/firings/{firing['id']}/retire", headers=h, json={})
    assert second.status_code == 409, second.text


def test_retire_unknown_firing_404(client):
    h = _login(client)
    r = client.post("/api/firings/999999/retire", headers=h, json={})
    assert r.status_code == 404


def test_loading_without_firing_reference_remains_allowed(client):
    """不绑定窑次的窑车层位行（与停用窑次无关）不受影响。"""
    h = _login(client)
    r = client.post(
        "/api/loading",
        headers=h,
        json={"cart_id": 2, "sagger_code": "SG-NO-FIRING", "tier": 1, "piece_count": 2},
    )
    assert r.status_code == 200, r.text
    assert r.json()["firing_id"] is None
