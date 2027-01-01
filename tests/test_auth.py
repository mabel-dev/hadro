import hashlib
import hmac
import http.client
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import requests
from botocore.exceptions import ClientError

import hadro
from hadro import auth
from hadro.errors import S3Error

from .conftest import make_s3


@pytest.fixture(scope="module")
def secured(data_dir):
    with hadro.Server(data=str(data_dir), access_key="AKIDTEST", secret_key="s3cr3t") as server:
        yield server


def test_signed_requests_succeed(secured):
    s3 = make_s3(secured.endpoint, "AKIDTEST", "s3cr3t")
    assert "nested" in [b["Name"] for b in s3.list_buckets()["Buckets"]]
    keys = [
        o["Key"]
        for o in s3.list_objects_v2(Bucket="nested", Prefix="b/", Delimiter="/")["Contents"]
    ]
    assert keys == ["b/1.txt", "b/2.txt"]
    body = s3.get_object(Bucket="nested", Key="space and %25.txt")["Body"].read()
    assert body == b"contents of space and %25.txt"
    response = s3.select_object_content(
        Bucket="astronauts",
        Key="astronauts.parquet",
        Expression="SELECT name FROM S3Object LIMIT 1",
        ExpressionType="SQL",
        InputSerialization={"Parquet": {}},
        OutputSerialization={"JSON": {}},
    )
    assert any("Records" in event for event in response["Payload"])


def test_wrong_secret(secured):
    s3 = make_s3(secured.endpoint, "AKIDTEST", "wrong")
    with pytest.raises(ClientError) as err:
        s3.list_buckets()
    assert err.value.response["Error"]["Code"] == "SignatureDoesNotMatch"


def test_unknown_access_key(secured):
    s3 = make_s3(secured.endpoint, "SOMEONE", "s3cr3t")
    with pytest.raises(ClientError) as err:
        s3.get_object(Bucket="nested", Key="a.txt")
    assert err.value.response["Error"]["Code"] == "InvalidAccessKeyId"


def test_anonymous_rejected(secured):
    response = requests.get(f"{secured.endpoint}/nested/a.txt")
    assert response.status_code == 403
    assert b"<Code>AccessDenied</Code>" in response.content
    assert requests.get(f"{secured.endpoint}/health").status_code == 200


def test_presigned_url(secured):
    s3 = make_s3(secured.endpoint, "AKIDTEST", "s3cr3t")
    url = s3.generate_presigned_url(
        "get_object", Params={"Bucket": "nested", "Key": "b/c/3.txt"}, ExpiresIn=60
    )
    response = requests.get(url)
    assert response.status_code == 200 and response.content == b"contents of b/c/3.txt"

    tampered = url.replace("b/c/3.txt", "b/1.txt")
    assert requests.get(tampered).status_code == 403


def test_refuse_presigned(secured, monkeypatch):
    monkeypatch.setattr(secured.config, "refuse_presigned", True)
    s3 = make_s3(secured.endpoint, "AKIDTEST", "s3cr3t")
    where = {"Bucket": "nested", "Key": "b/c/3.txt"}
    response = requests.get(s3.generate_presigned_url("get_object", Params=where, ExpiresIn=60))
    assert response.status_code == 403
    assert b"S3 Tables does not support presigned URLs" in response.content
    assert s3.get_object(**where)["Body"].read() == b"contents of b/c/3.txt"


def test_presigned_url_expiry():
    signed_at = datetime(2026, 1, 1, tzinfo=UTC)
    query = (
        "X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=AKIDTEST%2F20260101%2Feu-west-2%2Fs3"
        "%2Faws4_request&X-Amz-Date=20260101T000000Z&X-Amz-Expires=60"
        "&X-Amz-SignedHeaders=host&X-Amz-Signature=00"
    )
    with pytest.raises(S3Error) as err:
        auth.verify(
            method="GET",
            raw_path="/b/k",
            query_string=query,
            headers={"host": "localhost"},
            body=b"",
            keys=[hadro.Key("AKIDTEST", "s3cr3t")],
            now=signed_at + timedelta(minutes=5),
        )
    assert err.value.message == "Request has expired"


def test_payload_hash_mismatch():
    with pytest.raises(S3Error) as err:
        auth.verify(
            method="POST",
            raw_path="/b/k",
            query_string="select=",
            headers={
                "authorization": "AWS4-HMAC-SHA256 Credential=AKIDTEST/20260101/eu-west-2/s3/"
                "aws4_request, SignedHeaders=host, Signature=00",
                "x-amz-content-sha256": "0" * 64,
            },
            body=b"<xml/>",
            keys=[hadro.Key("AKIDTEST", "s3cr3t")],
        )
    assert err.value.code == "XAmzContentSHA256Mismatch"


def test_canonical_query_is_sorted_and_encoded():
    pairs = [("prefix", "a b/"), ("delimiter", "/"), ("list-type", "2")]
    assert auth.canonical_query(pairs) == "delimiter=%2F&list-type=2&prefix=a%20b%2F"


def signed_get(server, path, extra=None):
    """GET ``path`` exactly as given, signed by AKIDNESTED; ``extra`` headers go unsigned."""
    host = f"{server.config.host}:{server.config.port}"
    date = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    scope = f"{date[:8]}/eu-west-2/s3/aws4_request"
    canonical = (
        f"GET\n{path}\n\nhost:{host}\nx-amz-date:{date}\n\nhost;x-amz-date\nUNSIGNED-PAYLOAD"
    )
    text = f"AWS4-HMAC-SHA256\n{date}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    key = auth.signing_key("one", date[:8], "eu-west-2", "s3")
    signature = hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
    connection = http.client.HTTPConnection(host)
    connection.request(
        "GET",
        path,
        headers={
            "x-amz-date": date,
            "x-amz-content-sha256": "UNSIGNED-PAYLOAD",
            "Authorization": f"AWS4-HMAC-SHA256 Credential=AKIDNESTED/{scope}, "
            f"SignedHeaders=host;x-amz-date, Signature={signature}",
            **(extra or {}),
        },
    )
    response = connection.getresponse()
    return SimpleNamespace(status_code=response.status, content=response.read())


@pytest.fixture
def two_keys(data_dir):
    keys = [
        hadro.Key("AKIDNESTED", "one", buckets=["nested"]),
        hadro.Key("ASIAEVENTS", "two", session_token="tok/en+==", buckets=["events"]),
    ]
    with hadro.Server(data=str(data_dir), keys=keys) as server:
        yield server


def refusal(call, **where):
    with pytest.raises(ClientError) as err:
        call(**where)
    return err.value.response["Error"].get("Code")


def test_each_key_reads_only_its_own_buckets(two_keys):
    nested = make_s3(two_keys.endpoint, "AKIDNESTED", "one")
    events = make_s3(two_keys.endpoint, "ASIAEVENTS", "two", "tok/en+==")
    assert nested.get_object(Bucket="nested", Key="a.txt")["Body"].read() == b"contents of a.txt"
    assert events.list_objects_v2(Bucket="events")["KeyCount"] > 0

    for call, where in [
        (nested.get_object, {"Bucket": "events", "Key": "people.csv"}),
        (nested.list_objects_v2, {"Bucket": "events"}),
        (nested.list_objects_v2, {"Bucket": "no-such-bucket"}),
        (nested.list_buckets, {}),
        (events.get_object, {"Bucket": "nested", "Key": "a.txt"}),
    ]:
        assert refusal(call, **where) == "AccessDenied"

    other = {"Bucket": "events", "Key": "people.csv"}
    url = nested.generate_presigned_url("get_object", Params=other)
    assert requests.get(url).status_code == 403


def test_a_key_does_not_leave_its_bucket_by_path(two_keys):
    assert signed_get(two_keys, "/nested/a.txt").content == b"contents of a.txt"
    for path in (
        "/nested/../events/people.csv",
        "/nested/%2e%2e/events/people.csv",
        "//events/people.csv",
    ):
        response = signed_get(two_keys, path)
        assert response.status_code >= 400
        assert b"Ada" not in response.content


def test_a_temporary_key_needs_its_token(two_keys):
    where = {"Bucket": "events", "Key": "people.csv"}
    good = make_s3(two_keys.endpoint, "ASIAEVENTS", "two", "tok/en+==")
    assert good.get_object(**where)["Body"].read().startswith(b"name")
    assert requests.get(good.generate_presigned_url("get_object", Params=where)).status_code == 200

    missing = make_s3(two_keys.endpoint, "ASIAEVENTS", "two")
    assert refusal(missing.get_object, **where) == "InvalidAccessKeyId"
    wrong = make_s3(two_keys.endpoint, "ASIAEVENTS", "two", "another")
    assert refusal(wrong.get_object, **where) == "InvalidToken"
    unexpected = make_s3(two_keys.endpoint, "AKIDNESTED", "one", "tok/en+==")
    assert refusal(unexpected.get_object, Bucket="nested", Key="a.txt") == "InvalidToken"


def test_an_unsigned_token_is_refused(two_keys):
    response = signed_get(two_keys, "/nested/a.txt", {"x-amz-security-token": "tok/en+=="})
    assert response.status_code == 400  # not this key's token
    two_keys.config.keys = [hadro.Key("AKIDNESTED", "one", session_token="t")]
    response = signed_get(two_keys, "/nested/a.txt", {"x-amz-security-token": "t"})
    assert b"headers present in the request which were not signed" in response.content


def test_keys_can_be_replaced_while_running(two_keys):
    where = {"Bucket": "nested", "Key": "a.txt"}
    old = make_s3(two_keys.endpoint, "AKIDNESTED", "one")
    old.get_object(**where)
    two_keys.config.keys = [hadro.Key("AKIDNEW", "three", buckets=["nested"])]
    assert refusal(old.get_object, **where) == "InvalidAccessKeyId"
    assert make_s3(two_keys.endpoint, "AKIDNEW", "three").get_object(**where)


def test_a_limited_key_is_not_a_gcs_token(two_keys):
    url = f"{two_keys.endpoint}/storage/v1/b/nested/o"
    for secret in ("one", "two", ""):
        assert requests.get(url, headers={"Authorization": f"Bearer {secret}"}).status_code == 401
    two_keys.config.keys = [hadro.Key("AKIDALL", "all")]
    assert requests.get(url, headers={"Authorization": "Bearer all"}).status_code == 200


def test_two_keys_with_one_id_are_refused():
    config = hadro.Config(access_key="A", secret_key="1", keys=[hadro.Key("A", "2")])
    with pytest.raises(ValueError, match="same access key"):
        hadro.create_app(config)


def test_a_key_does_not_print_its_secrets():
    text = repr(hadro.Config(keys=[hadro.Key("A", "s3cr3t", session_token="t0k3n")]))
    assert "'A'" in text and "s3cr3t" not in text and "t0k3n" not in text
