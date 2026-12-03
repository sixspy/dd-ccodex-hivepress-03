"""hivepress-03 · 争用册（封存定级令牌互斥）。

场景：桶批缺封存令（sealed=0 / seal_token 空）时，并发双请求抢出正式定级证。
验收口径：
- 封存写口与定级出证写口共用令牌 ``seal:grade:fill:{fill_id}``，同名令牌互斥；
- 缺令双出证：两个并发请求都不得落正式定级证行，正式定级区零行；
- 落败/拒写只允许 400（缺封校验拒写）或 409（令牌争用），不得出现 200/5xx 落证；
- 互斥服务对同名活锁的第二次抢令必须 409（同演员也不得重入覆盖）。

配套脚本：``scripts/race_hp_f03_grade``（对真实 uvicorn 双请求压测）。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest


def _raw_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(os.environ["HIVEPRESS_DB"])
    conn.row_factory = sqlite3.Row
    return conn


def _link_stubs(client, auth) -> None:
    assert client.patch(
        "/api/stubs/humid", headers=auth, json={"linked": True, "last_rh": 52}
    ).status_code == 200


def _make_unsealed_fill(client, auth, code: str, *, drum_id: int = 2):
    _link_stubs(client, auth)
    supers = client.get("/api/supers?colony_id=2", headers=auth).json()
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={
            "session_code": f"EX-RACE-{code}",
            "colony_id": 2,
            "super_ids": [supers[0]["id"]],
            "note": "hivepress-03 争用册",
        },
    )
    assert r.status_code == 200, r.text
    session_id = r.json()["id"]
    r = client.post(
        "/api/fills",
        headers=auth,
        json={
            "fill_code": f"F-RACE-{code}",
            "session_id": session_id,
            "drum_id": drum_id,
            "kg_filled": 16.0,
            "as_shadow": False,
        },
    )
    assert r.status_code == 200, r.text
    return session_id, r.json()["id"]


def _formal_count_for(codes: list[str] | None = None, fill_id: int | None = None) -> int:
    conn = _raw_conn()
    try:
        if codes is not None:
            q = f"SELECT COUNT(*) FROM grade_tickets WHERE ticket_code IN ({','.join('?' * len(codes))})"
            return int(conn.execute(q, codes).fetchone()[0])
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM grade_tickets WHERE fill_id=? AND is_shadow=0 AND status='正式'",
                (fill_id,),
            ).fetchone()[0]
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1) 互斥服务本身：同名活令牌第二次抢令必须 409（不得同演员重入覆盖）
# ---------------------------------------------------------------------------

def test_hp03_mutex_strict_same_name_holder_blocks_reacquire(client, auth):
    lock = "seal:grade:fill:900001"
    r1 = client.post("/api/mutex/acquire", headers=auth, json={"lock_name": lock})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/mutex/acquire", headers=auth, json={"lock_name": lock})
    assert r2.status_code == 409
    assert "互斥" in r2.json()["detail"]
    rel = client.post("/api/mutex/release", headers=auth, json={"lock_name": lock})
    assert rel.status_code == 200
    # 释放后可再抢
    r3 = client.post("/api/mutex/acquire", headers=auth, json={"lock_name": lock})
    assert r3.status_code == 200
    client.post("/api/mutex/release", headers=auth, json={"lock_name": lock})


# ---------------------------------------------------------------------------
# 2) 缺令双出证：并发双请求 → 正式定级零行
# ---------------------------------------------------------------------------

def test_hp03_race_double__issue_without_seal_zero_formal_rows(client, auth):
    _, fid = _make_unsealed_fill(client, auth, "DUAL")
    codes = ["G-RACE-DUAL-0", "G-RACE-DUAL-1"]
    barrier = threading.Barrier(2)

    def fire(i: int):
        barrier.wait(timeout=60)
        return client.post(
            "/api/grades",
            headers=auth,
            json={"ticket_code": codes[i], "fill_id": fid, "as_shadow": False},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(fire, i) for i in range(2)]
        responses = [f.result(timeout=60) for f in futures]

    statuses = sorted(r.status_code for r in responses)
    assert all(s in (400, 409) for s in statuses), statuses
    assert not any(s == 200 for s in statuses), [r.text for r in responses]
    # 账实钉死：两枚证号在正式定级表均不存在，该桶批正式区零行
    assert _formal_count_for(codes=codes) == 0
    assert _formal_count_for(fill_id=fid) == 0

    mx = client.get("/api/mutex", headers=auth).json()
    assert any(t["lock_name"] == f"seal:grade:fill:{fid}" for t in mx["traces"])


@pytest.mark.parametrize("workers", [4, 8])
def test_hp03_race_many_concurrent_unsealed_issues_all_zero(client, auth, workers):
    _, fid = _make_unsealed_fill(client, auth, f"MANY{workers}")
    codes = [f"G-RACE-M{workers}-{i}" for i in range(workers)]
    barrier = threading.Barrier(workers)

    def fire(i: int):
        barrier.wait(timeout=60)
        return client.post(
            "/api/grades",
            headers=auth,
            json={"ticket_code": codes[i], "fill_id": fid, "as_shadow": False},
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fire, i) for i in range(workers)]
        responses = [f.result(timeout=90) for f in futures]

    assert all(r.status_code in (400, 409) for r in responses), [r.status_code for r in responses]
    assert _formal_count_for(codes=codes) == 0
    assert _formal_count_for(fill_id=fid) == 0


# ---------------------------------------------------------------------------
# 3) 封存与出证并发交错：无论调度如何，最终不得出现「未封却正式」错位行
# ---------------------------------------------------------------------------

def test_hp03_race_seal_vs_issue_never_creates_misaligned_formal(client, auth):
    _link_stubs(client, auth)
    supers = client.get("/api/supers?colony_id=2", headers=auth).json()
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={"session_code": "EX-RACE-CROSS", "colony_id": 2, "super_ids": [supers[0]["id"]]},
    )
    session_id = r.json()["id"]
    assert client.post(f"/api/sessions/{session_id}/close", headers=auth).status_code == 200
    r = client.post(
        "/api/fills",
        headers=auth,
        json={"fill_code": "F-RACE-CROSS", "session_id": session_id, "drum_id": 3, "kg_filled": 14.0},
    )
    fid = r.json()["id"]
    # 直接补一条采样，使定级侧一旦读到已封存即可开票（用独立连接，勿关应用共享连接）
    plant = _raw_conn()
    try:
        plant.execute(
            "INSERT INTO nectar_samples(fill_id,seq,moisture_pct,brix,source,captured_at) "
            "VALUES (?,?,?,?,'人工',datetime('now'))",
            (fid, 1, 17.6, 81.2),
        )
        plant.commit()
    finally:
        plant.close()

    barrier = threading.Barrier(2)

    def do_seal():
        barrier.wait(timeout=60)
        return client.post(f"/api/fills/{fid}/seal", headers=auth)

    def do_grade():
        barrier.wait(timeout=60)
        return client.post(
            "/api/grades",
            headers=auth,
            json={"ticket_code": "G-RACE-CROSS", "fill_id": fid, "as_shadow": False},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fs = pool.submit(do_seal)
        fg = pool.submit(do_grade)
        seal_resp = fs.result(timeout=60)
        grade_resp = fg.result(timeout=60)

    assert seal_resp.status_code == 200, seal_resp.text
    # 出证要么在封存生效后成功（账实对齐），要么被缺封闸拒写（零行）
    if grade_resp.status_code == 200:
        row = grade_resp.json()
        assert row["seal_aligned"] is True
        assert row["fill_seal_token"] == seal_resp.json()["seal_token"]
    else:
        assert grade_resp.status_code in (400, 409)
        assert _formal_count_for(codes=["G-RACE-CROSS"]) == 0

    # 终态核账：不存在绑在未封存桶批上的正式证
    raw = _raw_conn()
    try:
        bad = raw.execute(
            """
            SELECT COUNT(*) FROM grade_tickets g
            JOIN drum_fills f ON f.id = g.fill_id
            WHERE g.is_shadow=0 AND g.status='正式'
              AND (f.sealed=0 OR f.seal_token='')
            """
        ).fetchone()[0]
        assert bad == 0
    finally:
        raw.close()
