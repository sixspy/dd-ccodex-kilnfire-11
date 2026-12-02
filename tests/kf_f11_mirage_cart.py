"""kilnfire-11 · 失败测乙（页假绿）。

题面：盯点落在「停用态 ↔ 装窑行」错位，**禁止只把窑车装窑页置灰皮**。
窑车装窑页（``frontend/js/views/cart_load.js``）的装窑口必须：

1. 从服务端 ``/api/firings`` 拉取窑次档案并读其真实状态（停用态以服务端为准）；
2. 对 ``retired``（停用）窑次给出红色阻断映射（``tag-bad`` / 「停用/禁装」），
   并禁用提交，绝不能把停用窑次映成可装的绿色假绿；
3. 经静态资源服务实际下发的页面与仓库源文件同契约。

另用夹具验证后端把 ``retired`` 态如实暴露给页面。
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import db

REPO_ROOT = Path(__file__).resolve().parents[1]
CART_PAGE = REPO_ROOT / "frontend" / "js" / "views" / "cart_load.js"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kf_f11_mirage_cart.db"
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


def _login(client: TestClient) -> dict:
    r = client.post("/api/login", json={"username": "chief", "password": "kiln-demo"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _retired_firing(client: TestClient, h: dict, run_no: str) -> dict:
    f = client.post(
        "/api/firings",
        headers=h,
        json={"kiln_id": 1, "cart_id": 1, "run_no": run_no, "target_peak_c": 1260},
    )
    assert f.status_code == 200, f.text
    fid = f.json()["id"]
    r = client.post(f"/api/firings/{fid}/retire", headers=h, json={"reason": "窑次看板停用，装窑口须读态"})
    assert r.status_code == 200, r.text
    return r.json()


def test_cart_page_source_exists():
    assert CART_PAGE.is_file(), f"窑车装窑页缺失: {CART_PAGE}"


def test_api_reports_retired_state_to_loading_port(client):
    """夹具复现：停用档案打开后，装窑口经列表/详情读到的都是 retired 停用态。"""
    h = _login(client)
    retired = _retired_firing(client, h, "F-KF11-MIRAGE-001")
    assert retired["state"] == "retired"
    assert retired.get("retired_at")

    listed = client.get("/api/firings", headers=h).json()["items"]
    row = next(x for x in listed if x["id"] == retired["id"])
    assert row["state"] == "retired", "装窑口列表必须读到停用态"

    detail = client.get(f"/api/firings/{retired['id']}", headers=h)
    assert detail.status_code == 200
    assert detail.json()["state"] == "retired", "装窑口打开停用档案详情也必须是停用态"


def test_cart_page_reads_firing_state_from_server():
    src = CART_PAGE.read_text(encoding="utf-8")
    # 装窑口必须拉窑次列表读态，而不是写死/缓存可装
    assert "/api/firings" in src, "窑车装窑页必须从 /api/firings 读取窑次停用态"
    assert "retired" in src, "页面必须识别 retired 停用状态"
    assert "停用" in src, "页面必须有中文停用表达"


def test_cart_page_maps_retired_to_blocked_red_not_fake_green():
    src = CART_PAGE.read_text(encoding="utf-8")
    # 选中停用窑次的计算标志
    assert "retiredSelected" in src, "页面必须有「选中窑次是否停用」的响应式判定"
    # 提交按钮在停用选中时禁用（不是只改 CSS 皮，而是绑定状态）
    assert ':disabled="retiredSelected"' in src, "装窑提交按钮必须绑定停用态禁用"
    # 状态徽标映射：retired -> tag-bad（红/阻断），不得映射 tag-ok 假绿
    assert 'state === "retired" ? "tag-bad"' in src, "停用窑次必须映射红色阻断徽标，禁止映成可装绿"
    # 明确的阻断文案
    assert "禁止再写入正式装窑行" in src, "停用选中时必须明示禁止写入正式装窑行"
    assert "tag-bad" in src, "停用阻断分支必须使用 tag-bad 样式"


def test_served_cart_page_asset_carries_retired_guard(client):
    """经 FastAPI 静态挂载实际下发的窑车装窑页也要带停用守卫（防只改源文件未生效）。"""
    r = client.get("/assets/js/views/cart_load.js")
    assert r.status_code == 200, r.text
    src = r.text
    assert "/api/firings" in src
    assert "retiredSelected" in src
    assert ':disabled="retiredSelected"' in src
    assert "停用" in src


def test_cart_page_javascript_syntax_valid(tmp_path):
    """node 可用时对窑车装窑页做 ESM 语法检查（解析期即可抓模板/括号事故）。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("环境无 node，跳过 JS 语法检查")
    check_file = tmp_path / "cart_load.mjs"
    check_file.write_text(CART_PAGE.read_text(encoding="utf-8"), encoding="utf-8")
    proc = subprocess.run(
        [node, "--check", str(check_file)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"cart_load.js 语法错误:\n{proc.stderr}"
