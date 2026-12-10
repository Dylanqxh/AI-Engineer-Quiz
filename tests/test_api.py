"""Route-layer tests for the CSV export endpoint.

Per SPEC §5.2 the route is called directly with an explicit ``user``: FastAPI's
dependency injection only runs inside the framework, so a direct call is the
cheapest way to assert body, headers and media type without httpx — which CI
does not install. The response is a real ``StreamingResponse`` and its body is
drained through its own iterator, so what is asserted here is what a client
receives, not a reimplementation of it.

Two things a direct call cannot show: the 401 that ``require_user`` raises, and
whether the path is matched by ``/api/assets/{uuid}`` instead. Both are covered
by the HTTP-level case at the bottom under ``importorskip("httpx")``, which also
pins the Content-Type a browser will see.

Every case tags its rows with a unique token so rows from other suites can
neither satisfy nor break the filter it exports.
"""
from __future__ import annotations

import asyncio
import csv
import io
import re
import uuid

import pytest
from starlette.requests import Request

from keepstack import app as app_module
from keepstack import search
from keepstack.app import export_assets, require_user
from keepstack.db import get_conn

# Hard-coded rather than imported from search.EXPORT_COLUMNS: the column order
# is part of the deliverable (and of what a reviewer's spreadsheet shows), so a
# reordering must fail a test instead of quietly redefining the expectation.
CSV_HEADER = ["uuid", "title", "description", "filename", "media_type", "tags", "created_at"]


def _request():
    """A minimal ASGI request: enough scope for ``client_ip`` and the headers."""
    return Request({
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/assets/export",
        "headers": [],
        "query_string": b"",
        "client": ("203.0.113.7", 51234),
    })


async def _drain(iterator) -> str:
    return "".join([chunk async for chunk in iterator])


def _body(response) -> str:
    """Read the whole streamed body, whichever shape the framework wrapped it in.

    ``StreamingResponse`` keeps an async iterator for async content and wraps a
    sync generator in ``iterate_in_threadpool``; either way the chunks are the
    strings the encoder yielded.
    """
    iterator = response.body_iterator
    if hasattr(iterator, "__aiter__"):
        return asyncio.run(_drain(iterator))
    return "".join(iterator)


def _parse_csv(body: str) -> list[list[str]]:
    """Parse a body the way a spreadsheet or ``pandas`` would.

    The BOM is stripped first — that is exactly the caveat recorded for R7: the
    byte-order mark is not part of the first column name.
    """
    assert body.startswith("\ufeff"), "the file must begin with a UTF-8 BOM"
    return list(csv.reader(io.StringIO(body[1:])))


def _records(response) -> list[list[str]]:
    return _parse_csv(_body(response))


def _exported_uuids(response) -> list[str]:
    return [record[0] for record in _records(response)[1:]]


# --- content --------------------------------------------------------------


def test_export_rows_match_list_total_and_paged_order(admin_user, make_asset, make_collection):
    """The file is every match, not the page: count, set and order all agree.

    Five rows over three pages, plus a noise row that only fails the tag
    condition — so a filter leaking out of ``build_query`` shows up as a wrong
    row count rather than as a silently different set.
    """
    token = uuid.uuid4().hex
    word = uuid.uuid4().hex
    tag = f"export-{token}"
    collection = make_collection(f"Export {token}")
    created = [
        make_asset(title=f"Harbor log {word} {i}", tags=[tag], collection=collection,
                   filename=f"log-{token}-{i}.txt")
        for i in range(5)
    ]
    make_asset(title=f"Harbor log {word} no-tag", collection=collection,
               filename=f"plain-{token}.txt")

    filters = dict(q=word, include_tags=[tag], collection_id=collection["id"])
    listing = search.search(**filters)
    assert listing["total"] == 5

    merged: list[str] = []
    for page in range(3):
        merged += [item["uuid"] for item in
                   search.search(**filters, limit=2, offset=page * 2)["items"]]

    response = export_assets(_request(), q=word, include_tag=[tag],
                             collection_id=collection["id"], user=admin_user)
    records = _records(response)

    assert records[0] == CSV_HEADER
    data = records[1:]
    assert len(data) == listing["total"] == 5
    assert [record[0] for record in data] == merged
    assert {record[0] for record in data} == {asset["uuid"] for asset in created}


def test_export_keeps_the_list_order(admin_user, make_asset):
    """Same conditions, same ORDER BY: every sort exports like it lists.

    All four rows share one created_at, so the order can only come out right
    through the id tie-break — the same guarantee the paging tests rest on.
    """
    token = uuid.uuid4().hex
    stamp = "2026-03-03T00:00:00Z"
    for i in range(4):
        make_asset(title=f"Ordered export {token} {i}", created_at=stamp)

    for sort in ("newest", "oldest", "name"):
        listing = search.search(q=token, sort=sort)
        assert listing["total"] == 4
        exported = _exported_uuids(export_assets(_request(), q=token, sort=sort, user=admin_user))
        assert exported == [item["uuid"] for item in listing["items"]], f"sort={sort}"


def test_export_round_trips_commas_quotes_newlines_and_chinese(admin_user, make_asset):
    """A field may legally contain the separator, the quote and the line break.

    Only ``csv.writer`` quoting survives this: the assertions read the file back
    with ``csv.reader``, so a hand-joined line would come back as extra columns
    or as a shifted row rather than as the original string.
    """
    token = uuid.uuid4().hex
    title = f'Harbor "night", phase 1\nsecond line {token}'
    description = "港口, 引号\"与\n换行"
    tag = f"中文标签{token}"
    filename = f"dump, {token}.txt"
    created = make_asset(title=title, description=description, tags=[tag], filename=filename)

    response = export_assets(_request(), q=token, user=admin_user)
    body = _body(response)
    records = _parse_csv(body)

    assert len(records) == 2
    row = records[1]
    assert row[0] == created["uuid"]
    assert row[1] == title
    assert row[2] == description
    assert row[3] == filename
    assert row[5] == tag
    # The quote is doubled and the embedded newline stays inside one record.
    assert '""' in body
    assert "港口" in body


def test_export_declares_bom_header_and_attachment_filename(admin_user):
    """First bytes, header row, media type and a pure-ASCII filename."""
    response = export_assets(_request(), q=f"nothing-{uuid.uuid4().hex}", user=admin_user)

    assert response.status_code == 200
    assert response.media_type == "text/csv; charset=utf-8"
    disposition = response.headers["content-disposition"]
    assert re.fullmatch(r'attachment; filename="keepstack-export-\d{8}-\d{6}\.csv"', disposition)

    body = _body(response)
    assert body.encode("utf-8")[:3] == b"\xef\xbb\xbf"
    assert body.startswith("\ufeff" + ",".join(CSV_HEADER) + "\r\n")


def test_export_with_no_matches_is_a_header_only_file(admin_user):
    """Zero results still produce a valid, parseable file — one header row."""
    token = uuid.uuid4().hex
    assert search.search(q=token)["total"] == 0

    records = _records(export_assets(_request(), q=token, user=admin_user))

    assert records == [CSV_HEADER]


# --- route contract -------------------------------------------------------


def test_export_route_is_authenticated_ordered_and_unpaged():
    """Three structural guarantees a direct call cannot express.

    The path is registered before ``/api/assets/{uuid}`` (Starlette matches in
    registration order), the handler is guarded by ``require_user`` (the HTTP
    case below proves the resulting 401), and it declares neither ``limit`` nor
    ``offset`` — "the export ignores the page" is then visible in the signature
    rather than hidden in a default.
    """
    paths = [getattr(route, "path", None) for route in app_module.app.routes]
    assert paths.index("/api/assets/export") < paths.index("/api/assets/{uuid}")

    route = app_module.app.routes[paths.index("/api/assets/export")]
    assert require_user in [dependency.call for dependency in route.dependant.dependencies]

    names = {param.name for param in route.dependant.query_params}
    assert {"q", "media_type", "tag", "include_tag", "exclude_tag",
            "collection_id", "sort"} <= names
    assert not {"limit", "offset", "status", "mode"} & names


def test_export_writes_one_audit_entry_with_the_row_count(admin_user, make_asset):
    """A download is data leaving the building, so it is audited."""
    token = uuid.uuid4().hex
    for i in range(2):
        make_asset(title=f"Audited export {token} {i}")

    conn = get_conn()
    before = conn.execute("SELECT COALESCE(MAX(id), 0) m FROM audit_log").fetchone()["m"]

    assert len(_records(export_assets(_request(), q=token, user=admin_user))) == 3

    entries = [(row["action"], row["username"], row["detail"], row["ip"]) for row in
               conn.execute("SELECT action, username, detail, ip FROM audit_log "
                            "WHERE id > ? ORDER BY id", (before,))]
    assert entries == [("asset.export", "admin", "2 rows", "203.0.113.7")]


def test_export_still_completes_when_the_audit_write_fails(admin_user, make_asset, monkeypatch):
    """A broken audit table must not turn a finished download into an error."""
    token = uuid.uuid4().hex
    created = make_asset(title=f"Degraded export {token}")

    def _boom(*args, **kwargs):
        raise RuntimeError("audit database unavailable")

    monkeypatch.setattr(app_module, "log", _boom)
    records = _records(export_assets(_request(), q=token, user=admin_user))

    assert len(records) == 2
    assert records[1][0] == created["uuid"]


# --- HTTP layer -----------------------------------------------------------
# 401 and path matching only exist inside the framework. httpx is a dev extra
# (CI installs requirements + pytest), so this is skipped where it cannot run.


def test_api_export_over_http(admin_user, make_asset, make_collection):
    pytest.importorskip("httpx", reason="TestClient needs httpx, a dev extra")
    from fastapi.testclient import TestClient

    token = uuid.uuid4().hex
    tag = f"http-{token}"
    forbidden = f"http-forbidden-{token}"
    collection = make_collection(f"Http {token}")
    kept = make_asset(title=f"Harbor http {token}", tags=[tag], collection=collection)
    # Each row below fails exactly one condition, so a filter dropped on the way
    # through the query string shows up as an extra row in the file.
    make_asset(title=f"Harbor http {token} untagged", collection=collection)
    make_asset(title=f"Harbor http {token} excluded", tags=[tag, forbidden], collection=collection)
    retired = make_asset(title=f"Harbor http {token} retired", tags=[tag], collection=collection,
                         status="inactive")

    client = TestClient(app_module.app)
    # The client owns a worker thread with its own SQLite connection; left open,
    # that connection keeps the database file locked and the session-scoped
    # cleanup cannot remove the temp dir on Windows.
    try:
        assert client.get("/api/assets/export").status_code == 401

        login = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['token']}"}

        # 200 rather than 404 also proves "export" is not read as a uuid, and the
        # status parameter is ignored: a client cannot widen the export to
        # retired rows.
        response = client.get("/api/assets/export", headers=headers, params=[
            ("q", token),
            ("include_tag", tag),
            ("exclude_tag", forbidden),
            ("collection_id", str(collection["id"])),
            ("status", "inactive"),
        ])

        assert response.status_code == 200
        assert response.headers["content-type"] == "text/csv; charset=utf-8"
        assert response.headers["content-disposition"].startswith("attachment; filename=")

        body = response.content.decode("utf-8")
        assert body.startswith("\ufeff")
        records = list(csv.reader(io.StringIO(body[1:])))
        assert records[0] == CSV_HEADER
        assert [record[0] for record in records[1:]] == [kept["uuid"]]
        assert retired["uuid"] not in body

        # limit/offset are not parameters the export declares, so a client that
        # sends them gets the whole match set anyway — "not limited to the
        # current page" holds over real HTTP and not just in the signature.
        total = client.get("/api/assets", headers=headers, params={"limit": 1}).json()["total"]
        unpaged = client.get("/api/assets/export", headers=headers,
                             params={"limit": 1, "offset": 1})
        unpaged_rows = list(csv.reader(io.StringIO(unpaged.content.decode("utf-8")[1:])))
        assert total > 1
        assert len(unpaged_rows) - 1 == total
    finally:
        client.close()
