"""Structured logging, request ids and the access log. No database needed."""

import json
import logging
from typing import Annotated
from uuid import uuid4

import httpx
import pytest
from fastapi import Depends

from nyaya.api.cookies import FINGERPRINT_COOKIE
from nyaya.api.deps import get_tenant
from nyaya.auth.tokens import create_access_token
from nyaya.logging_setup import (
    ConsoleFormatter,
    JsonFormatter,
    configure_logging,
    request_id_var,
    tenant_id_var,
)
from nyaya.main import create_app
from nyaya.tenancy import TenantContext

FP = "test-fingerprint-value"
app_log = logging.getLogger("nyaya.test")


def make_record(message: str = "hello", **extra: object) -> logging.LogRecord:
    return logging.getLogger("nyaya.test").makeRecord(
        "nyaya.test", logging.INFO, __file__, 1, message, (), None, extra=extra or None
    )


# ---------- formatters ----------

def test_json_formatter_produces_valid_json_with_core_fields():
    configure_logging("INFO", json_logs=True)  # installs the context factory
    line = JsonFormatter().format(make_record("something happened", status=200))
    data = json.loads(line)
    assert data["message"] == "something happened"
    assert data["level"] == "INFO"
    assert data["logger"] == "nyaya.test"
    assert data["status"] == 200  # custom fields are included
    assert "ts" in data


def test_json_formatter_includes_context_when_set():
    configure_logging("INFO", json_logs=True)
    rid_token = request_id_var.set("req-12345678")
    tenant_token = tenant_id_var.set("tenant-abc")
    try:
        data = json.loads(JsonFormatter().format(make_record()))
    finally:
        request_id_var.reset(rid_token)
        tenant_id_var.reset(tenant_token)
    assert data["request_id"] == "req-12345678"
    assert data["tenant_id"] == "tenant-abc"


def test_json_formatter_omits_context_when_unset():
    configure_logging("INFO", json_logs=True)
    data = json.loads(JsonFormatter().format(make_record()))
    assert "request_id" not in data
    assert "tenant_id" not in data


def test_a_custom_field_cannot_overwrite_a_core_field():
    configure_logging("INFO", json_logs=True)
    data = json.loads(JsonFormatter().format(make_record("real message", level="HACKED")))
    assert data["level"] == "INFO"


def test_json_formatter_includes_exceptions():
    configure_logging("INFO", json_logs=True)
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.getLogger("nyaya.test").makeRecord(
            "nyaya.test", logging.ERROR, __file__, 1, "failed", (), __import__("sys").exc_info()
        )
    assert "ValueError: boom" in json.loads(JsonFormatter().format(record))["exception"]


def test_console_formatter_is_one_readable_line_with_fields():
    configure_logging("INFO", json_logs=False)
    line = ConsoleFormatter().format(make_record("request", method="GET", status=200))
    assert "request" in line and "method=GET" in line and "status=200" in line
    assert "\n" not in line


def test_configure_logging_is_idempotent():
    configure_logging("INFO", json_logs=True)
    configure_logging("DEBUG", json_logs=False)
    ours = [h for h in logging.getLogger().handlers if h.get_name() == "nyaya"]
    assert len(ours) == 1
    configure_logging("INFO", json_logs=False)


# ---------- request id handling ----------

async def ping() -> dict[str, str]:
    app_log.info("inside the endpoint")
    return {"ok": "yes"}


async def whoami(ctx: Annotated[TenantContext, Depends(get_tenant)]) -> dict[str, str]:
    app_log.info("inside the protected endpoint")
    return {"tenant": str(ctx.tenant_id)}


@pytest.fixture
def client():
    app = create_app(readiness_checks={})
    app.add_api_route("/t/ping", ping)
    app.add_api_route("/t/whoami", whoami)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_a_valid_request_id_is_echoed(client):
    resp = await client.get("/health", headers={"X-Request-ID": "abc-1234.5678_xyz"})
    assert resp.headers["x-request-id"] == "abc-1234.5678_xyz"


@pytest.mark.parametrize(
    "bad",
    ["short", "x" * 65, "has spaces in it", "semi;colon;in;it", "<script>alert(1)</script>"],
)
async def test_a_bad_request_id_is_replaced(client, bad):
    resp = await client.get("/health", headers={"X-Request-ID": bad})
    returned = resp.headers["x-request-id"]
    assert returned != bad
    assert len(returned) == 32 and returned.isalnum()  # a generated uuid4 hex


async def test_a_missing_request_id_is_generated(client):
    resp = await client.get("/health")
    assert len(resp.headers["x-request-id"]) == 32


async def test_request_ids_are_unique_per_request(client):
    ids = {(await client.get("/health")).headers["x-request-id"] for _ in range(5)}
    assert len(ids) == 5


# ---------- context reaches the log lines ----------

async def test_endpoint_log_lines_carry_the_request_id(client, caplog):
    caplog.set_level(logging.INFO)
    await client.get("/t/ping", headers={"X-Request-ID": "trace-me-0001"})
    inside = [r for r in caplog.records if r.getMessage() == "inside the endpoint"]
    assert [r.request_id for r in inside] == ["trace-me-0001"]


async def test_concurrent_requests_do_not_mix_up_their_ids(client, caplog):
    import asyncio

    caplog.set_level(logging.INFO)
    ids = [f"concurrent-{n:04d}" for n in range(10)]
    await asyncio.gather(*(client.get("/t/ping", headers={"X-Request-ID": i}) for i in ids))
    seen = {r.request_id for r in caplog.records if r.getMessage() == "inside the endpoint"}
    assert seen == set(ids)


async def test_request_context_does_not_leak_after_the_request(client):
    await client.get("/t/ping", headers={"X-Request-ID": "leaky-check-01"})
    assert request_id_var.get() is None


# ---------- the access log ----------

def access_records(caplog):
    return [r for r in caplog.records if r.name == "nyaya.access"]


async def test_each_request_writes_one_access_line(client, caplog):
    caplog.set_level(logging.INFO)
    await client.get("/t/ping")
    (record,) = access_records(caplog)
    assert (record.method, record.path, record.status) == ("GET", "/t/ping", 200)
    assert record.duration_ms >= 0


async def test_access_line_never_contains_the_query_string(client, caplog):
    caplog.set_level(logging.INFO)
    await client.get("/t/ping?token=super-secret-value")
    (record,) = access_records(caplog)
    assert record.path == "/t/ping"
    assert "super-secret-value" not in json.dumps(record.__dict__, default=str)


async def test_health_checks_do_not_spam_the_info_log(client, caplog):
    caplog.set_level(logging.INFO)
    await client.get("/health")
    assert access_records(caplog) == []


async def test_authenticated_requests_log_the_tenant(client, caplog):
    caplog.set_level(logging.INFO)
    tenant_id = uuid4()
    token = create_access_token(uuid4(), tenant_id, ["viewer"], FP)
    resp = await client.get(
        "/t/whoami",
        headers={"Authorization": f"Bearer {token}", "Cookie": f"{FINGERPRINT_COOKIE}={FP}"},
    )
    assert resp.status_code == 200
    inside = [r for r in caplog.records if r.getMessage() == "inside the protected endpoint"]
    assert [r.tenant_id for r in inside] == [str(tenant_id)]
    (record,) = access_records(caplog)
    assert record.tenant_id == str(tenant_id)  # the access line has it too


async def test_unauthenticated_requests_have_no_tenant(client, caplog):
    caplog.set_level(logging.INFO)
    resp = await client.get("/t/whoami")
    assert resp.status_code == 401
    (record,) = access_records(caplog)
    assert record.tenant_id is None
    assert record.status == 401
