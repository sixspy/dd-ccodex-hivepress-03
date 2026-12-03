"""hivepress-03 · 乙册分册（定级出证页假绿）。

盯点：定级出证页把「未封存桶批」映成「可出证」的假绿——
绿色出具按钮常亮、下拉里未封存批与已封存批同权、正式证表只显证号不显封存戳。

本文件与 ``hp_f03_need_seal.py`` 分册：一个盯落库事务，一个盯页面映象，
禁止用同构的角标改色/救绿同时糊弄两册。修复后页面必须：
1. 定级证表同行同屏展示「封存戳」（令牌前缀 + 封存时间）与证号；
2. 缺封存戳的正式证显示红色「错位」标记，不得渲染成绿色/琥珀「正式」；
3. 选中未封存桶批且未勾影子时，出证闸变红、出具按钮禁用；
4. 页面数据契约里每张证带 ``seal_aligned / misaligned`` 对齐位。
"""
from __future__ import annotations

import os
import re
import sqlite3

import app as app_mod

GRADE_PAGE = "/grade.html"
DRUMS_PAGE = "/drums.html"


def _raw_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(os.environ["HIVEPRESS_DB"])
    conn.row_factory = sqlite3.Row
    return conn


def _link_stubs(client, auth) -> None:
    assert client.patch(
        "/api/stubs/humid", headers=auth, json={"linked": True, "last_rh": 52}
    ).status_code == 200
    assert client.patch(
        "/api/stubs/optics", headers=auth, json={"linked": True, "last_brix": 81.5}
    ).status_code == 200


def _make_unsealed_fill(client, auth, code: str, *, drum_id: int = 2):
    _link_stubs(client, auth)
    supers = client.get("/api/supers?colony_id=2", headers=auth).json()
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={
            "session_code": f"EX-MIRAGE-{code}",
            "colony_id": 2,
            "super_ids": [supers[0]["id"]],
            "note": "hivepress-03 幻影册",
        },
    )
    assert r.status_code == 200, r.text
    session_id = r.json()["id"]
    r = client.post(
        "/api/fills",
        headers=auth,
        json={
            "fill_code": f"F-MIRAGE-{code}",
            "session_id": session_id,
            "drum_id": drum_id,
            "kg_filled": 18.0,
            "as_shadow": False,
        },
    )
    assert r.status_code == 200, r.text
    return session_id, r.json()


def _plant_rogue_formal_cert(fill_id: int, ticket_code: str) -> int:
    conn = app_mod.db()
    cur = conn.execute(
        """
        INSERT INTO grade_tickets(
            ticket_code, fill_id, grade, moisture_pct, brix,
            is_shadow, status, operator, created_at
        ) VALUES (?,?,?,?,?,0,'正式','hp03-mirage-fixture','2026-12-03T00:00:00+00:00')
        """,
        (ticket_code, fill_id, "一等", 18.6, 79.2),
    )
    conn.commit()
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# 页面静态契约：封存戳与证号同屏、未封存不出假绿
# ---------------------------------------------------------------------------

def test_hp03_grade_page_contains_seal_stamp_and_issue_gate(client, auth):
    html = client.get(GRADE_PAGE, headers=auth)
    assert html.status_code == 200
    text = html.text

    # 表头/单元格必须有「封存戳」一列，与证号同表同屏
    assert "封存戳" in text
    # 行渲染必须使用后端对齐字段与封存令牌
    assert "fill_seal_token" in text
    assert "seal_aligned" in text or "misaligned" in text
    # 未封存 → 红色闸位 + 按钮禁用接线
    assert 'id="seal_gate"' in text
    assert "updateIssueGate" in text
    assert "issueBtn.disabled" in text
    assert "gate-bad" in text
    assert "row-misaligned" in text
    # 不得再把未封存桶批静默放进可出证下拉（选项须带 data-sealed 闸标记）
    assert "data-sealed" in text


def test_hp03_grade_page_does_not_paint_unsealed_as_issuable_green(client, auth):
    text = client.get(GRADE_PAGE, headers=auth).text
    # 出具按钮初始必须具备禁用态控制（由 updateIssueGate 按选中批驱动），
    # 且禁用逻辑里未封存正式路径为 disabled=true
    assert re.search(r"issueBtn\.disabled\s*=\s*true", text)
    # 假绿话术不得出现：未封存选项文案必须明示禁正式出证
    assert "禁正式出证" in text or "禁止出具正式定级证" in text
    # 错位行必须走 bad 红章，而不是 seal 琥珀/普通绿章
    assert "HP.badge(\"错位" in text or "badge bad" in text


def test_hp03_drums_page_exposes_seal_stamp_write_port(client, auth):
    """封存写口页同样要露出封存戳，与定级页分册但同源，禁止只改定级页角标。"""
    text = client.get(DRUMS_PAGE, headers=auth).text
    assert "封存戳" in text
    assert "seal_token" in text


# ---------------------------------------------------------------------------
# 数据契约 + 页面数据映象：事故夹具在出证页数据里必须是红错位，不是绿正式
# ---------------------------------------------------------------------------

def test_hp03_mirage_api_flags_unsealed_formal_cert_as_misaligned(client, auth):
    _, fill = _make_unsealed_fill(client, auth, "GREEN")
    fid = fill["id"]
    rogue_id = _plant_rogue_formal_cert(fid, "G-MIRAGE-ROGUE")

    grades = client.get("/api/grades", headers=auth).json()
    rogue = next(g for g in grades if g["id"] == rogue_id)
    assert rogue["status"] == "正式" and rogue["is_shadow"] == 0  # 事故行外观是正式
    assert rogue["misaligned"] is True                          # 对齐位却是错位
    assert rogue["seal_aligned"] is False
    assert rogue["fill_sealed"] == 0
    assert not rogue["fill_seal_token"]

    dash = client.get("/api/dashboard", headers=auth).json()["grades"]
    assert dash["misaligned_count"] >= 1
    # 假绿的核心：正式计数不得把错位证算进正式区
    assert dash["formal_count"] == 0


def test_hp03_mirage_page_data_shape_for_aligned_cert(client, auth):
    """正路：结场→封存→采样→出证后，页面数据行带齐封存戳，可供同屏渲染。"""
    _link_stubs(client, auth)
    supers = client.get("/api/supers?colony_id=2", headers=auth).json()
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={"session_code": "EX-MIRAGE-OK", "colony_id": 2, "super_ids": [supers[0]["id"]]},
    )
    sid = r.json()["id"]
    assert client.post(f"/api/sessions/{sid}/close", headers=auth).status_code == 200
    r = client.post(
        "/api/fills",
        headers=auth,
        json={"fill_code": "F-MIRAGE-OK", "session_id": sid, "drum_id": 3, "kg_filled": 12.0},
    )
    fid = r.json()["id"]
    sealed = client.post(f"/api/fills/{fid}/seal", headers=auth).json()
    assert client.post(
        "/api/samples",
        headers=auth,
        json={"fill_id": fid, "moisture_pct": 17.8, "brix": 80.5},
    ).status_code == 200
    g = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": "G-MIRAGE-OK", "fill_id": fid, "as_shadow": False},
    )
    assert g.status_code == 200, g.text
    row = g.json()
    assert row["seal_aligned"] is True and row["misaligned"] is False
    assert row["fill_seal_token"] == sealed["seal_token"]
    assert len(row["fill_seal_token"]) == 16  # secrets.token_hex(8)
