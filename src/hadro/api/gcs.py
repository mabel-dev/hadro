"""A read-only Google Cloud Storage JSON API front-end.

Serves the same backend as the S3 API to GCS clients (google-cloud-storage, gcsfs...)
pointed at hadro with ``STORAGE_EMULATOR_HOST``: list buckets, get bucket metadata,
list objects, get object metadata and download objects, including byte ranges.
Anything that writes is refused with ``403``.

https://cloud.google.com/storage/docs/json_api/v1
"""

from __future__ import annotations

import base64
import contextlib
from datetime import UTC, datetime
from urllib.parse import quote

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ..errors import GCSError, drain
from ..s3xml import iso8601
from ..storage import BucketInfo, ObjectInfo, StorageBackend
from .common import paginate, parse_range

router = APIRouter()

MAX_RESULTS = 1000

_JSON = "application/json; charset=UTF-8"
_WRITE_METHODS = ["POST", "PUT", "PATCH", "DELETE"]


def _backend(request: Request) -> StorageBackend:
    return request.app.state.backend


def _json(body: dict) -> Response:
    return JSONResponse(body, media_type=_JSON)


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _no_bucket(bucket: str) -> GCSError:
    return GCSError(404, "notFound", f"The specified bucket does not exist: {bucket}")


def _no_object(bucket: str, key: str) -> GCSError:
    return GCSError(404, "notFound", f"No such object: {bucket}/{key}")


def _invalid_range(size: int) -> GCSError:
    return GCSError(
        416,
        "requestedRangeNotSatisfiable",
        f"The requested range cannot be satisfied (size {size}).",
    )


def _generation(info: ObjectInfo) -> int:
    # GCS generations are microsecond timestamps; deriving one from the modification
    # time keeps it stable across requests and changes it whenever the object does.
    if info.generation:
        return info.generation
    return int(info.last_modified.timestamp() * 1_000_000)


def _int_param(request: Request, name: str, default: int) -> int:
    value = request.query_params.get(name)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError:
        raise GCSError(400, "invalid", f"Invalid value for {name}: {value}") from None


def _bucket_resource(request: Request, bucket: BucketInfo) -> dict:
    created = iso8601(bucket.created)
    return {
        "kind": "storage#bucket",
        "id": bucket.name,
        "selfLink": f"{_base_url(request)}/storage/v1/b/{quote(bucket.name, safe='')}",
        "projectNumber": "0",
        "name": bucket.name,
        "timeCreated": created,
        "updated": created,
        "metageneration": "1",
        "location": request.app.state.config.region.upper(),
        "locationType": "region",
        "storageClass": "STANDARD",
        "etag": "CAE=",
    }


def _object_resource(request: Request, bucket: str, info: ObjectInfo) -> dict:
    generation = _generation(info)
    base = _base_url(request)
    path = f"b/{quote(bucket, safe='')}/o/{quote(info.key, safe='')}"
    modified = iso8601(info.last_modified)
    resource = {
        "kind": "storage#object",
        "id": f"{bucket}/{info.key}/{generation}",
        "selfLink": f"{base}/storage/v1/{path}",
        "mediaLink": f"{base}/download/storage/v1/{path}?generation={generation}&alt=media",
        "name": info.key,
        "bucket": bucket,
        "generation": str(generation),
        "metageneration": "1",
        "contentType": info.content_type,
        "storageClass": "STANDARD",
        "size": str(info.size),
        "etag": info.etag.strip('"'),
        "timeCreated": modified,
        "updated": modified,
        "timeStorageClassUpdated": modified,
    }
    # Only a real MD5 is published: clients verify downloads against it, and a
    # local-backend ETag is not one.
    if info.md5:
        resource["md5Hash"] = base64.b64encode(info.md5).decode("ascii")
    return resource


def _lookup(request: Request, bucket: str, key: str) -> ObjectInfo:
    backend = _backend(request)
    info = backend.head_object(bucket, key) if key else None
    if info is None:
        if not backend.bucket_exists(bucket):
            raise _no_bucket(bucket)
        raise _no_object(bucket, key)
    _check_preconditions(request, bucket, info)
    return info


def _check_preconditions(request: Request, bucket: str, info: ObjectInfo) -> None:
    """``generation`` and the ``if(Meta)Generation(Not)Match`` preconditions.

    hadro keeps one version of each object, with metageneration 1.
    """
    params = request.query_params
    generation = str(_generation(info))
    if params.get("generation") not in (None, "", generation):
        raise _no_object(bucket, info.key)
    for name, current in (("ifGenerationMatch", generation), ("ifMetagenerationMatch", "1")):
        if params.get(name) not in (None, current):
            raise GCSError(
                412,
                "conditionNotMet",
                "At least one of the pre-conditions you specified did not hold.",
            )
    for name, current in (("ifGenerationNotMatch", generation), ("ifMetagenerationNotMatch", "1")):
        if params.get(name) == current:
            raise GCSError(304, "notModified", "Not modified.")


@router.get("/storage/v1/b")
def list_buckets(request: Request) -> Response:
    """https://cloud.google.com/storage/docs/json_api/v1/buckets/list"""
    prefix = request.query_params.get("prefix", "")
    buckets = [b for b in _backend(request).list_buckets() if b.name.startswith(prefix)]
    body: dict = {"kind": "storage#buckets"}
    if buckets:
        body["items"] = [_bucket_resource(request, b) for b in buckets]
    return _json(body)


@router.get("/storage/v1/b/{bucket}")
def get_bucket(request: Request, bucket: str) -> Response:
    """https://cloud.google.com/storage/docs/json_api/v1/buckets/get"""
    backend = _backend(request)
    if not backend.bucket_exists(bucket):
        raise _no_bucket(bucket)
    created = datetime.fromtimestamp(0, UTC)
    # The creation time is a nicety: a GCS account may read a bucket it cannot list.
    with contextlib.suppress(Exception):
        created = next((b.created for b in backend.list_buckets() if b.name == bucket), created)
    return _json(_bucket_resource(request, BucketInfo(bucket, created)))


@router.get("/storage/v1/b/{bucket}/o")
def list_objects(request: Request, bucket: str) -> Response:
    """https://cloud.google.com/storage/docs/json_api/v1/objects/list"""
    params = request.query_params
    if params.get("matchGlob"):
        raise GCSError(501, "notImplemented", "matchGlob is not implemented by hadro.")
    prefix = params.get("prefix", "")
    delimiter = params.get("delimiter", "")
    start_offset = params.get("startOffset", "")
    end_offset = params.get("endOffset", "")
    include_trailing = params.get("includeTrailingDelimiter", "").lower() == "true"
    max_results = _int_param(request, "maxResults", MAX_RESULTS)
    if max_results < 0:
        raise GCSError(400, "invalid", "maxResults must not be negative.")
    max_results = min(max_results, MAX_RESULTS) or MAX_RESULTS
    token = params.get("pageToken")
    pivot = _decode_token(token) if token else ""

    def objects():
        for obj in _backend(request).list_objects(bucket, prefix):
            if end_offset and obj.key >= end_offset:
                return
            if obj.key >= start_offset:
                yield obj

    try:
        page = paginate(objects(), prefix, delimiter, pivot, max_results, include_trailing)
    except KeyError:
        raise _no_bucket(bucket) from None

    body: dict = {"kind": "storage#objects"}
    if page.truncated and page.last is not None:
        body["nextPageToken"] = _encode_token(page.last)
    if page.prefixes:
        body["prefixes"] = page.prefixes
    if page.contents:
        body["items"] = [_object_resource(request, bucket, obj) for obj in page.contents]
    return _json(body)


@router.get("/storage/v1/b/{bucket}/o/{key:path}")
def get_object(request: Request, bucket: str, key: str) -> Response:
    """https://cloud.google.com/storage/docs/json_api/v1/objects/get

    Returns the object's metadata, or its contents with ``alt=media``.
    """
    alt = request.query_params.get("alt", "json")
    if alt == "media":
        return _media(request, bucket, key)
    if alt != "json":
        raise GCSError(400, "invalid", f"Invalid value for alt: {alt}")
    return _json(_object_resource(request, bucket, _lookup(request, bucket, key)))


@router.get("/download/storage/v1/b/{bucket}/o/{key:path}")
def download_object(request: Request, bucket: str, key: str) -> Response:
    """The download endpoint google-cloud-storage uses for ``Blob.download_*``."""
    return _media(request, bucket, key)


def _media(request: Request, bucket: str, key: str) -> Response:
    info = _lookup(request, bucket, key)
    generation = _generation(info)
    headers = {
        "ETag": info.etag,
        "Accept-Ranges": "bytes",
        "x-goog-generation": str(generation),
        "x-goog-metageneration": "1",
        "x-goog-stored-content-length": str(info.size),
        "x-goog-stored-content-encoding": "identity",
        "x-goog-storage-class": "STANDARD",
    }
    byte_range = parse_range(request.headers.get("range"), info.size, _invalid_range)
    if byte_range is None:
        content = _backend(request).get_object(bucket, key)
        if content is None:  # removed since the lookup
            raise _no_object(bucket, key)
        if info.md5:
            headers["x-goog-hash"] = "md5=" + base64.b64encode(info.md5).decode("ascii")
        return Response(content, headers=headers, media_type=info.content_type)
    start, end = byte_range
    content = _backend(request).get_object(bucket, key, start, end)
    if content is None:
        raise _no_object(bucket, key)
    headers["Content-Range"] = f"bytes {start}-{start + len(content) - 1}/{info.size}"
    return Response(content, status_code=206, headers=headers, media_type=info.content_type)


@router.get("/storage/v1/{rest:path}")
@router.get("/download/{rest:path}")
def not_implemented(request: Request, rest: str) -> Response:
    raise GCSError(501, "notImplemented", f"{request.url.path} is not implemented by hadro.")


@router.api_route("/storage/v1/{rest:path}", methods=_WRITE_METHODS)
@router.api_route("/upload/{rest:path}", methods=_WRITE_METHODS)
@router.api_route("/batch/{rest:path}", methods=_WRITE_METHODS)
async def read_only(request: Request, rest: str) -> Response:
    await drain(request)
    raise GCSError(403, "forbidden", "hadro is read-only; this request is not allowed.")


def _encode_token(key: str) -> str:
    return base64.urlsafe_b64encode(key.encode("utf-8")).decode("ascii")


def _decode_token(token: str) -> str:
    try:
        return base64.b64decode(token.encode("ascii"), altchars=b"-_", validate=True).decode()
    except (ValueError, UnicodeError):
        raise GCSError(400, "invalid", "The page token provided is invalid.") from None
