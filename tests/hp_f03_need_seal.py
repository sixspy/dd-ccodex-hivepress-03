"""hivepress-03 · 甲册（落库事务钉死）。

能力主链：**未封存桶批禁止出具正式定级证**。

甲写法口径（本轮锁册，不与乙路混用）：
- 封存校验与正式定级证落表必须在同一数据库事务内完成；
- 校验失败（缺封存戳 / sealed=0）时整体回滚，正式定级区保持零新增行；
- 封存写口与定级出证写口共用 ``seal:grade:fill:{fill_id}`` 令牌互斥；
- 先用夹具「未封存桶批却落正式定级证」复现错位事故，读模型必须标红，不得认成合法正式证。

盯点：封存戳与定级证错位；禁止只改定级页角标。
"""
from __future__ import annotations

import os
import sqlite3

import pytest

import app as app_mod


# ---------------------------------------------------------------------------
# 夹具与账实核对工具
# ---------------------------------------------------------------------------

def _raw_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(os.environ["HIVEPRESS_DB"])
    conn.row_factory = sqlite3.Row
    return conn


def _link_stubs(client, auth) -> None:
    assert (
        client.patch(
            "/api/stubs/humid", headers=auth, json={"linked": True, "last_rh": 52}
        ).status_code
        == 200
    )
    assert (
        client.patch(
            "/api/stubs/optics", headers=auth, json={"linked": True, "last_brix": 81.5}
        ).status_code
        == 200
    )


def _make_unsealed_fill(client, auth, code: str, *, drum_id: int = 2, kg: float = 20.0):
    """建到「场次已开、桶批已起草、但桶批未封存」的状态（不结场、不封存）。"""
    _link_stubs(client, auth)
    supers = client.get("/api/supers?colony_id=2", headers=auth).json()
    assert supers, "种子蜂群 2 应有继箱"
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={
            "session_code": f"EX-HP03-{code}",
            "colony_id": 2,
            "super_ids": [supers[0]["id"]],
            "note": "hivepress-03 甲册",
        },
    )
    assert r.status_code == 200, r.text
    session_id = r.json()["id"]
    r = client.post(
        "/api/fills",
        headers=auth,
        json={
            "fill_code": f"F-HP03-{code}",
            "session_id": session_id,
            "drum_id": drum_id,
            "kg_filled": kg,
            "as_shadow": False,
        },
    )
    assert r.status_code == 200, r.text
    fill = r.json()
    assert fill["sealed"] == 0
    assert fill["seal_token"] == ""
    return session_id, fill


def _make_sealed_fill_with_sample(client, auth, code: str, *, drum_id: int = 3):
    """完整走到「结场 → 封存（带封存戳）→ 采样」，返回 (session_id, fill)。"""
    _link_stubs(client, auth)
    supers = client.get("/api/supers?colony_id=2", headers=auth).json()
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={
            "session_code": f"EX-HP03-{code}",
            "colony_id": 2,
            "super_ids": [supers[0]["id"]],
            "note": "hivepress-03 甲册正路",
        },
    )
    assert r.status_code == 200, r.text
    session_id = r.json()["id"]
    assert client.post(f"/api/sessions/{session_id}/close", headers=auth).status_code == 200
    r = client.post(
        "/api/fills",
        headers=auth,
        json={
            "fill_code": f"F-HP03-{code}",
            "session_id": session_id,
            "drum_id": drum_id,
            "kg_filled": 15.0,
            "as_shadow": False,
        },
    )
    assert r.status_code == 200, r.text
    fill_id = r.json()["id"]
    sealed = client.post(f"/api/fills/{fill_id}/seal", headers=auth)
    assert sealed.status_code == 200, sealed.text
    assert sealed.json()["sealed"] == 1
    assert sealed.json()["seal_token"]
    sample = client.post(
        "/api/samples",
        headers=auth,
        json={"fill_id": fill_id, "moisture_pct": 17.5, "brix": 81.0},
    )
    assert sample.status_code == 200, sample.text
    return session_id, client.get(f"/api/fills", headers=auth).json() and next(
        f for f in client.get("/api/fills", headers=auth).json() if f["id"] == fill_id
    )


def _plant_rogue_formal_cert(fill_id: int, ticket_code: str = "G-HP03-ROGUE") -> int:
    """夹具「未封存桶批却落正式定级证」：绕过出证落库路径直插正式证行，复现事故。"""
    conn = app_mod.db()
    cur = conn.execute(
        """
        INSERT INTO grade_tickets(
            ticket_code, fill_id, grade, moisture_pct, brix,
            is_shadow, status, operator, created_at
        ) VALUES (?,?,?,?,?,0,'正式','hp03-fixture','2026-12-03T00:00:00+00:00')
        """,
        (ticket_code, fill_id, "特等", 17.2, 82.0),
    )
    conn.commit()
    return int(cur.lastrowid)


def _formal_ticket_count(fill_id: int) -> int:
    conn = _raw_conn()
    try:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM grade_tickets WHERE fill_id=? AND is_shadow=0 AND status='正式'",
                (fill_id,),
            ).fetchone()[0]
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1) 先复现事故：夹具落「未封存桶批 + 正式定级证」错位行
# ---------------------------------------------------------------------------

def test_hp03_fixture_reproduces_unsealed_batch_with_formal_cert(client, auth):
    _, fill = _make_unsealed_fill(client, auth, "FIXTURE")
    fid = fill["id"]

    rogue_id = _plant_rogue_formal_cert(fid)
    assert _formal_ticket_count(fid) == 1  # 事故行确已落表

    grades = client.get("/api/grades", headers=auth).json()
    rogue = next(g for g in grades if g["id"] == rogue_id)
    # 读模型必须认出错位：不得把缺封存戳的正式证映成合法正式
    assert rogue["misaligned"] is True
    assert rogue["seal_aligned"] is False
    assert not rogue.get("fill_seal_token")

    board = client.get("/api/dashboard", headers=auth).json()["grades"]
    assert board["misaligned_count"] == 1
    # 正式计数只认账实对齐的正式证
    assert board["formal_count"] == 0


# ---------------------------------------------------------------------------
# 2) 甲写法核心：未封存请求出正式证 → 400 + 同事务回滚 + 正式区零新增 + 审计拒写
# ---------------------------------------------------------------------------

def test_hp03_unsealed_formal_issue_inserts_no_formal_row(client, auth):
    _, fill = _make_unsealed_fill(client, auth, "NEED-SEAL")
    fid = fill["id"]
    assert _formal_ticket_count(fid) == 0

    r = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": "G-HP03-BAD-01", "fill_id": fid, "as_shadow": False},
    )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "未封存" in detail and ("封存戳" in detail or "封存" in detail)

    # 失败时正式定级区保持零新增行（独立连接核账）
    assert _formal_ticket_count(fid) == 0
    conn = _raw_conn()
    try:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM grade_tickets WHERE ticket_code=?",
                ("G-HP03-BAD-01",),
            ).fetchone()[0]
            == 0
        )
        # 不得留下 grade.issue 审计（只有拒写审计）
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM event_journal WHERE verb='grade.issue'"
            ).fetchone()[0]
            == 0
        )
        deny = conn.execute(
            "SELECT verb, subject, payload FROM event_journal WHERE verb='grade.deny_seal' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert deny is not None, "拒写必须落审计（审计服务留痕）"
        assert f"fill:{fid}" in deny["subject"]
    finally:
        conn.close()

    journal = client.get("/api/journal?limit=200", headers=auth).json()
    assert any(j["verb"] == "grade.deny_seal" and f"fill:{fid}" in j["subject"] for j in journal)


def test_hp03_repeated_denials_keep_formal_area_zero(client, auth):
    _, fill = _make_unsealed_fill(client, auth, "REPEAT")
    fid = fill["id"]
    for i in range(3):
        r = client.post(
            "/api/grades",
            headers=auth,
            json={"ticket_code": f"G-HP03-BAD-R{i}", "fill_id": fid, "as_shadow": False},
        )
        assert r.status_code == 400
    assert _formal_ticket_count(fid) == 0


# ---------------------------------------------------------------------------
# 3) 封存 ↔ 定级共用令牌；正路出证返回同屏对齐字段
# ---------------------------------------------------------------------------

def test_hp03_seal_and_grade_share_seal_grade_token(client, auth):
    _, fill = _make_sealed_fill_with_sample(client, auth, "TOKEN")
    fid = fill["id"]
    assert fill["seal_token"]

    r = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": "G-HP03-ALIGNED", "fill_id": fid, "as_shadow": False},
    )
    assert r.status_code == 200, r.text
    ticket = r.json()
    assert ticket["seal_aligned"] is True
    assert ticket["misaligned"] is False
    assert ticket["fill_sealed"] == 1
    assert ticket["fill_seal_token"] == fill["seal_token"]
    assert ticket["fill_sealed_at"]

    mx = client.get("/api/mutex", headers=auth).json()
    lock_names = {t["lock_name"] for t in mx["traces"]}
    # 封存写口与定级出证写口必须落在同一枚封存定级令牌上
    assert f"seal:grade:fill:{fid}" in lock_names
    # 旧的分散令牌不得再作为正式出证的互斥口
    assert f"grade:fill:{fid}" not in lock_names


def test_hp03_promote_shadow_still_gated_by_seal_stamp(client, auth):
    """影子证升正也是正式化落表路径：缺封戳同样必须同事务拒写、零正式行。"""
    session_id, fill = _make_unsealed_fill(client, auth, "PROMOTE-GATE")
    fid = fill["id"]
    # 显式影子证（空桩已接通，给读数）
    r = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": "G-HP03-SHADOW", "fill_id": fid, "as_shadow": True},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    assert r.json()["is_shadow"] == 1

    bad = client.post(f"/api/grades/{sid}/promote", headers=auth)
    assert bad.status_code == 400
    assert "封存" in bad.json()["detail"]
    assert _formal_ticket_count(fid) == 0

    # 补齐结场 → 正式封存（盖封存戳）→ 升正成功，升正后账实对齐
    assert client.post(f"/api/sessions/{session_id}/close", headers=auth).status_code == 200
    sealed = client.post(f"/api/fills/{fid}/seal", headers=auth)
    assert sealed.status_code == 200, sealed.text
    assert sealed.json()["seal_token"]

    ok = client.post(f"/api/grades/{sid}/promote", headers=auth)
    assert ok.status_code == 200, ok.text
    promoted = ok.json()
    assert promoted["is_shadow"] == 0 and promoted["status"] == "正式"
    assert promoted["seal_aligned"] is True
    assert _formal_ticket_count(fid) == 1


def test_hp03_unknown_fill_still_404(client, auth):
    r = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": "G-HP03-NOFILL", "fill_id": 999999, "as_shadow": False},
    )
    assert r.status_code == 404
