"""领域异常与 FastAPI 异常处理。"""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse


class APIError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


class NotFound(APIError):
    def __init__(self, message: str, details: dict | None = None):
        super().__init__(404, "not_found", message, details)


class Conflict(APIError):
    """容量/保底不变量被违反，事务已回滚，原数据与保底保持不变。"""

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(409, "pool_invariant_violated", message, details)


class BadRequest(APIError):
    def __init__(self, message: str, details: dict | None = None):
        super().__init__(400, "bad_request", message, details)


def register_handlers(app) -> None:
    @app.exception_handler(APIError)
    async def _handle_api_error(_: Request, exc: APIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )
