"""写口互斥。

hivepress-03：封存写口与定级出证写口共用同一枚
``seal:grade:fill:{fill_id}`` 令牌，保证「封存戳复核」与「正式定级证落表」
在令牌临界区内串行；同名活令牌对任何演员（含同一登录人）都不得重入覆盖。

跨进程/跨连接的互斥以 ``mutex_holders`` 表为准；单进程内再用
``threading.Lock`` 按令牌名串行化临界区，避免共享 SQLite 连接上的
检查-抢锁交错。落败会话只记 ``lost`` 痕迹，禁止继续写正式行。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from backend import store

# 进程内按锁名串行化（单服务单 worker 部署；DB 行锁仍为跨进程兜底）
_KEY_LOCKS: dict[str, threading.Lock] = {}
_KEY_LOCKS_GUARD = threading.Lock()


def fill_seal_grade_lock(fill_id: int) -> str:
    """封存 ↔ 定级共用令牌：封存戳与定级证号错位核验的互斥锚点。"""
    return f"seal:grade:fill:{int(fill_id)}"


def _thread_lock(lock_name: str) -> threading.Lock:
    with _KEY_LOCKS_GUARD:
        lock = _KEY_LOCKS.get(lock_name)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[lock_name] = lock
        return lock


def acquire(conn, lock_name: str, actor: str, ttl_seconds: int = 120) -> dict:
    now = datetime.now(timezone.utc)
    held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
    if held is not None:
        exp = held.get("expires_at")
        live = bool(exp) and datetime.fromisoformat(exp) > now
        if live:
            # 同名活令牌：无论持有人是否同一演员，一律判负并留痕
            conn.execute(
                "INSERT INTO mutex_traces(lock_name, actor, outcome, created_at) VALUES (?,?,?,?)",
                (lock_name, actor, "lost", now.isoformat()),
            )
            conn.commit()
            raise HTTPException(status_code=409, detail="互斥锁被占用")
    gen = (int(held["generation"]) + 1) if held else 1
    expires = (now + timedelta(seconds=ttl_seconds)).isoformat()
    conn.execute(
        """
        INSERT INTO mutex_holders(lock_name, holder, generation, expires_at)
        VALUES (?,?,?,?)
        ON CONFLICT(lock_name) DO UPDATE SET
          holder=excluded.holder,
          generation=excluded.generation,
          expires_at=excluded.expires_at
        """,
        (lock_name, actor, gen, expires),
    )
    conn.execute(
        "INSERT INTO mutex_traces(lock_name, actor, outcome, created_at) VALUES (?,?,?,?)",
        (lock_name, actor, "won", now.isoformat()),
    )
    conn.commit()
    return {"lock_name": lock_name, "holder": actor, "generation": gen, "expires_at": expires}


def release(conn, lock_name: str, actor: str) -> dict:
    held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
    if not held:
        return {"ok": True}
    if held["holder"] != actor:
        raise HTTPException(status_code=403, detail="非持锁人")
    conn.execute("DELETE FROM mutex_holders WHERE lock_name=?", (lock_name,))
    conn.commit()
    return {"ok": True}


def require_holder(conn, lock_name: str, actor: str) -> dict:
    held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
    if not held or held["holder"] != actor:
        raise HTTPException(status_code=409, detail="未持锁不得写正式行")
    return held


@contextmanager
def guarded(conn, lock_name: str, actor: str):
    """令牌临界区：进程锁 → DB 抢令 → 持令校验 → 业务 → 释放。

    ``acquire`` 判负抛 409 时不进入业务、不误释放他人令牌（内层 release
    尚未注册）；进程锁始终在最外层 finally 释放。
    """
    thread_lock = _thread_lock(lock_name)
    thread_lock.acquire()
    try:
        acquire(conn, lock_name, actor)
        try:
            require_holder(conn, lock_name, actor)
            yield
        finally:
            release(conn, lock_name, actor)
    finally:
        thread_lock.release()


def list_state(conn) -> dict:
    return {
        "holders": store.fetchall(conn, "SELECT * FROM mutex_holders"),
        "traces": store.fetchall(
            conn, "SELECT * FROM mutex_traces ORDER BY id DESC LIMIT 80"
        ),
    }
