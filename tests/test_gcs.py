"""The GCS JSON API front-end, driven by google-cloud-storage and raw requests."""

import base64
import dataclasses
import hashlib
from datetime import UTC, datetime

import pytest
import requests

import hadro
from hadro.storage.local import LocalBackend

from .conftest import make_s3

storage = pytest.importorskip("google.cloud.storage")
from google.api_core import exceptions as gcs_errors
from google.auth.credentials import AnonymousCredentials
from google.oauth2.credentials import Credentials

NESTED = ["a.txt", "b/1.txt", "b/2.txt", "b/c/3.txt", "d/4.txt", "d/e/5.txt", "space and %25.txt", "z.csv"]  # fmt: skip


def make_gcs(endpoint: str, credentials=None):
    return storage.Client(
        credentials=credentials or AnonymousCredentials(),
        project="test",
        client_options={"api_endpoint": endpoint},
    )


@pytest.fixture(scope="module")
def gcs(server):
    return make_gcs(server.endpoint)


def test_list_buckets(gcs):
    names = [b.name for b in gcs.list_buckets()]
    assert names == ["astronauts", "empty", "events", "nested", "planets", "tweets"]


def test_get_bucket(gcs):
    bucket = gcs.get_bucket("nested")
    assert bucket.name == "nested" and bucket.location == "EU-WEST-2"
    assert gcs.lookup_bucket("missing") is None
    with pytest.raises(gcs_errors.NotFound):
        gcs.get_bucket("missing")


def test_list_recursive(gcs):
    assert [b.name for b in gcs.list_blobs("nested")] == NESTED
    assert list(gcs.list_blobs("empty")) == []


def test_list_with_delimiter(gcs):
    blobs = gcs.list_blobs("nested", delimiter="/")
    assert [b.name for b in blobs] == ["a.txt", "space and %25.txt", "z.csv"]
    assert sorted(blobs.prefixes) == ["b/", "d/"]
    blobs = gcs.list_blobs("nested", prefix="b/", delimiter="/")
    assert [b.name for b in blobs] == ["b/1.txt", "b/2.txt"]
    assert blobs.prefixes == {"b/c/"}


@pytest.mark.parametrize("page_size", [1, 2, 3, 1000])
def test_pagination(gcs, page_size):
    pages = gcs.list_blobs("nested", page_size=page_size).pages
    assert [b.name for page in pages for b in page] == NESTED


def test_pagination_with_delimiter(server):
    prefixes, names, token = [], [], None
    while True:
        params = {"delimiter": "/", "maxResults": 1, **({"pageToken": token} if token else {})}
        body = requests.get(f"{server.endpoint}/storage/v1/b/nested/o", params=params).json()
        prefixes += body.get("prefixes", [])
        names += [item["name"] for item in body.get("items", [])]
        token = body.get("nextPageToken")
        if not token:
            break
    assert names == ["a.txt", "space and %25.txt", "z.csv"] and prefixes == ["b/", "d/"]


def test_offsets(gcs):
    blobs = gcs.list_blobs("nested", start_offset="b/2.txt", end_offset="d/e/5.txt")
    assert [b.name for b in blobs] == ["b/2.txt", "b/c/3.txt", "d/4.txt"]


def test_list_missing_bucket(gcs):
    with pytest.raises(gcs_errors.NotFound):
        list(gcs.list_blobs("missing"))


def test_object_metadata(gcs, data_dir):
    blob = gcs.bucket("nested").get_blob("b/c/3.txt")
    path = data_dir / "nested" / "b" / "c" / "3.txt"
    assert blob.size == path.stat().st_size
    assert blob.content_type == "text/plain"
    mtime = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    assert abs((blob.updated - mtime).total_seconds()) < 0.001
    # The local backend's ETag is not an MD5 of the contents, so none is published.
    assert blob.md5_hash is None
    assert blob.generation == gcs.bucket("nested").get_blob("b/c/3.txt").generation


def test_missing_object(gcs):
    assert gcs.bucket("nested").get_blob("nope.txt") is None
    assert not gcs.bucket("nested").blob("nope.txt").exists()
    with pytest.raises(gcs_errors.NotFound):
        gcs.bucket("nested").blob("nope.txt").download_as_bytes()
    with pytest.raises(gcs_errors.NotFound):
        gcs.bucket("missing").blob("a.txt").download_as_bytes()


@pytest.mark.parametrize("key", ["a.txt", "b/c/3.txt", "space and %25.txt"])
def test_download(gcs, key):
    bucket = gcs.bucket("nested")
    expected = f"contents of {key}".encode()
    assert bucket.blob(key).download_as_bytes() == expected
    assert bucket.get_blob(key).download_as_bytes() == expected  # via mediaLink


def test_ranged_download(gcs, data_dir):
    blob = gcs.bucket("astronauts").blob("astronauts.parquet")
    data = (data_dir / "astronauts" / "astronauts.parquet").read_bytes()
    assert blob.download_as_bytes(start=0, end=3) == b"PAR1"
    assert blob.download_as_bytes(start=len(data) - 4) == b"PAR1"
    assert blob.download_as_bytes(start=100, end=199) == data[100:200]


def test_alt_media_on_object_path(server):
    url = f"{server.endpoint}/storage/v1/b/nested/o/b%2Fc%2F3.txt"
    response = requests.get(url, params={"alt": "media"}, headers={"Range": "bytes=0-7"})
    assert response.status_code == 206 and response.content == b"contents"
    assert response.headers["content-range"] == "bytes 0-7/21"
    response = requests.get(url, params={"alt": "media"}, headers={"Range": "bytes=999-"})
    assert response.status_code == 416
    assert response.json()["error"]["errors"][0]["reason"] == "requestedRangeNotSatisfiable"


def test_generation_preconditions(server, gcs):
    blob = gcs.bucket("nested").get_blob("a.txt")
    url = f"{server.endpoint}/download/storage/v1/b/nested/o/a.txt"
    assert requests.get(url, params={"generation": blob.generation}).ok
    assert requests.get(url, params={"generation": 1}).status_code == 404
    assert requests.get(url, params={"ifGenerationMatch": blob.generation}).ok
    assert requests.get(url, params={"ifGenerationMatch": 1}).status_code == 412
    assert requests.get(url, params={"ifGenerationNotMatch": blob.generation}).status_code == 304


def test_error_shape(server):
    response = requests.get(f"{server.endpoint}/storage/v1/b/nested/o/nope.txt")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    error = response.json()["error"]
    assert error["code"] == 404 and error["errors"][0]["reason"] == "notFound"
    assert requests.get(f"{server.endpoint}/storage/v1/b/nested/iam").status_code == 501
    response = requests.get(f"{server.endpoint}/storage/v1/b/nested/o", params={"matchGlob": "*"})
    assert response.status_code == 501


def test_writes_are_rejected(gcs, server):
    with pytest.raises(gcs_errors.Forbidden):
        gcs.bucket("nested").blob("new.txt").upload_from_string(b"x")
    with pytest.raises(gcs_errors.Forbidden):
        gcs.bucket("nested").blob("a.txt").delete()
    with pytest.raises(gcs_errors.Forbidden):
        gcs.create_bucket("another")
    for method in ("PATCH", "PUT"):
        response = requests.request(method, f"{server.endpoint}/storage/v1/b/nested/o/a.txt")
        assert response.status_code == 403 and response.json()["error"]["code"] == 403


def test_nothing_was_written(data_dir):
    assert not (data_dir / "nested" / "new.txt").exists()
    assert not (data_dir / "another").exists()


def test_s3_still_works(s3):
    # The GCS routes take /storage, /download, /upload and /batch, nothing else.
    assert s3.get_object(Bucket="nested", Key="a.txt")["Body"].read() == b"contents of a.txt"


class _HashingBackend(LocalBackend):
    """A local backend that knows each object's MD5, like the GCS backend does."""

    def head_object(self, bucket, key):
        info = super().head_object(bucket, key)
        if info is None:
            return None
        return dataclasses.replace(
            info, md5=hashlib.md5(self.get_object(bucket, key)).digest(), generation=42
        )


def test_md5_is_published_and_verified(data_dir):
    with hadro.Server(backend=_HashingBackend(str(data_dir))) as server:
        gcs = make_gcs(server.endpoint)
        blob = gcs.bucket("nested").get_blob("a.txt")
        digest = hashlib.md5(b"contents of a.txt").digest()
        assert blob.md5_hash == base64.b64encode(digest).decode() and blob.generation == 42
        # google-cloud-storage checks the download against x-goog-hash.
        assert blob.download_as_bytes(checksum="md5") == b"contents of a.txt"
        response = requests.get(f"{server.endpoint}/download/storage/v1/b/nested/o/a.txt")
        assert response.headers["x-goog-hash"] == "md5=" + base64.b64encode(digest).decode()


def test_gcs_backend_through_hadro(data_dir, monkeypatch):
    """hadro's own GCS backend, pointed at hadro's GCS API, serving S3 clients."""
    with hadro.Server(data=str(data_dir)) as emulator:
        monkeypatch.setenv("STORAGE_EMULATOR_HOST", emulator.endpoint)
        with hadro.Server(hadro.Config(backend="gcs", gcs_project="test", cache_mb=0)) as front:
            s3 = make_s3(front.endpoint)
            names = [b["Name"] for b in s3.list_buckets()["Buckets"]]
            assert "nested" in names
            listing = s3.list_objects_v2(Bucket="nested", Prefix="b/", Delimiter="/")
            assert [o["Key"] for o in listing["Contents"]] == ["b/1.txt", "b/2.txt"]
            body = s3.get_object(Bucket="nested", Key="space and %25.txt")["Body"].read()
            assert body == b"contents of space and %25.txt"
            part = s3.get_object(Bucket="nested", Key="a.txt", Range="bytes=0-7")["Body"].read()
            assert part == b"contents"


@pytest.fixture(scope="module")
def secured(data_dir):
    with hadro.Server(data=str(data_dir), access_key="AKIDTEST", secret_key="s3cr3t") as server:
        yield server


def test_auth_needs_the_secret_as_a_bearer_token(secured):
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic s3cr3t"}):
        for path in ("/storage/v1/b", "/download/storage/v1/b/nested/o/a.txt"):
            response = requests.get(secured.endpoint + path, headers=headers)
            assert response.status_code == 401
            assert response.json()["error"]["errors"][0]["reason"] == "required"
    right = make_gcs(secured.endpoint, Credentials(token="s3cr3t"))
    assert "nested" in [b.name for b in right.list_buckets()]
    assert right.bucket("nested").blob("a.txt").download_as_bytes() == b"contents of a.txt"
