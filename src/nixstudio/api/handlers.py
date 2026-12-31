"""One exception handler for every domain error, so routes need no try/except."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from arche.logging.protocols import LoggerProtocol
from nixstudio.api.errors import HANDLED, http_error_for


def _log_error(request: Request, status: int, error: Exception) -> None:
    arche = getattr(getattr(request, "app", None), "state", None)
    engine = getattr(arche, "arche", None) if arche is not None else None
    if engine is None:
        return
    logger = engine.get_optional(LoggerProtocol)
    if logger is None:
        return
    log = logger.child("api")
    if status >= 500:
        log.error(
            "api.error",
            method=request.method,
            path=request.url.path,
            status=status,
            error=type(error).__name__,
            detail=str(error),
        )
    else:
        log.debug(
            "api.refused",
            method=request.method,
            path=request.url.path,
            status=status,
            error=type(error).__name__,
        )


async def domain_error_handler(request: Request, error: Exception) -> JSONResponse:
    status, detail, headers = http_error_for(error)
    _log_error(request, status, error)
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


def install_error_handlers(app: FastAPI) -> None:
    for kind in HANDLED:
        app.add_exception_handler(kind, domain_error_handler)
