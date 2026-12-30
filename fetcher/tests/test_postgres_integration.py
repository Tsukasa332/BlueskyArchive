import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from archive.db.base import Base
from archive.db.models import Actor, Post, Repost
from app.repository import ARCHIVE_SCHEMA_VERSION, ArchiveRepository
from app.sync import POST_COLLECTION, SyncService


@pytest.fixture()
def postgres_session():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql":
        pytest.fail("TEST_DATABASE_URL must use PostgreSQL; SQLite is not an integration-test substitute")
    schema = f"test_{uuid4().hex}"
    with engine.connect() as connection:
        transaction = connection.begin()
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        Base.metadata.create_all(connection)
        # A sync rollback must not discard the outer transaction and its test schema.
        session = Session(connection, autoflush=False, expire_on_commit=False, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()
    engine.dispose()


def test_incremental_sync_stops_at_saved_rkey_boundary(postgres_session):
    repo = ArchiveRepository(postgres_session)
    state = repo.get_state("posts")
    state.metadata_json = {
        "newest_rkey": "3boundary",
        "last_full_reconcile_at": datetime.now(timezone.utc).isoformat(),
    }
    postgres_session.commit()
    records = [
        {"uri": "at://did:plc:owner/app.bsky.feed.post/3new", "cid": "new-cid", "value": {"text": "new", "createdAt": "2026-07-11T00:00:00Z"}},
        {"uri": "at://did:plc:owner/app.bsky.feed.post/3boundary", "cid": "old-cid", "value": {"text": "old", "createdAt": "2026-07-10T00:00:00Z"}},
    ]

    class Client:
        did = "did:plc:owner"

        def list_records(self, collection, **kwargs):
            assert collection == POST_COLLECTION
            return {"records": records}

        def get_posts(self, uris):
            return {"posts": [{"uri": uri, "author": {"did": "did:plc:owner"}, "record": {"text": "new"}} for uri in uris]}

    service = SyncService(postgres_session, Client(), object(), full_reconcile_interval_seconds=86400)
    assert service._sync_posts()[:3] == (1, 1, 0)
    assert list(postgres_session.scalars(select(Post.uri)).all()) == [records[0]["uri"]]


def test_post_and_repost_deletion_reconciliation_uses_database_state(postgres_session):
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    actor = Actor(did="did:plc:owner", raw_json={})
    postgres_session.add(actor)
    postgres_session.flush()
    postgres_session.add(Post(
        uri="at://did:plc:owner/app.bsky.feed.post/old", author_did=actor.did, text="old",
        raw_record_json={}, raw_view_json={}, repo_seen_at=old, deleted=False,
    ))
    postgres_session.add(Repost(
        uri="at://did:plc:owner/app.bsky.feed.repost/old", actor_did=actor.did,
        subject_uri="at://did:plc:other/app.bsky.feed.post/subject", raw_record_json={}, raw_view_json={},
        repo_seen_at=old, deleted=False,
    ))
    postgres_session.flush()
    repo = ArchiveRepository(postgres_session)
    scan_started = datetime.now(timezone.utc)

    assert repo.mark_posts_not_seen_since(author_did=actor.did, scan_started_at=scan_started) == 1
    assert repo.mark_reposts_not_seen_since(actor_did=actor.did, scan_started_at=scan_started) == 1


@pytest.mark.parametrize("source,model", [("posts", Post), ("reposts", Repost)])
def test_incomplete_full_scan_preserves_records_and_resumes(postgres_session, source, model):
    owner = "did:plc:owner"
    postgres_session.add(Actor(did=owner, raw_json={}))
    postgres_session.flush()
    old = datetime.now(timezone.utc) - timedelta(days=1)
    common = dict(raw_record_json={}, raw_view_json={}, repo_seen_at=old, deleted=False)
    if model is Post:
        item = Post(uri=f"at://{owner}/app.bsky.feed.post/old", author_did=owner, text="old", **common)
    else:
        item = Repost(uri=f"at://{owner}/app.bsky.feed.repost/old", actor_did=owner,
                      subject_uri="at://did:plc:other/app.bsky.feed.post/subject", **common)
    postgres_session.add(item)
    postgres_session.commit()

    class Client:
        did = owner
        pages = iter([{"records": [], "cursor": "next"}, {}, {"records": []}])
        cursors = []

        def list_records(self, collection, *, cursor, limit):
            self.cursors.append(cursor)
            return next(self.pages)

    service = SyncService(postgres_session, Client(), object())
    scan = service._sync_posts if model is Post else service._sync_reposts
    with pytest.raises(ValueError, match="records"):
        scan()
    postgres_session.rollback()
    state = service.repo.get_state(source)
    assert not item.deleted
    assert state.cursor == "next"
    assert state.last_success_at is None
    assert scan()[3] == 1
    assert Client.cursors == [None, "next", "next"]
    assert item.deleted
    assert state.cursor is None
    assert state.last_success_at is not None


@pytest.mark.parametrize("source", ["posts", "reposts"])
def test_missing_records_cannot_delete_or_finish_scan(postgres_session, source):
    class Client:
        did = "did:plc:owner"

        def list_records(self, collection, **kwargs):
            return {}

    service = SyncService(postgres_session, Client(), object())
    scan = service._sync_posts if source == "posts" else service._sync_reposts
    with pytest.raises(ValueError, match="records"):
        scan()
    assert service.repo.get_state(source).last_success_at is None


@pytest.mark.parametrize("bad_page", [{}, {"follows": [{}]}, {"follows": [], "cursor": "again"}])
def test_incomplete_follow_scan_keeps_previous_list(postgres_session, bad_page):
    class Client:
        did = "did:plc:owner"

        def get_follows(self, actor, *, cursor, limit):
            return {"follows": [], "cursor": "again"} if cursor is None else bad_page

    service = SyncService(postgres_session, Client(), object())
    service.repo.save_following_dids(["did:plc:friend"])
    state = service.repo.get_state("following")
    old = state.last_success_at = datetime.now(timezone.utc) - timedelta(hours=2)
    postgres_session.commit()
    service._sync_following()
    assert state.last_success_at == old
    assert state.last_error_at > old
    assert state.metadata_json["following_dids"] == ["did:plc:friend"]


@pytest.mark.parametrize("source,model", [("posts", Post), ("reposts", Repost)])
def test_full_scan_keeps_unchanged_final_page(postgres_session, source, model):
    owner = "did:plc:owner"
    postgres_session.add(Actor(did=owner, raw_json={}))
    postgres_session.flush()
    previous = datetime.now(timezone.utc) - timedelta(days=1)
    common = dict(cid="same", repo_seen_at=previous, deleted=False, raw_record_json={},
                  archive_schema_version=ARCHIVE_SCHEMA_VERSION)
    if model is Post:
        item = Post(uri=f"at://{owner}/app.bsky.feed.post/live", author_did=owner,
                    text="live", raw_view_json={}, **common)
    else:
        view = {"author": {"did": "did:plc:other"}, "record": {"text": "live"}}
        item = Repost(uri=f"at://{owner}/app.bsky.feed.repost/live", actor_did=owner,
                      subject_uri="at://did:plc:other/app.bsky.feed.post/subject",
                      raw_view_json={"subject_view": view}, **common)
    postgres_session.add(item)
    postgres_session.commit()

    class Client:
        did = owner

        def list_records(self, collection, **kwargs):
            return {"records": [{"uri": item.uri, "cid": "same", "value": {}}]}

    service = SyncService(postgres_session, Client(), object())
    scan = service._sync_posts if model is Post else service._sync_reposts
    assert scan() == (0, 0, 0, 0)
    postgres_session.refresh(item)
    assert item.repo_seen_at > previous
    assert not item.deleted
