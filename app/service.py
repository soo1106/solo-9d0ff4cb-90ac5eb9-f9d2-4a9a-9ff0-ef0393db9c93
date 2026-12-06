"""领域服务：所有写操作都在一个 ``BEGIN IMMEDIATE`` 事务里完成核对与生效。

核心不变量（任何时刻、事务提交前后均成立）::

    全部卷 max(已占用块数, 保底块数) 之和 <= 块池上限

等价于：已占用块总数 + 各卷尚未使用的保底块合计 <= 上限。
事务失败一律 ROLLBACK，原块数据与原保底保持不变。
"""
from __future__ import annotations

import base64
import binascii
import sqlite3

from . import config
from .errors import BadRequest, Conflict, NotFound
from .schemas import BatchBlockRequest, BatchGuaranteeUpdate


# ---------- 基础工具 ----------

def decode_block_data(raw: str) -> bytes:
    """解码并校验单块载荷，长度必须正好等于固定块大小。"""
    try:
        payload = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BadRequest(f"块数据不是合法 Base64: {exc}") from exc
    if len(payload) != config.BLOCK_SIZE_BYTES:
        raise BadRequest(
            "块大小不符：每块必须恰好为固定字节数",
            details={
                "expected_bytes": config.BLOCK_SIZE_BYTES,
                "actual_bytes": len(payload),
            },
        )
    return payload


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError:
        pass  # 事务已结束（如锁错误导致的隐式回滚），无需再滚


def _load_volumes(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT v.id, v.name, v.guarantee, v.created_at,
               COUNT(b.block_index) AS used
        FROM volume v
        LEFT JOIN block b ON b.volume_id = v.id
        GROUP BY v.id
        """
    ).fetchall()
    return {row["name"]: row for row in rows}


def _volume_out(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "guarantee": row["guarantee"],
        "used_blocks": row["used"],
        "created_at": row["created_at"],
    }


def _conflict_details(volumes: dict[str, sqlite3.Row], cap: int) -> dict:
    used_total = sum(r["used"] for r in volumes.values())
    reserved_unused = sum(
        max(0, r["guarantee"] - r["used"]) for r in volumes.values()
    )
    return {
        "capacity_blocks": cap,
        "used_blocks": used_total,
        "reserved_unused_blocks": reserved_unused,
        "committed_blocks": used_total + reserved_unused,
    }


# ---------- 卷与保底 ----------

def create_volume(conn: sqlite3.Connection, name: str, guarantee: int) -> dict:
    _begin(conn)
    try:
        volumes = _load_volumes(conn)
        if name in volumes:
            raise BadRequest("卷名已存在", details={"name": name})

        # 新卷已占用为 0，高水位即保底值
        projected = sum(
            max(r["used"], r["guarantee"]) for r in volumes.values()
        ) + guarantee
        if projected > config.POOL_CAPACITY_BLOCKS:
            raise Conflict(
                "创建卷后承诺用量将超过块池上限，已拒绝（无任何改动）",
                details={
                    **_conflict_details(volumes, config.POOL_CAPACITY_BLOCKS),
                    "projected_committed_blocks": projected,
                },
            )

        cur = conn.execute(
            "INSERT INTO volume (name, guarantee) VALUES (?, ?)",
            (name, guarantee),
        )
        conn.execute("COMMIT")
        return {
            "id": cur.lastrowid,
            "name": name,
            "guarantee": guarantee,
            "used_blocks": 0,
            "created_at": None,
        }
    except Exception:
        _rollback(conn)
        raise


def list_volumes(conn: sqlite3.Connection) -> list[dict]:
    return [_volume_out(r) for r in _load_volumes(conn).values()]


def pool_status(conn: sqlite3.Connection) -> dict:
    volumes = _load_volumes(conn)
    used_total = sum(r["used"] for r in volumes.values())
    reserved_unused = sum(
        max(0, r["guarantee"] - r["used"]) for r in volumes.values()
    )
    committed = used_total + reserved_unused
    return {
        "capacity_blocks": config.POOL_CAPACITY_BLOCKS,
        "block_size_bytes": config.BLOCK_SIZE_BYTES,
        "used_blocks": used_total,
        "reserved_unused_blocks": reserved_unused,
        "committed_blocks": committed,
        "free_blocks": config.POOL_CAPACITY_BLOCKS - committed,
        "volumes": [_volume_out(r) for r in volumes.values()],
    }


def update_guarantees(
    conn: sqlite3.Connection, body: BatchGuaranteeUpdate
) -> list[dict]:
    """整批调整保底：任一卷不存在或调整后违反不变量，则全部不生效。"""
    _begin(conn)
    try:
        volumes = _load_volumes(conn)
        new_guarantee: dict[str, int] = {}
        for item in body.items:
            if item.name not in volumes:
                raise NotFound(
                    "卷不存在，整批保底调整已拒绝（无任何改动）",
                    details={"name": item.name},
                )
            new_guarantee[item.name] = item.guarantee

        def g(name: str) -> int:
            return new_guarantee.get(name, volumes[name]["guarantee"])

        projected = sum(
            max(r["used"], g(name)) for name, r in volumes.items()
        )
        if projected > config.POOL_CAPACITY_BLOCKS:
            raise Conflict(
                "调整保底后承诺用量将超过块池上限，整批已退回，保底保持原值",
                details={
                    **_conflict_details(volumes, config.POOL_CAPACITY_BLOCKS),
                    "projected_committed_blocks": projected,
                    "requested": {k: v for k, v in new_guarantee.items()},
                },
            )

        for name, value in new_guarantee.items():
            conn.execute(
                "UPDATE volume SET guarantee = ? WHERE name = ?",
                (value, name),
            )
        conn.execute("COMMIT")
        return [_volume_out(r) for r in _load_volumes(conn).values()]
    except Exception:
        _rollback(conn)
        raise


def delete_volume(conn: sqlite3.Connection, name: str) -> None:
    _begin(conn)
    try:
        cur = conn.execute("DELETE FROM volume WHERE name = ?", (name,))
        if cur.rowcount == 0:
            raise NotFound("卷不存在", details={"name": name})
        conn.execute("COMMIT")  # 块随外键 CASCADE 一并释放
    except Exception:
        _rollback(conn)
        raise


# ---------- 块读写 ----------

def read_block(conn: sqlite3.Connection, name: str, index: int) -> dict:
    row = conn.execute(
        """
        SELECT b.block_index, b.data
        FROM block b JOIN volume v ON v.id = b.volume_id
        WHERE v.name = ? AND b.block_index = ?
        """,
        (name, index),
    ).fetchone()
    if row is None:
        # 区分卷不存在与块不存在，便于值班员定位
        vol = conn.execute(
            "SELECT 1 FROM volume WHERE name = ?", (name,)
        ).fetchone()
        if vol is None:
            raise NotFound("卷不存在", details={"name": name})
        raise NotFound(
            "该卷下此块下标不存在（未占用）",
            details={"name": name, "index": index},
        )
    return {"index": row["block_index"], "data": base64.b64encode(row["data"]).decode()}


def batch_modify_blocks(
    conn: sqlite3.Connection, name: str, body: BatchBlockRequest
) -> dict:
    """批量写/释放等长块，整批原子提交。

    - 覆盖已有块不新增占用；
    - 同批释放的块可抵扣同批新增，按净值核对容量；
    - 核对基于拿到写锁时的实际用量；失败 ROLLBACK，整批不可见。
    """
    # 载荷在开事务前先解码，非法请求不拿写锁
    decoded_writes = [(op.index, decode_block_data(op.data)) for op in body.writes]

    _begin(conn)
    try:
        volumes = _load_volumes(conn)
        if name not in volumes:
            raise NotFound("卷不存在", details={"name": name})
        vol = volumes[name]

        existing = {
            r["block_index"]
            for r in conn.execute(
                "SELECT block_index FROM block WHERE volume_id = ?",
                (vol["id"],),
            ).fetchall()
        }

        write_indexes = [idx for idx, _ in decoded_writes]
        release_indexes = [op.index for op in body.releases]
        overlap = set(write_indexes) & set(release_indexes)
        if overlap:
            raise BadRequest(
                "同一下标不能在同一批里既写入又释放",
                details={"indexes": sorted(overlap)},
            )

        missing_release = [i for i in release_indexes if i not in existing]
        if missing_release:
            raise BadRequest(
                "释放目标包含未占用的块，整批已拒绝",
                details={"missing_indexes": sorted(missing_release)},
            )

        new_blocks = sum(1 for idx in write_indexes if idx not in existing)
        overwrites = len(write_indexes) - new_blocks
        releases_applied = len(release_indexes)
        used_before = vol["used"]
        used_after = used_before + new_blocks - releases_applied

        # 用提交后的全池高水位核对不变量
        current_highwater = sum(
            max(r["used"], r["guarantee"]) for r in volumes.values()
        )
        projected_highwater = (
            current_highwater
            - max(used_before, vol["guarantee"])
            + max(used_after, vol["guarantee"])
        )
        if projected_highwater > config.POOL_CAPACITY_BLOCKS:
            raise Conflict(
                "本批写入净值将使承诺用量超过块池上限，整批已退回，原块数据不变",
                details={
                    **_conflict_details(volumes, config.POOL_CAPACITY_BLOCKS),
                    "volume": name,
                    "used_before": used_before,
                    "new_blocks_in_batch": new_blocks,
                    "releases_in_batch": releases_applied,
                    "used_after_projected": used_after,
                    "projected_committed_blocks": projected_highwater,
                },
            )

        if release_indexes:
            conn.executemany(
                "DELETE FROM block WHERE volume_id = ? AND block_index = ?",
                [(vol["id"], idx) for idx in release_indexes],
            )
        conn.executemany(
            """
            INSERT INTO block (volume_id, block_index, data)
            VALUES (?, ?, ?)
            ON CONFLICT(volume_id, block_index) DO UPDATE SET data = excluded.data
            """,
            [(vol["id"], idx, payload) for idx, payload in decoded_writes],
        )
        conn.execute("COMMIT")

        return {
            "volume": name,
            "writes_applied": len(write_indexes),
            "new_blocks": new_blocks,
            "overwrites": overwrites,
            "releases_applied": releases_applied,
            "used_blocks_after": used_after,
        }
    except Exception:
        _rollback(conn)
        raise
