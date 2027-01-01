"""The FastAPI application."""

from __future__ import annotations

import hmac

from fastapi import FastAPI, Request
from fastapi.responses import Response
from starlette.middleware.base import BaseHTTPMiddleware

from . import __version__, auth
from .api import buckets_router, gcs_router, objects_router
from .config import Config
from .errors import (
    GCSError,
    MethodNotAllowed,
    S3Error,
    drain,
    gcs_error_handler,
    is_gcs_path,
    s3_error_handler,
)
from .shaping import Shaper, validate
from .storage import StorageBackend, create_backend

_WRITE_METHODS = ["PUT", "DELETE", "PATCH"]


def create_app(config: Config | None = None, backend: StorageBackend | None = None) -> FastAPI:
    """Build the application. ``backend`` overrides the one named in ``config``."""
    config = config or Config.from_env()
    if bool(config.tls_cert) != bool(config.tls_key):
        raise ValueError("tls_cert and tls_key must be given together")
    if len({key.access_key for key in config.signing_keys}) != len(config.signing_keys):
        raise ValueError("two keys have the same access key")
    app = FastAPI(
        title="hadro", version=__version__, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.config = config
    app.state.backend = backend or create_backend(config)
    app.add_exception_handler(S3Error, s3_error_handler)
    app.add_exception_handler(GCSError, gcs_error_handler)

    @app.get("/health", include_in_schema=False)
    def health():
        return {"status": "ok"}

    if config.auth_enabled:
        app.add_middleware(BaseHTTPMiddleware, dispatch=_signature_check)

    # The GCS JSON API lives under /storage, /download, /upload and /batch, which the
    # S3 routes below would otherwise take for bucket names.
    app.include_router(gcs_router)

    # Registered before the read routes so a PUT to /bucket/key is rejected as
    # read-only rather than with FastAPI's JSON 405.
    @app.api_route("/", methods=_WRITE_METHODS, include_in_schema=False)
    @app.api_route("/{path:path}", methods=_WRITE_METHODS, include_in_schema=False)
    async def read_only(request: Request, path: str = ""):
        await drain(request)
        raise MethodNotAllowed()

    app.include_router(buckets_router)
    app.include_router(objects_router)

    # Added last so it is outermost: latency and throttling cover the whole request.
    validate(config)
    if config.shaping_enabled:
        app.add_middleware(Shaper, config=config)
    return app


async def _signature_check(request: Request, call_next) -> Response:
    if request.url.path == "/health":
        return await call_next(request)
    config: Config = request.app.state.config
    body = await request.body()
    if is_gcs_path(request.url.path):
        # GCS clients cannot sign SigV4; they send the secret key as an OAuth token.
        # A temporary key or one with its own buckets is for S3 only.
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not any(
            hmac.compare_digest(token.strip().encode(), key.secret_key.encode())
            for key in config.signing_keys
            if key.buckets is None and key.session_token is None
        ):
            error = GCSError(401, "required", "Anonymous caller does not have access.")
            return await gcs_error_handler(request, error)
        return await call_next(request)
    try:
        key = auth.verify(
            method=request.method,
            raw_path=request.scope.get("raw_path", request.url.path.encode()).decode("latin-1"),
            query_string=request.scope.get("query_string", b"").decode("latin-1"),
            headers={k.lower(): v for k, v in request.headers.items()},
            body=body,
            keys=config.signing_keys,
            refuse_presigned=config.refuse_presigned,
        )
        # the decoded path, as the routes take the bucket from it; "" is ListBuckets
        bucket = request.scope["path"].removeprefix("/").partition("/")[0]
        if key.buckets is not None and bucket not in key.buckets:
            raise S3Error("AccessDenied", "Access Denied", 403)
    except S3Error as exc:
        return await s3_error_handler(request, exc)
    return await call_next(request)
