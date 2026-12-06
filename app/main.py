"""FastAPI 路由与应用装配。"""
from __future__ import annotations

import sqlite3

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse

from . import config, service
from .db import get_conn, init_db
from .errors import APIError, register_handlers
from .schemas import (
    BatchBlockRequest,
    BatchBlockResult,
    BatchGuaranteeUpdate,
    BlockOut,
    GuaranteeUpdate,
    PoolStatus,
    VolumeCreate,
    VolumeOut,
)

app = FastAPI(
    title="本地备份块池 · 块卷 API",
    description=(
        "多虚拟机共用一个固定上限的备份块池。每卷支持读块、批量写/释放等长块；"
        "值班员可调整各卷保底块数。不变量：已占用块 + 各卷未使用保底 <= 池上限。"
        "所有批量写与保底调整均为事务：失败整批退回，成功整批可见。"
    ),
    version="1.0.0",
)
register_handlers(app)


@app.on_event("startup")
def _startup() -> None:
    init_db()


@app.exception_handler(sqlite3.OperationalError)
async def _handle_sqlite_busy(_, exc: sqlite3.OperationalError) -> JSONResponse:
    if "locked" in str(exc).lower() or "busy" in str(exc).lower():
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "code": "pool_busy",
                    "message": "块池写锁繁忙，请重试（你的请求未生效）",
                    "details": {"sqlite_error": str(exc)},
                }
            },
        )
    raise exc


@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": "block-pool-api",
        "docs": "/docs",
        "pool_capacity_blocks": config.POOL_CAPACITY_BLOCKS,
        "block_size_bytes": config.BLOCK_SIZE_BYTES,
    }


@app.get("/pool", response_model=PoolStatus, tags=["pool"])
def get_pool(conn: sqlite3.Connection = Depends(get_conn)) -> PoolStatus:
    return service.pool_status(conn)


@app.post("/volumes", response_model=VolumeOut, status_code=201, tags=["volumes"])
def create_volume(
    body: VolumeCreate, conn: sqlite3.Connection = Depends(get_conn)
) -> dict:
    return service.create_volume(conn, body.name, body.guarantee)


@app.get("/volumes", response_model=list[VolumeOut], tags=["volumes"])
def list_volumes(conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
    return service.list_volumes(conn)


@app.delete("/volumes/{name}", status_code=204, tags=["volumes"])
def delete_volume(name: str, conn: sqlite3.Connection = Depends(get_conn)) -> None:
    service.delete_volume(conn, name)


@app.put("/volumes/{name}/guarantee", response_model=VolumeOut, tags=["guarantee"])
def update_guarantee(
    name: str,
    body: GuaranteeUpdate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    result = service.update_guarantees(
        conn, BatchGuaranteeUpdate(items=[{"name": name, "guarantee": body.guarantee}])
    )
    return next(v for v in result if v["name"] == name)


@app.post(
    "/volumes/guarantees:batch",
    response_model=list[VolumeOut],
    tags=["guarantee"],
)
def batch_update_guarantees(
    body: BatchGuaranteeUpdate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[dict]:
    return service.update_guarantees(conn, body)


@app.get(
    "/volumes/{name}/blocks/{index}",
    response_model=BlockOut,
    tags=["blocks"],
)
def read_block(
    name: str, index: int, conn: sqlite3.Connection = Depends(get_conn)
) -> dict:
    return service.read_block(conn, name, index)


@app.post(
    "/volumes/{name}/blocks:batch",
    response_model=BatchBlockResult,
    tags=["blocks"],
)
def batch_modify_blocks(
    name: str,
    body: BatchBlockRequest,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    return service.batch_modify_blocks(conn, name, body)
