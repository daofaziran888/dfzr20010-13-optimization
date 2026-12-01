"""转播改期通知投递：按场次批量发放、整批续办、分台送达清单与实际布线登记。

一条投递只覆盖「当时的比赛、改期轮次和平台」：
- 一次提交多个平台按同一场次组成投递批次，分台送达清单逐平台展示送达状态；
- 整批续办开出新轮次，旧轮通知与回执原样保留，晚到的旧回执仍归回其轮次；
- 同一通知的回执幂等，已确认平台不会为同份通知再次记账；
- 实际布线时间必须凭当前有效轮次且已送达的通知登记，旧轮通知不能代平台确认从未收到的布线时间；
- 旧的单条 /jobs、/claim、/jobs/{id}/ack 契约保留，并自动迁移旧表数据。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

router = APIRouter(prefix="/api/dispatch", tags=["投递"])

LEASE_SECONDS = 60


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# 请求契约
# ---------------------------------------------------------------------------
class Delivery(StrictModel):
    """旧接口的单条投递。"""

    reference: str = Field(min_length=1, max_length=100, pattern=r"\S")
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")


class Lease(StrictModel):
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")


class Receipt(StrictModel):
    token: str = Field(min_length=1, max_length=100)


class PlatformTarget(StrictModel):
    """分台投递目标：一个平台（及收件人）一条通知。"""

    platform: str = Field(min_length=1, max_length=100)
    recipient: str | None = Field(default=None, max_length=100)

    @field_validator("platform")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("平台名称不能为空")
        return value


class BatchDelivery(StrictModel):
    """按场次批量发放：一场转播一次提交多个平台。"""

    reference: str = Field(min_length=1, max_length=100, pattern=r"\S")
    match_name: str = Field(min_length=1, max_length=200)
    match_time: str = Field(min_length=1, max_length=100)
    targets: list[PlatformTarget] = Field(min_length=1, max_length=200)

    @field_validator("targets")
    @classmethod
    def _unique_platforms(cls, targets: list[PlatformTarget]) -> list[PlatformTarget]:
        names = [t.platform.strip() for t in targets]
        if len(names) != len(set(names)):
            raise ValueError("同一批次内平台不能重复")
        return targets


class BatchRenewal(StrictModel):
    """整批续办：比赛时间更正后为整组平台开出新轮次。"""

    new_match_time: str = Field(min_length=1, max_length=100)


class BatchClaim(StrictModel):
    """按批次/平台领取通知；缺省时从整支队列中领取最早可领取的一条。"""

    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")
    batch_id: int | None = None
    platform: str | None = Field(default=None, max_length=100)


class WiringEntry(StrictModel):
    """转播协调登记实际布线时间，须凭分台送达清单中的有效轮次通知。"""

    wired_at: str = Field(min_length=1, max_length=100)


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------
@contextmanager
def database():
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        with conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS dispatch_batches (
                    id INTEGER PRIMARY KEY,
                    reference TEXT UNIQUE NOT NULL,
                    match_name TEXT NOT NULL,
                    initial_match_time TEXT NOT NULL,
                    current_match_time TEXT NOT NULL,
                    current_round INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS dispatch_notices (
                    id INTEGER PRIMARY KEY,
                    batch_id INTEGER NOT NULL REFERENCES dispatch_batches(id),
                    round INTEGER NOT NULL,
                    platform TEXT NOT NULL,
                    recipient TEXT,
                    match_time TEXT NOT NULL,
                    worker TEXT,
                    token TEXT,
                    expires REAL,
                    claimed_at REAL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(batch_id, round, platform)
                );
                CREATE TABLE IF NOT EXISTS delivery_receipts (
                    id INTEGER PRIMARY KEY,
                    notice_id INTEGER UNIQUE NOT NULL REFERENCES dispatch_notices(id),
                    worker TEXT,
                    recipient TEXT,
                    match_name TEXT NOT NULL,
                    match_time TEXT NOT NULL,
                    round INTEGER NOT NULL,
                    platform TEXT NOT NULL,
                    delivered_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wiring_logs (
                    id INTEGER PRIMARY KEY,
                    notice_id INTEGER UNIQUE NOT NULL REFERENCES dispatch_notices(id),
                    batch_id INTEGER NOT NULL,
                    round INTEGER NOT NULL,
                    platform TEXT NOT NULL,
                    match_time TEXT NOT NULL,
                    wired_at TEXT NOT NULL,
                    registered_at REAL NOT NULL
                );
                """
            )
            _migrate_legacy(conn)
            # executescript 与迁移 DML 会改变连接的事务状态，显式收尾后再开启本事务。
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def _migrate_legacy(conn: sqlite3.Connection) -> None:
    """把旧 deliveries 表按原编号迁移成批次+通知，已确认的补登回执。"""
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "deliveries" not in tables:
        return
    migrated = conn.execute(
        "SELECT 1 FROM dispatch_batches LIMIT 1"
    ).fetchone()
    if migrated is not None:
        return
    now = time.time()
    for old in conn.execute("SELECT * FROM deliveries").fetchall():
        cur = conn.execute(
            "INSERT INTO dispatch_batches(id,reference,match_name,initial_match_time,"
            "current_match_time,current_round) VALUES (?,?,?,?,?,1)",
            (old["id"], old["reference"], old["reference"], old["message"], old["message"]),
        )
        batch_id = cur.lastrowid
        conn.execute(
            "INSERT INTO dispatch_notices(id,batch_id,round,platform,recipient,match_time,"
            "worker,token,expires,claimed_at,delivered) VALUES (?,?,1,?,?,?,?,?,?,?,?)",
            (
                old["id"],
                batch_id,
                old["reference"],
                None,
                old["message"],
                old["worker"],
                old["token"],
                old["expires"],
                old["expires"],
                old["done"],
            ),
        )
        if old["done"]:
            conn.execute(
                "INSERT INTO delivery_receipts(notice_id,worker,recipient,match_name,"
                "match_time,round,platform,delivered_at) VALUES (?,?,?,?,?,1,?,?)",
                (
                    old["id"],
                    old["worker"],
                    None,
                    old["reference"],
                    old["message"],
                    old["reference"],
                    now,
                ),
            )


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------
def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def notice_state(row: sqlite3.Row, now: float | None = None) -> str:
    now = time.time() if now is None else now
    if row["delivered"]:
        return "已完成"
    if (row["expires"] or 0) > now:
        return "执行中"
    return "待领取"


def notice_public(row: sqlite3.Row, batch: sqlite3.Row | None = None) -> dict:
    return {
        "id": row["id"],
        "batch_id": row["batch_id"],
        "reference": batch["reference"] if batch is not None else None,
        "round": row["round"],
        "platform": row["platform"],
        "recipient": row["recipient"],
        "match_name": batch["match_name"] if batch is not None else None,
        "match_time": row["match_time"],
        "state": notice_state(row),
        "worker": row["worker"],
        "expires_at": _iso(row["expires"]),
        "delivered": bool(row["delivered"]),
    }


def receipt_public(row: sqlite3.Row) -> dict:
    """一份送达回执只覆盖当时的比赛、改期轮次和平台。"""
    return {
        "id": row["id"],
        "notice_id": row["notice_id"],
        "match_name": row["match_name"],
        "match_time": row["match_time"],
        "round": row["round"],
        "platform": row["platform"],
        "recipient": row["recipient"],
        "worker": row["worker"],
        "delivered_at": _iso(row["delivered_at"]),
    }


def wiring_public(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "notice_id": row["notice_id"],
        "batch_id": row["batch_id"],
        "round": row["round"],
        "platform": row["platform"],
        "match_time": row["match_time"],
        "wired_at": row["wired_at"],
        "registered_at": _iso(row["registered_at"]),
    }


def legacy_public(row: sqlite3.Row) -> dict:
    """旧 /jobs 视图：编号、消息与状态保持原契约。"""
    return {
        "id": row["id"],
        "reference": row["reference"],
        "message": row["match_time"],
        "state": notice_state(row),
        "worker": row["worker"],
    }


def _batch_detail(conn: sqlite3.Connection, batch_id: int, round_filter: int | None) -> dict:
    batch = conn.execute(
        "SELECT * FROM dispatch_batches WHERE id=?", (batch_id,)
    ).fetchone()
    if batch is None:
        raise HTTPException(404, "投递批次不存在")
    notices = conn.execute(
        "SELECT * FROM dispatch_notices WHERE batch_id=? ORDER BY round, id",
        (batch_id,),
    ).fetchall()
    if round_filter is not None:
        notices = [n for n in notices if n["round"] == round_filter]

    receipts = {
        r["notice_id"]: r
        for r in conn.execute(
            "SELECT * FROM delivery_receipts WHERE notice_id IN "
            "(SELECT id FROM dispatch_notices WHERE batch_id=?)",
            (batch_id,),
        ).fetchall()
    }
    wirings = {
        w["notice_id"]: w
        for w in conn.execute(
            "SELECT * FROM wiring_logs WHERE batch_id=? ORDER BY id", (batch_id,)
        ).fetchall()
    }

    # 分台送达清单：逐平台列出各轮次的领取/送达/布线情况。
    per_platform: dict[str, dict] = {}
    for n in notices:
        item = per_platform.setdefault(
            n["platform"],
            {"platform": n["platform"], "recipient": n["recipient"], "rounds": []},
        )
        item["rounds"].append(
            {
                **notice_public(n, batch),
                "receipt": receipt_public(receipts[n["id"]])
                if n["id"] in receipts
                else None,
                "wiring": wiring_public(wirings[n["id"]])
                if n["id"] in wirings
                else None,
            }
        )

    rounds: dict[int, dict] = {}
    for n in notices:
        stat = rounds.setdefault(
            n["round"],
            {"round": n["round"], "match_time": n["match_time"], "total": 0,
             "claimed": 0, "delivered": 0, "wired": 0},
        )
        stat["total"] += 1
        if n["claimed_at"] is not None:
            stat["claimed"] += 1
        if n["delivered"]:
            stat["delivered"] += 1
        if n["id"] in wirings:
            stat["wired"] += 1

    return {
        "id": batch["id"],
        "reference": batch["reference"],
        "match_name": batch["match_name"],
        "initial_match_time": batch["initial_match_time"],
        "current_match_time": batch["current_match_time"],
        "current_round": batch["current_round"],
        "round_filter": round_filter,
        "rounds": list(rounds.values()),
        "platforms": list(per_platform.values()),
    }


# ---------------------------------------------------------------------------
# 旧接口（单条投递，契约不变）
# ---------------------------------------------------------------------------
@router.post("/jobs")
def enqueue(item: Delivery):
    with database() as conn:
        existing = conn.execute(
            "SELECT n.id AS id, n.batch_id AS batch_id, n.round AS round, "
            "n.platform AS platform, n.recipient AS recipient, n.match_time AS match_time, "
            "n.worker AS worker, n.token AS token, n.expires AS expires, "
            "n.claimed_at AS claimed_at, n.delivered AS delivered, b.reference AS reference "
            "FROM dispatch_batches b JOIN dispatch_notices n ON n.batch_id=b.id "
            "WHERE b.reference=? ORDER BY n.round LIMIT 1",
            (item.reference,),
        ).fetchone()
        if existing is not None:
            if existing["match_time"] != item.message:
                raise HTTPException(409, "该业务编号已用于另一条消息")
            return legacy_public(existing)
        cur = conn.execute(
            "INSERT INTO dispatch_batches(reference,match_name,initial_match_time,"
            "current_match_time,current_round) VALUES (?,?,?,?,1)",
            (item.reference, item.reference, item.message, item.message),
        )
        batch_id = cur.lastrowid
        conn.execute(
            "INSERT INTO dispatch_notices(batch_id,round,platform,match_time) "
            "VALUES (?,1,?,?)",
            (batch_id, item.reference, item.message),
        )
        row = conn.execute(
            "SELECT n.id AS id, n.batch_id AS batch_id, n.round AS round, "
            "n.platform AS platform, n.recipient AS recipient, n.match_time AS match_time, "
            "n.worker AS worker, n.token AS token, n.expires AS expires, "
            "n.claimed_at AS claimed_at, n.delivered AS delivered, b.reference AS reference "
            "FROM dispatch_batches b JOIN dispatch_notices n ON n.batch_id=b.id WHERE b.id=?",
            (batch_id,),
        ).fetchone()
        return legacy_public(row)


@router.get("/jobs")
def jobs():
    with database() as conn:
        rows = conn.execute(
            "SELECT n.id AS id, n.batch_id AS batch_id, n.round AS round, "
            "n.platform AS platform, n.recipient AS recipient, n.match_time AS match_time, "
            "n.worker AS worker, n.token AS token, n.expires AS expires, "
            "n.claimed_at AS claimed_at, n.delivered AS delivered, b.reference AS reference "
            "FROM dispatch_notices n JOIN dispatch_batches b ON b.id=n.batch_id "
            "WHERE n.round=b.current_round ORDER BY n.id DESC LIMIT 100"
        ).fetchall()
        return [legacy_public(r) for r in rows]


@router.post("/jobs/{job_id}/ack")
def acknowledge(job_id: int, receipt: Receipt):
    with database() as conn:
        return _acknowledge(conn, job_id, receipt.token, legacy=True)


# ---------------------------------------------------------------------------
# 批量投递与整批续办
# ---------------------------------------------------------------------------
@router.post("/batches", status_code=201)
def create_batch(item: BatchDelivery):
    with database() as conn:
        existing = conn.execute(
            "SELECT id FROM dispatch_batches WHERE reference=?", (item.reference,)
        ).fetchone()
        if existing is not None:
            raise HTTPException(409, "该业务编号已存在投递批次")
        cur = conn.execute(
            "INSERT INTO dispatch_batches(reference,match_name,initial_match_time,"
            "current_match_time,current_round) VALUES (?,?,?,?,1)",
            (item.reference, item.match_name, item.match_time, item.match_time),
        )
        batch_id = cur.lastrowid
        for target in item.targets:
            conn.execute(
                "INSERT INTO dispatch_notices(batch_id,round,platform,recipient,match_time) "
                "VALUES (?,1,?,?,?)",
                (batch_id, target.platform.strip(), target.recipient, item.match_time),
            )
        return _batch_detail(conn, batch_id, None)


@router.post("/batches/{batch_id}/renew")
def renew_batch(batch_id: int, item: BatchRenewal):
    with database() as conn:
        batch = conn.execute(
            "SELECT * FROM dispatch_batches WHERE id=?", (batch_id,)
        ).fetchone()
        if batch is None:
            raise HTTPException(404, "投递批次不存在")
        new_round = batch["current_round"] + 1
        platforms = conn.execute(
            "SELECT platform, recipient FROM dispatch_notices WHERE batch_id=? AND round=?",
            (batch_id, batch["current_round"]),
        ).fetchall()
        conn.execute(
            "UPDATE dispatch_batches SET current_match_time=?, current_round=? WHERE id=?",
            (item.new_match_time, new_round, batch_id),
        )
        for p in platforms:
            conn.execute(
                "INSERT INTO dispatch_notices(batch_id,round,platform,recipient,match_time) "
                "VALUES (?,?,?,?,?)",
                (batch_id, new_round, p["platform"], p["recipient"], item.new_match_time),
            )
        return _batch_detail(conn, batch_id, None)


@router.get("/batches")
def list_batches():
    with database() as conn:
        rows = conn.execute(
            "SELECT * FROM dispatch_batches ORDER BY id DESC LIMIT 100"
        ).fetchall()
        return [
            {
                "id": r["id"],
                "reference": r["reference"],
                "match_name": r["match_name"],
                "initial_match_time": r["initial_match_time"],
                "current_match_time": r["current_match_time"],
                "current_round": r["current_round"],
            }
            for r in rows
        ]


@router.get("/batches/{batch_id}")
def get_batch(batch_id: int, round: int | None = None):
    with database() as conn:
        return _batch_detail(conn, batch_id, round)


# ---------------------------------------------------------------------------
# 领取与回执
# ---------------------------------------------------------------------------
@router.post("/claim")
def claim(item: Lease | BatchClaim):
    with database() as conn:
        now = time.time()
        query = (
            "SELECT n.* FROM dispatch_notices n "
            "JOIN dispatch_batches b ON b.id=n.batch_id "
            "WHERE n.delivered=0 AND COALESCE(n.expires,0)<=? "
            "AND n.round=b.current_round"
        )
        params: list[object] = [now]
        batch_id = getattr(item, "batch_id", None)
        platform = getattr(item, "platform", None)
        if batch_id is not None:
            batch = conn.execute(
                "SELECT id FROM dispatch_batches WHERE id=?", (item.batch_id,)
            ).fetchone()
            if batch is None:
                raise HTTPException(404, "投递批次不存在")
            query += " AND n.batch_id=?"
            params.append(item.batch_id)
        if platform is not None:
            query += " AND n.platform=?"
            params.append(platform)
        query += " ORDER BY n.id LIMIT 1"
        row = conn.execute(query, params).fetchone()
        if row is None:
            raise HTTPException(409, "暂时没有可领取的投递")
        token = uuid4().hex
        expires = now + LEASE_SECONDS
        conn.execute(
            "UPDATE dispatch_notices SET worker=?,token=?,expires=?,claimed_at=? WHERE id=?",
            (item.worker, token, expires, now, row["id"]),
        )
        return {"id": row["id"], "token": token, "expires_at": _iso(expires),
                "expires": expires}


def _acknowledge(conn: sqlite3.Connection, notice_id: int, token: str, *, legacy: bool):
    row = conn.execute(
        "SELECT * FROM dispatch_notices WHERE id=?", (notice_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(404, "投递不存在")
    if row["token"] != token:
        raise HTTPException(409, "租约已失效，重新领取后确认")

    existing = conn.execute(
        "SELECT * FROM delivery_receipts WHERE notice_id=?", (notice_id,)
    ).fetchone()
    if existing is not None:
        # 已确认的平台不会为同份通知再次记账：重复回执幂等返回原记录。
        if legacy:
            return {"id": notice_id, "state": "已完成"}
        return receipt_public(existing)

    if row["expires"] is None or row["expires"] <= time.time():
        raise HTTPException(409, "租约已失效，重新领取后确认")

    batch = conn.execute(
        "SELECT * FROM dispatch_batches WHERE id=?", (row["batch_id"],)
    ).fetchone()
    now = time.time()
    conn.execute(
        "UPDATE dispatch_notices SET delivered=1 WHERE id=?", (notice_id,)
    )
    cur = conn.execute(
        "INSERT INTO delivery_receipts(notice_id,worker,recipient,match_name,match_time,"
        "round,platform,delivered_at) VALUES (?,?,?,?,?,?,?,?)",
        (
            notice_id,
            row["worker"],
            row["recipient"],
            batch["match_name"],
            row["match_time"],
            row["round"],
            row["platform"],
            now,
        ),
    )
    receipt = conn.execute(
        "SELECT * FROM delivery_receipts WHERE id=?", (cur.lastrowid,)
    ).fetchone()
    if legacy:
        return {"id": notice_id, "state": "已完成"}
    return receipt_public(receipt)


@router.post("/notices/{notice_id}/ack")
def acknowledge_notice(notice_id: int, receipt: Receipt):
    with database() as conn:
        return _acknowledge(conn, notice_id, receipt.token, legacy=False)


# ---------------------------------------------------------------------------
# 实际布线时间登记（转播协调操作，核对分台送达清单）
# ---------------------------------------------------------------------------
@router.post("/notices/{notice_id}/wiring", status_code=201)
def register_wiring(notice_id: int, item: WiringEntry):
    with database() as conn:
        notice = conn.execute(
            "SELECT * FROM dispatch_notices WHERE id=?", (notice_id,)
        ).fetchone()
        if notice is None:
            raise HTTPException(404, "通知不存在")
        batch = conn.execute(
            "SELECT * FROM dispatch_batches WHERE id=?", (notice["batch_id"],)
        ).fetchone()
        # 旧轮通知不能代该平台确认从未收到的布线时间。
        if notice["round"] != batch["current_round"]:
            raise HTTPException(
                409,
                f"第 {notice['round']} 轮通知已不是有效轮次（当前为第 "
                f"{batch['current_round']} 轮），不能据此登记布线时间",
            )
        if not notice["delivered"]:
            raise HTTPException(409, "该平台尚未回执送达，不能登记布线时间")
        existing = conn.execute(
            "SELECT * FROM wiring_logs WHERE notice_id=?", (notice_id,)
        ).fetchone()
        if existing is not None:
            if existing["wired_at"] == item.wired_at:
                return wiring_public(existing)
            raise HTTPException(409, "该通知已登记其他实际布线时间")
        cur = conn.execute(
            "INSERT INTO wiring_logs(notice_id,batch_id,round,platform,match_time,"
            "wired_at,registered_at) VALUES (?,?,?,?,?,?,?)",
            (
                notice_id,
                batch["id"],
                notice["round"],
                notice["platform"],
                notice["match_time"],
                item.wired_at,
                time.time(),
            ),
        )
        return wiring_public(
            conn.execute("SELECT * FROM wiring_logs WHERE id=?", (cur.lastrowid,)).fetchone()
        )
