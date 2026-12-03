"""采样与定级出证（hivepress-03 · 甲写法锁定）。

甲写法口径：正式定级证的「封存校验 + 落表」必须在同一数据库事务内，
并在封存↔定级共用令牌 ``seal:grade:fill:{fill_id}`` 临界区内执行。
桶批缺封存戳时整笔拒写、事务回滚，正式定级区保持零新增行，拒写落审计。

显式 ``as_shadow=True`` 的影子证是独立的可选通道（不进正式区）；
影子证升正同样经过封存戳事务闸，封存齐套前零触正式行。
"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import optics_stub, store
from backend.mutex import fill_seal_grade_lock, guarded
from backend.policy import (
    PolicyError,
    grade_from_metrics,
    has_seal_stamp,
)

_TICKET_SELECT = """
    SELECT g.*, f.fill_code, f.sealed AS fill_sealed,
           f.seal_token AS fill_seal_token,
           f.sealed_at AS fill_sealed_at,
           d.drum_code
    FROM grade_tickets g
    JOIN drum_fills f ON f.id = g.fill_id
    JOIN drum_units d ON d.id = f.drum_id
"""


def list_samples(conn, fill_id: int | None = None) -> list[dict]:
    if fill_id is None:
        return store.fetchall(conn, "SELECT * FROM nectar_samples ORDER BY id DESC")
    return store.fetchall(
        conn,
        "SELECT * FROM nectar_samples WHERE fill_id=? ORDER BY seq",
        (fill_id,),
    )


def capture_sample(
    conn,
    *,
    fill_id: int,
    moisture_pct: float | None,
    brix: float | None,
    actor: str,
) -> dict:
    fill = store.fetchone(conn, "SELECT * FROM drum_fills WHERE id=?", (fill_id,))
    if not fill:
        raise LookupError("桶批不存在")
    if not fill["sealed"]:
        raise PolicyError("未封存桶批禁止采样定级")

    source = "人工"
    if moisture_pct is None or brix is None:
        if not optics_stub.is_linked(conn):
            raise PolicyError("折光仪空桩未接通，禁止用本地缓存顶替实测")
        state = optics_stub.get_state(conn)
        if state.get("last_brix") is None:
            raise PolicyError("折光仪空桩无有效读数")
        # 空桩只给糖度；湿度由人工补，或用 brix 反推示意水分上限
        brix = float(state["last_brix"]) if brix is None else float(brix)
        if moisture_pct is None:
            moisture_pct = max(16.0, 95.0 - brix)
        source = "折光仪"

    prev = store.fetchone(
        conn,
        "SELECT COALESCE(MAX(seq),0) AS m FROM nectar_samples WHERE fill_id=?",
        (fill_id,),
    )
    seq = int(prev["m"]) + 1 if prev else 1
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        """INSERT INTO nectar_samples(fill_id, seq, moisture_pct, brix, source, captured_at)
           VALUES (?,?,?,?,?,?)""",
        (fill_id, seq, moisture_pct, brix, source, now),
    )
    sid = cur.lastrowid
    store.write_journal(
        conn,
        actor,
        "sample.capture",
        f"sample:{sid}",
        {"moisture": moisture_pct, "brix": brix, "source": source},
    )
    conn.commit()
    return store.fetchone(conn, "SELECT * FROM nectar_samples WHERE id=?", (sid,))


def _decorate_ticket(row: dict | None) -> dict | None:
    """账实对齐位：正式证必须绑定带封存戳的已封存桶批。

    - ``seal_aligned``：该行是否与封存戳账实相符（影子证不参与正式对齐）；
    - ``misaligned``：外观是正式证却缺封存戳——页面必须红标，禁止假绿。
    """
    if row is None:
        return None
    formal = (not row.get("is_shadow")) and row.get("status") == "正式"
    stamp_ok = bool(row.get("fill_sealed")) and bool(row.get("fill_seal_token"))
    row["seal_aligned"] = (not formal) or stamp_ok
    row["misaligned"] = bool(formal and not stamp_ok)
    return row


def list_tickets(conn) -> list[dict]:
    rows = store.fetchall(conn, _TICKET_SELECT + " ORDER BY g.id DESC")
    return [_decorate_ticket(r) for r in rows]


def get_ticket(conn, ticket_id: int) -> dict | None:
    row = store.fetchone(conn, _TICKET_SELECT + " WHERE g.id=?", (ticket_id,))
    return _decorate_ticket(row)


def _resolve_metrics(conn, fill_id: int, as_shadow: bool) -> tuple[float, float]:
    """定级口径取值：优先实测采样；影子证允许折光仪空桩读数（显式影子通道）。"""
    samples = list_samples(conn, fill_id)
    if samples:
        latest = samples[-1]
        return float(latest["moisture_pct"]), float(latest["brix"])
    if as_shadow:
        # 直接读桩表，避免桩模块内部 commit 打断外层事务
        opt = store.fetchone(
            conn, "SELECT linked, last_brix FROM stub_refractometer WHERE id=1"
        ) or {}
        if not opt.get("linked"):
            raise PolicyError("折光仪空桩未接通，禁止开影子定级证")
        if opt.get("last_brix") is None:
            raise PolicyError("折光仪空桩无有效读数")
        brix = float(opt["last_brix"])
        moisture = max(16.0, 95.0 - brix)
        return moisture, brix
    raise PolicyError("无采样记录，禁止出正式定级证")


def issue_ticket(
    conn,
    *,
    ticket_code: str,
    fill_id: int,
    as_shadow: bool,
    actor: str,
) -> dict:
    fill = store.fetchone(conn, "SELECT * FROM drum_fills WHERE id=?", (fill_id,))
    if not fill:
        raise LookupError("桶批不存在")

    formal = not as_shadow
    lock_name = fill_seal_grade_lock(fill_id)
    tid: int | None = None
    deny_reason: str | None = None

    with guarded(conn, lock_name, actor):
        # 甲写法：封存复核与正式证落表同一 IMMEDIATE 事务，失败整体回滚
        with store.write_transaction(conn):
            live = store.fetchone(
                conn, "SELECT * FROM drum_fills WHERE id=?", (fill_id,)
            )
            if not live:
                raise LookupError("桶批不存在")

            if formal and not has_seal_stamp(live):
                # 缺封存令：不插任何定级行；事务内无写入，退出即提交空事务
                deny_reason = "桶批未封存或缺封存戳令牌，禁止出具正式定级证"
            else:
                moisture, brix = _resolve_metrics(conn, fill_id, as_shadow)
                grade = grade_from_metrics(moisture, brix)
                now = datetime.now(timezone.utc).isoformat()
                status = "影子" if as_shadow else "正式"
                cur = conn.execute(
                    """INSERT INTO grade_tickets(
                         ticket_code, fill_id, grade, moisture_pct, brix, is_shadow, status, operator, created_at
                       ) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        ticket_code,
                        fill_id,
                        grade,
                        moisture,
                        brix,
                        1 if as_shadow else 0,
                        status,
                        actor,
                        now,
                    ),
                )
                tid = int(cur.lastrowid)
                store.write_journal(
                    conn,
                    actor,
                    "grade.issue",
                    f"ticket:{tid}",
                    {
                        "grade": grade,
                        "shadow": as_shadow,
                        "seal_token": live.get("seal_token", ""),
                    },
                )

        if deny_reason is not None:
            # 正式区零新增行已由事务回滚/空提交保证；拒写独立落审计留痕
            store.write_journal(
                conn,
                actor,
                "grade.deny_seal",
                f"fill:{fill_id}",
                {
                    "reason": deny_reason,
                    "ticket_code": ticket_code,
                    "path": "formal",
                },
            )
            conn.commit()
            raise PolicyError(deny_reason)

    return get_ticket(conn, tid)  # type: ignore[arg-type]


def promote_shadow(conn, ticket_id: int, actor: str) -> dict:
    """影子定级证在桶批封存齐套后升正（正式化落表同样走事务封存闸）。"""
    ticket = get_ticket(conn, ticket_id)
    if not ticket:
        raise LookupError("定级证不存在")
    if not ticket["is_shadow"]:
        raise PolicyError("非影子证无需升正")

    lock_name = fill_seal_grade_lock(ticket["fill_id"])
    with guarded(conn, lock_name, actor):
        with store.write_transaction(conn):
            live = store.fetchone(
                conn, "SELECT * FROM drum_fills WHERE id=?", (ticket["fill_id"],)
            )
            if not live or not has_seal_stamp(live):
                raise PolicyError("桶批尚未封存或缺封存戳，影子证不得升正")
            cur = conn.execute(
                "UPDATE grade_tickets SET is_shadow=0, status='正式' WHERE id=? AND is_shadow=1",
                (ticket_id,),
            )
            if cur.rowcount != 1:
                raise PolicyError("影子证状态已变更，升正中止")
            store.write_journal(
                conn,
                actor,
                "grade.promote",
                f"ticket:{ticket_id}",
                {"seal_token": live["seal_token"]},
            )
    return get_ticket(conn, ticket_id)


def grade_board(conn) -> dict:
    rows = list_tickets(conn)
    formal_rows = [r for r in rows if not r["is_shadow"] and r["status"] == "正式"]
    return {
        "ticket_count": len(rows),
        # 正式计数只认账实对齐的正式证；错位证单列，绝不混入正式区
        "formal_count": sum(1 for r in formal_rows if r["seal_aligned"]),
        "misaligned_count": sum(1 for r in formal_rows if r["misaligned"]),
        "shadow_count": sum(1 for r in rows if r["is_shadow"]),
        "sample_count": len(list_samples(conn)),
    }
