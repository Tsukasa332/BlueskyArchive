"""Check list responses before they can advance a sync or trigger deletions."""

from typing import Any


def _page(data: Any, field: str, seen: set[str]) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(data, dict) or not isinstance(data.get(field), list):
        raise ValueError(f"Missing or invalid {field} list")
    items = data[field]
    if not all(isinstance(item, dict) for item in items):
        raise ValueError(f"Invalid {field} entry")
    if "cursor" not in data:
        return items, None
    cursor = data["cursor"]
    if not isinstance(cursor, str) or not cursor.strip() or cursor in seen:
        raise ValueError(f"Invalid or repeated {field} cursor")
    seen.add(cursor)
    return items, cursor


def record_page(data: Any, did: str | None, collection: str, seen: set[str]) -> tuple[list[dict[str, Any]], str | None]:
    records, cursor = _page(data, "records", seen)
    if not did:
        raise ValueError("Missing repository DID")
    prefix = f"at://{did}/{collection}/"
    for record in records:
        uri = record.get("uri")
        if not isinstance(uri, str) or not uri.startswith(prefix):
            raise ValueError("Unexpected repository or collection in records")
        rkey = uri[len(prefix):]
        if not rkey or any(c in rkey for c in "/?#") or any(c.isspace() for c in rkey):
            raise ValueError("Invalid record key in records")
        cid = record.get("cid")
        if not isinstance(cid, str) or not cid.strip() or not isinstance(record.get("value"), dict):
            raise ValueError("Invalid cid or value in records")
    return records, cursor


def follow_page(data: Any, seen: set[str]) -> tuple[list[dict[str, Any]], str | None]:
    actors, cursor = _page(data, "follows", seen)
    for actor in actors:
        did = actor.get("did")
        if not isinstance(did, str) or not did.startswith("did:") or not did.split(":")[-1].strip():
            raise ValueError("Missing or invalid DID in follows")
    return actors, cursor
