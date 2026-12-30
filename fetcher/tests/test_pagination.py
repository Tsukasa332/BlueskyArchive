import httpx
import pytest

from app.bluesky_client import BlueskyClient
from app.pagination import record_page
from app.sync import POST_COLLECTION

OWNER = "did:plc:owner"
RECORD = {"uri": f"at://{OWNER}/{POST_COLLECTION}/entry", "cid": "fixture", "value": {"text": "test"}}


@pytest.mark.parametrize("data", [
    None, {}, {"records": None}, {"records": {}}, {"records": [None]},
    {"records": [{}]}, {"records": [{**RECORD, "cid": ""}]}, {"records": [{**RECORD, "value": None}]},
    {"records": [{**RECORD, "uri": f"at://did:plc:other/{POST_COLLECTION}/entry"}]},
    {"records": [{**RECORD, "uri": f"at://{OWNER}/app.bsky.feed.repost/entry"}]},
    {"records": [{**RECORD, "uri": f"at://{OWNER}/{POST_COLLECTION}/"}]},
    {"records": [], "cursor": None}, {"records": [], "cursor": ""}, {"records": [], "cursor": 1},
])
def test_invalid_page_cannot_authorize_reconciliation(data):
    with pytest.raises(ValueError):
        record_page(data, OWNER, POST_COLLECTION, set())


def test_record_cursor_cycle_including_saved_cursor():
    seen = {"saved"}
    assert record_page({"records": [RECORD], "cursor": "next"}, OWNER, POST_COLLECTION, seen) == ([RECORD], "next")
    with pytest.raises(ValueError, match="repeated"):
        record_page({"records": [], "cursor": "saved"}, OWNER, POST_COLLECTION, seen)


@pytest.mark.parametrize("stream", [False, True])
def test_api_error_body_is_not_logged(caplog, stream):
    client = BlueskyClient("alice.test", "fixture")
    client.client.close()
    client.client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(403, text="private-response")))
    client.access_jwt = "fixture"
    client.did = OWNER
    try:
        with pytest.raises(httpx.HTTPStatusError):
            if stream:
                with client.stream_blob(OWNER, "fixture"):
                    pytest.fail("error response was returned as content")
            else:
                client.list_records(POST_COLLECTION)
        assert "status=403" in caplog.text
        assert "private-response" not in caplog.text
    finally:
        client.close()


def test_manual_reconciliation_does_not_apply_partial_inventory(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/fixture")
    monkeypatch.setenv("BLSKY_IDENTIFIER", "alice.test")
    monkeypatch.setenv("BLSKY_APP_PASSWORD", "fixture")
    from app import reconcile_deletions as reconcile

    client = Mock(did=OWNER)
    client.list_records.side_effect = [{"records": [RECORD], "cursor": "next"}, {}]
    factory = Mock()
    monkeypatch.setattr(reconcile, "BlueskyClient", Mock(return_value=client))
    monkeypatch.setattr(reconcile, "make_session_factory", Mock(return_value=factory))
    with pytest.raises(ValueError, match="records"):
        reconcile.reconcile_posts()
    factory.assert_not_called()
    client.close.assert_called_once()
