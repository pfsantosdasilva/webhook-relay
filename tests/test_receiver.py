import json
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.exc import OperationalError

from app.db.models import FulfillmentEffect
from app.signing import signature
from receiver.main import create_app, fresh


def signed(settings, event_id, body):
    timestamp = str(int(time.time()))
    return {
        "X-Webhook-Id": str(event_id),
        "X-Webhook-Timestamp": timestamp,
        "X-Webhook-Signature": signature(
            settings.signing_secret.get_secret_value(), timestamp, body
        ),
    }


def test_concurrent_duplicates_and_receiver_restart(app, settings):
    event_id = uuid4()
    body = json.dumps({"id": str(event_id), "type": "order.created", "data": {}}).encode()
    headers = signed(settings, event_id, body)
    with TestClient(create_app(settings)) as receiver:
        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(
                pool.map(
                    lambda _: receiver.post("/webhooks", content=body, headers=headers), range(8)
                )
            )
        assert all(r.status_code == 200 for r in replies)
    with TestClient(create_app(settings)) as restarted:
        assert restarted.post("/webhooks", content=body, headers=headers).status_code == 200
    with app.state.sessions() as session:
        assert session.scalar(select(func.count()).select_from(FulfillmentEffect)) == 1
        assert session.get(FulfillmentEffect, event_id).outbound_body == body
    # Event ID owns the effect: a repeated receipt cannot overwrite it.
    changed = json.dumps({"id": str(event_id), "data": {"changed": True}}).encode()
    with TestClient(create_app(settings)) as receiver:
        assert (
            receiver.post(
                "/webhooks", content=changed, headers=signed(settings, event_id, changed)
            ).status_code
            == 200
        )
    with app.state.sessions() as session:
        assert session.get(FulfillmentEffect, event_id).outbound_body == body


def test_invalid_receipts_do_not_create_effect(app, settings):
    event_id = uuid4()
    with TestClient(create_app(settings)) as receiver:
        for body in (b"{}", b"[]", b"null", b"not-json", b'{"id":"invalid"}'):
            assert (
                receiver.post(
                    "/webhooks", content=body, headers=signed(settings, event_id, body)
                ).status_code
                == 422
            )
        body = json.dumps({"id": str(uuid4())}).encode()
        assert (
            receiver.post(
                "/webhooks", content=body, headers=signed(settings, event_id, body)
            ).status_code
            == 422
        )
        assert receiver.post("/webhooks", content=body).status_code == 401
        assert receiver.post("/webhooks", content=b"x" * (32 * 1024 + 1)).status_code == 413
    with app.state.sessions() as session:
        assert session.scalar(select(func.count()).select_from(FulfillmentEffect)) == 0


def test_effect_rollback_and_retry_after_database_failure(app, settings):
    event_id = uuid4()
    body = json.dumps({"id": str(event_id), "data": {}}).encode()
    receiver_app = create_app(settings)
    engine = receiver_app.state.sessions.kw["bind"]

    def fail_after_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO fulfillment_effects"):
            raise OperationalError("private SQL", {}, Exception("private database details"))

    event.listen(engine, "after_cursor_execute", fail_after_insert)
    with TestClient(receiver_app) as receiver:
        response = receiver.post(
            "/webhooks", content=body, headers=signed(settings, event_id, body)
        )
        assert response.status_code == 503
        assert response.json() == {"detail": "Receiver database unavailable"}
        with app.state.sessions() as session:
            assert session.get(FulfillmentEffect, event_id) is None
        event.remove(engine, "after_cursor_execute", fail_after_insert)
        assert (
            receiver.post(
                "/webhooks", content=body, headers=signed(settings, event_id, body)
            ).status_code
            == 200
        )
    with app.state.sessions() as session:
        assert session.get(FulfillmentEffect, event_id) is not None


def test_signature_headers_are_strict(app, settings):
    event_id = uuid4()
    body = json.dumps({"id": str(event_id)}).encode()
    good = signed(settings, event_id, body)
    bad_signature = "v1=" + "0" * 64

    def post(receiver, pairs, content=body):
        return receiver.post("/webhooks", content=content, headers=pairs).status_code

    with TestClient(create_app(settings)) as receiver:
        # Duplicate security headers are rejected whichever value comes first.
        for first, second in (
            (good["X-Webhook-Signature"], bad_signature),
            (bad_signature, good["X-Webhook-Signature"]),
        ):
            pairs = [
                ("X-Webhook-Id", str(event_id)),
                ("X-Webhook-Timestamp", good["X-Webhook-Timestamp"]),
                ("X-Webhook-Signature", first),
                ("X-Webhook-Signature", second),
            ]
            assert post(receiver, pairs) == 401
        pairs = [
            ("X-Webhook-Id", str(event_id)),
            ("X-Webhook-Timestamp", "1"),
            ("X-Webhook-Timestamp", good["X-Webhook-Timestamp"]),
            ("X-Webhook-Signature", good["X-Webhook-Signature"]),
        ]
        assert post(receiver, pairs) == 401
        # Other version prefixes, bare digests and missing headers.
        assert (
            post(receiver, {**good, "X-Webhook-Signature": "v2=" + good["X-Webhook-Signature"][3:]})
            == 401
        )
        assert (
            post(receiver, {**good, "X-Webhook-Signature": good["X-Webhook-Signature"][3:]}) == 401
        )
        assert post(receiver, {k: v for k, v in good.items() if k != "X-Webhook-Timestamp"}) == 401
        assert post(receiver, {k: v for k, v in good.items() if k != "X-Webhook-Signature"}) == 401
        assert post(receiver, good) == 200


@pytest.mark.parametrize("offset", [-301, 301], ids=["stale", "future"])
def test_timestamp_window_is_enforced(app, settings, offset):
    event_id = uuid4()
    body = json.dumps({"id": str(event_id)}).encode()
    timestamp = str(int(time.time()) + offset)
    secret = settings.signing_secret.get_secret_value()
    headers = {
        "X-Webhook-Id": str(event_id),
        "X-Webhook-Timestamp": timestamp,
        "X-Webhook-Signature": signature(secret, timestamp, body),
    }
    with TestClient(create_app(settings)) as receiver:
        assert receiver.post("/webhooks", content=body, headers=headers).status_code == 401


@pytest.mark.parametrize(
    "timestamp",
    ["9" * 400, " 1700000000 ", "1_7000000", "-1", "1e9", "abc", ""],
)
def test_malformed_timestamps_are_401_not_500(app, settings, timestamp):
    body = json.dumps({"id": str(uuid4())}).encode()
    secret = settings.signing_secret.get_secret_value()
    headers = {
        "X-Webhook-Id": str(uuid4()),
        "X-Webhook-Timestamp": timestamp,
        "X-Webhook-Signature": signature(secret, timestamp, body),
    }
    with TestClient(create_app(settings), raise_server_exceptions=False) as receiver:
        assert receiver.post("/webhooks", content=body, headers=headers).status_code == 401


@pytest.mark.parametrize("body", [b'{"id":5}', b'{"id":null}', b'{"id":["x"]}', b'{"id":{}}'])
def test_non_string_envelope_id_is_422_not_500(app, settings, body):
    with TestClient(create_app(settings), raise_server_exceptions=False) as receiver:
        assert (
            receiver.post(
                "/webhooks", content=body, headers=signed(settings, uuid4(), body)
            ).status_code
            == 422
        )


def test_receiver_publishes_no_api_docs(settings):
    with TestClient(create_app(settings)) as receiver:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert receiver.get(path).status_code == 404


def test_fresh_accepts_only_ascii_digits_in_window():
    now = int(time.time())
    assert fresh(str(now))
    assert not fresh("١٧٠٠٠٠٠٠٠٠")
    assert not fresh(str(now) + "0" * 5)
