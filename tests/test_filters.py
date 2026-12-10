"""Query-layer tests for composite filtering, sorting and paging.

Covers the parameter-binding defect fixed in the builder ticket: before it, any
query carrying ``tag`` or ``collection_id`` returned zero rows, alone or
combined. It also covers the sorting/paging ticket: the requested sort wins
even when there is a keyword, equal sort keys are tie-broken by id, recoverable
paging values are clamped, and a keyword that sanitises to nothing is not a
filter. Finally it covers the projection ticket: every card reports its own
``description`` and ``tags`` without changing the match set or the page size.

The assertions deliberately look only at the returned uuid set, its order and
``total`` — the contract is "which assets match, in which order", not how the
SQL is assembled.

Each case tags its rows with a unique token, so rows created by other suites
can neither satisfy nor break a filter. Keyword tests use a second token that
appears only in titles: tag names are indexed by FTS too, so reusing one token
for both would make the keyword match through the tag column.
"""
from __future__ import annotations

import uuid

import pytest

from keepstack import search
from keepstack.db import get_conn, init_db as _init_db


def _uuids(result: dict) -> set[str]:
    return {item["uuid"] for item in result["items"]}


def _order(result: dict) -> list[str]:
    return [item["uuid"] for item in result["items"]]


def test_tag_filter_alone(make_asset):
    token = uuid.uuid4().hex
    tag = f"tag-only-{token}"
    hit = make_asset(title=f"Tagged asset {token}", tags=[tag])
    other = make_asset(title=f"Untagged asset {token}", tags=[f"other-{token}"])

    result = search.search(tag=tag)

    assert _uuids(result) == {hit["uuid"]}
    assert result["total"] == 1
    assert other["uuid"] not in _uuids(result)


def test_tag_filter_with_keyword(make_asset):
    token = uuid.uuid4().hex
    word = uuid.uuid4().hex
    tag = f"tag-keyword-{token}"
    hit = make_asset(title=f"Approved brief {word}", tags=[tag])
    keyword_only = make_asset(title=f"Unapproved brief {word}", tags=[f"other-{token}"])

    # The keyword alone matches both rows; the tag must narrow it to one.
    assert search.search(q=word)["total"] == 2

    result = search.search(q=word, tag=tag)

    assert _uuids(result) == {hit["uuid"]}
    assert result["total"] == 1
    assert keyword_only["uuid"] not in _uuids(result)


def test_tag_filter_with_collection(make_asset, make_collection):
    token = uuid.uuid4().hex
    tag = f"tag-collection-{token}"
    other_tag = f"other-{token}"
    collection = make_collection(f"Collection {token}")

    in_both = make_asset(title=f"Asset {token} in-both", tags=[tag], collection=collection)
    tag_only = make_asset(title=f"Asset {token} tag-only", tags=[tag])
    collection_only = make_asset(title=f"Asset {token} collection-only", tags=[other_tag],
                                 collection=collection)

    result = search.search(tag=tag, collection_id=collection["id"])

    assert _uuids(result) == {in_both["uuid"]}
    assert result["total"] == 1
    assert tag_only["uuid"] not in _uuids(result)
    assert collection_only["uuid"] not in _uuids(result)


def test_tag_keyword_and_collection_all_apply(make_asset, make_collection):
    token = uuid.uuid4().hex
    word = uuid.uuid4().hex
    tag = f"tag-both-{token}"
    other_tag = f"other-{token}"
    collection = make_collection(f"Collection {token}")
    elsewhere = make_collection(f"Elsewhere {token}")

    hit = make_asset(title=f"Harbor {word}", tags=[tag], collection=collection)
    no_collection = make_asset(title=f"Harbor {word}", tags=[tag], collection=elsewhere)
    no_tag = make_asset(title=f"Harbor {word}", tags=[other_tag], collection=collection)
    # These two carry tag and collection but must fail the keyword condition,
    # so their titles deliberately avoid the keyword.
    no_keyword = make_asset(title="Dry dock inventory", tags=[tag], collection=collection)
    nothing = make_asset(title="Dry dock inventory", tags=[other_tag], collection=elsewhere)

    result = search.search(q=word, tag=tag, collection_id=collection["id"])

    assert _uuids(result) == {hit["uuid"]}
    assert result["total"] == 1
    for miss in (no_collection, no_tag, no_keyword, nothing):
        assert miss["uuid"] not in _uuids(result)


def test_total_is_independent_of_paging(make_asset):
    token = uuid.uuid4().hex
    tag = f"tag-paging-{token}"
    created = [make_asset(title=f"Paged asset {token} {i}", tags=[tag]) for i in range(3)]

    unpaged = search.search(tag=tag)
    first_page = search.search(tag=tag, limit=1)
    beyond = search.search(tag=tag, limit=2, offset=3)

    assert unpaged["total"] == 3
    assert {item["uuid"] for item in unpaged["items"]} == {a["uuid"] for a in created}
    # total counts the whole match set, not the rows the page happened to return.
    assert first_page["total"] == 3
    assert len(first_page["items"]) == 1
    assert beyond["total"] == 3
    assert beyond["items"] == []


def test_unknown_tag_returns_empty_result():
    result = search.search(tag=f"missing-{uuid.uuid4().hex}")

    assert result["total"] == 0
    assert result["items"] == []


def test_keyword_obeys_requested_sort_not_relevance(make_asset):
    """A keyword query must sort the way the user asked, not by bm25.

    The row with the most keyword occurrences is also the *oldest* one, so a
    relevance ranking and ``sort=newest`` disagree — the order below can only
    come out right if the requested sort is what reached ORDER BY. All three
    rows share one created_at, so the id tie-break is what makes the order
    defined at all.
    """
    token = uuid.uuid4().hex
    stamp = "2026-01-01T00:00:00Z"
    first = make_asset(title=f"harbor harbor harbor alpha {token}", created_at=stamp)
    second = make_asset(title=f"harbor harbor bravo {token}", created_at=stamp)
    third = make_asset(title=f"harbor charlie {token}", created_at=stamp)

    newest = search.search(q=f"harbor {token}", sort="newest")
    oldest = search.search(q=f"harbor {token}", sort="oldest")

    assert newest["total"] == 3
    assert _order(newest) == [third["uuid"], second["uuid"], first["uuid"]]
    # Ascending and descending are mirror images, which is only true when both
    # directions share the same tie-break.
    assert _order(oldest) == [first["uuid"], second["uuid"], third["uuid"]]
    assert _order(oldest) == list(reversed(_order(newest)))

    # An unknown sort is not an error: it falls back to the default order.
    assert _order(search.search(q=f"harbor {token}", sort="bogus")) == _order(newest)


def test_same_second_rows_stitch_across_pages(make_asset):
    """Rows with identical sort keys must not repeat or vanish between pages.

    All three rows share the created_at, the title and the payload size, so
    every whitelisted sort is a full tie on its primary key — ``name`` included,
    which is why the titles are identical rather than merely prefixed. Without
    an id tie-break SQLite is free to return a different order per query, which
    shows up as a duplicated or missing row once the pages are concatenated.
    """
    token = uuid.uuid4().hex
    stamp = "2026-02-02T03:04:05Z"
    created = [make_asset(title=f"Boundary asset {token}", created_at=stamp) for _ in range(3)]

    for sort in ("newest", "oldest", "name", "largest"):
        full = search.search(q=token, sort=sort)
        merged: list[str] = []
        for page in range(4):
            merged += _order(search.search(q=token, sort=sort, limit=1, offset=page))

        assert full["total"] == 3
        assert len(merged) == 3, f"{sort}: pages returned {len(merged)} rows for 3 assets"
        assert len(set(merged)) == 3, f"{sort}: a row repeated across pages"
        assert set(merged) == {a["uuid"] for a in created}
        assert merged == _order(full), f"{sort}: paging order disagrees with the full page"


def test_paging_lower_bounds_are_clamped(make_asset):
    """limit<1 and offset<0 are recoverable input, so they are corrected, not
    rejected: SQLite would otherwise read a negative offset as 0 and a zero
    limit as an empty page."""
    token = uuid.uuid4().hex
    for i in range(3):
        make_asset(title=f"Clamped asset {token} {i}")

    full = search.search(q=token)
    assert full["total"] == 3

    for bad_limit in (0, -5):
        isolated = search.search(q=token, limit=bad_limit)
        assert len(isolated["items"]) == 1, f"limit={bad_limit} must clamp to 1"
        assert isolated["items"][0]["uuid"] == full["items"][0]["uuid"]

    first_page = search.search(q=token, limit=2)
    for bad_offset in (-1, -500):
        clamped = search.search(q=token, limit=2, offset=bad_offset)
        assert _order(clamped) == _order(first_page)
        assert clamped["total"] == 3


def test_symbol_only_keyword_is_not_a_filter(make_asset):
    """``_fts_query`` strips every character of "!!!", and ``MATCH ''`` is an
    FTS5 syntax error. An empty condition must behave like blank input instead
    of raising."""
    make_asset(title=f"Symbol query bystander {uuid.uuid4().hex}")

    unfiltered = search.search()
    for q in ("!!!", "   ", "-_/"):
        result = search.search(q=q)
        assert result["total"] == unfiltered["total"], f"q={q!r} narrowed the result set"
        assert _order(result) == _order(unfiltered)


def test_keyword_pagination_binds_limit_and_offset(make_asset):
    """Equal scores keep the sequence stable, so pages must join up exactly.

    This is the case that catches a misplaced LIMIT/OFFSET: they are the last
    two placeholders after the filter values of a keyword query.
    """
    token = uuid.uuid4().hex
    for i in range(3):
        make_asset(title=f"Paged keyword {token} {i}")

    full = search.search(q=token)
    pages = [search.search(q=token, limit=1, offset=i) for i in range(3)]

    assert full["total"] == 3
    assert all(page["total"] == 3 for page in pages)
    assert [len(page["items"]) for page in pages] == [1, 1, 1]
    assert [page["items"][0]["uuid"] for page in pages] == [item["uuid"] for item in full["items"]]
    assert search.search(q=token, limit=2, offset=3)["items"] == []


def test_media_type_filter_combines_with_keyword(make_asset):
    """build_query is the contract the export endpoint will reuse, so every
    condition in it needs at least one case."""
    token = uuid.uuid4().hex
    word = uuid.uuid4().hex
    video = make_asset(title=f"Harbor reel {word}", filename=f"reel-{token}.mp4")
    document = make_asset(title=f"Harbor brief {word}", filename=f"brief-{token}.txt")
    assert video["media_type"] == "video" and document["media_type"] == "document"

    videos = search.search(q=word, media_type="video")
    documents = search.search(q=word, media_type="document")

    assert _uuids(videos) == {video["uuid"]}
    assert _uuids(documents) == {document["uuid"]}
    assert videos["total"] == 1 and documents["total"] == 1


def test_multi_condition_paging_matches_unpaged(make_asset, make_collection):
    """Every condition at once, then sliced: the shape that broke before.

    status, MATCH, media_type, the tag EXISTS and the collection EXISTS bind
    five values ahead of LIMIT/OFFSET, and a query is only correct if that order
    survives the page boundaries too. Five matching rows over three pages also
    exercises an unpaged total against a partial last page.
    """
    token = uuid.uuid4().hex
    word = uuid.uuid4().hex
    tag = f"tag-multi-{token}"
    collection = make_collection(f"Collection {token}")

    created = [
        make_asset(title=f"Harbor log {word} {i}", tags=[tag], collection=collection,
                   filename=f"log-{token}-{i}.txt")
        for i in range(5)
    ]
    # Each noise row fails exactly one condition, so a dropped or shifted
    # placeholder shows up as a wrong row count rather than a silent difference.
    make_asset(title=f"Harbor log {word} no-tag", collection=collection,
               filename=f"plain-{token}.txt")
    make_asset(title=f"Harbor log {word} no-collection", tags=[tag],
               filename=f"loose-{token}.txt")
    make_asset(title=f"Harbor log {word} video", tags=[tag], collection=collection,
               filename=f"clip-{token}.mp4")

    filters = dict(q=word, media_type="document", tag=tag, collection_id=collection["id"])
    full = search.search(**filters)
    assert full["total"] == 5
    assert _uuids(full) == {a["uuid"] for a in created}

    merged: list[str] = []
    sizes: list[int] = []
    for page in range(3):
        paged = search.search(**filters, limit=2, offset=page * 2)
        assert paged["total"] == 5, "total must describe the match set, not the page"
        merged += _order(paged)
        sizes.append(len(paged["items"]))

    assert sizes == [2, 2, 1]
    assert len(set(merged)) == 5, "a row repeated across pages"
    assert merged == _order(full), "paged order disagrees with the unpaged order"


def test_inactive_assets_are_never_returned(make_asset, make_collection):
    token = uuid.uuid4().hex
    word = uuid.uuid4().hex
    tag = f"tag-inactive-{token}"
    collection = make_collection(f"Collection {token}")
    active = make_asset(title=f"Harbor {word}", tags=[tag], collection=collection)
    inactive = make_asset(title=f"Harbor {word}", tags=[tag], collection=collection,
                          status="inactive")

    for result in (
        search.search(),
        search.search(q=word),
        search.search(tag=tag),
        search.search(collection_id=collection["id"]),
        search.search(q=word, tag=tag, collection_id=collection["id"]),
    ):
        assert inactive["uuid"] not in _uuids(result)
    assert _uuids(search.search(q=word, tag=tag, collection_id=collection["id"])) == {active["uuid"]}


def test_asset_tags_index_is_created_idempotently(init_db):
    """The tag index must exist after setup and survive repeated init_db()."""
    conn = get_conn()

    def _tag_indexes() -> set[str]:
        return {row["name"] for row in conn.execute("PRAGMA index_list(asset_tags)")}

    before = _tag_indexes()
    _init_db()
    _init_db()

    assert "idx_asset_tags_tag" in before
    assert _tag_indexes() == before


# --- include / exclude tags ------------------------------------------------
# Two lists, two meanings: every include tag must be present, and no exclude tag
# may be. Each case owns uniquely named tags, so rows from other suites can
# neither satisfy the filter nor be counted by it.


def test_include_tags_require_every_tag(make_asset):
    """Two include tags are an AND, not an OR: only the row holding both."""
    token = uuid.uuid4().hex
    approved = f"approved-{token}"
    campaign = f"campaign-{token}"
    other = f"other-{token}"

    both = make_asset(title=f"Approved campaign brief {token}", tags=[approved, campaign])
    make_asset(title=f"Approved only brief {token}", tags=[approved, other])
    make_asset(title=f"Campaign only brief {token}", tags=[campaign, other])

    result = search.search(include_tags=[approved, campaign])

    assert _uuids(result) == {both["uuid"]}
    assert result["total"] == 1


def test_exclude_tag_drops_every_asset_holding_it(make_asset):
    """One exclude tag removes a row whatever else it carries."""
    token = uuid.uuid4().hex
    marked = f"marked-{token}"
    internal = f"internal-{token}"
    internalised = f"internalised-{token}"

    kept = make_asset(title=f"Public asset {token}", tags=[marked, f"public-{token}"])
    dropped = make_asset(title=f"Internal asset {token}", tags=[marked, internal])
    # The near-miss tag must not be caught by ``internal``: exclusion matches
    # the full name, so this row stays.
    near_miss = make_asset(title=f"Internalised asset {token}", tags=[marked, internalised])

    result = search.search(include_tags=[marked], exclude_tags=[internal])

    assert _uuids(result) == {kept["uuid"], near_miss["uuid"]}
    assert result["total"] == 2
    assert dropped["uuid"] not in _uuids(result)


def test_repeated_include_tag_changes_nothing(make_asset):
    """Sending the same tag twice must not narrow the result a second time."""
    token = uuid.uuid4().hex
    tag = f"once-{token}"

    hit = make_asset(title=f"Tagged once {token}", tags=[tag])
    make_asset(title=f"Untagged {token}", tags=[f"other-{token}"])

    single = search.search(include_tags=[tag])
    repeated = search.search(include_tags=[tag, tag, tag])

    assert _uuids(repeated) == {hit["uuid"]}
    assert repeated["total"] == single["total"] == 1
    assert _order(repeated) == _order(single)


def test_tag_names_ignore_case_and_padding(make_asset):
    """Tags are stored lowercased, so a shouty or padded name is the same tag."""
    token = uuid.uuid4().hex
    tag = f"approved-{token}"
    other = f"other-{token}"

    tagged = make_asset(title=f"Case asset {token}", tags=[tag])
    bystander = make_asset(title=f"Case bystander {token}", tags=[other])
    both = make_asset(title=f"Case both {token}", tags=[tag, other])

    lower = search.search(include_tags=[tag])
    padded = search.search(include_tags=[f"  {tag.upper()}  "])
    excluded = search.search(include_tags=[other], exclude_tags=[f" {tag.upper()} "])

    assert _uuids(lower) == {tagged["uuid"], both["uuid"]}
    assert _order(padded) == _order(lower)
    assert lower["total"] == padded["total"] == 2
    # Both sides normalise the same way: from the rows carrying ``other``, the
    # one that also carries ``approved`` is dropped.
    assert _uuids(excluded) == {bystander["uuid"]}
    assert excluded["total"] == 1


def test_tag_in_both_include_and_exclude_matches_nothing(make_asset):
    """A required tag that is also forbidden admits no row — 0, not an error."""
    token = uuid.uuid4().hex
    tag = f"contradiction-{token}"
    row = make_asset(title=f"Contradictory asset {token}", tags=[tag])

    # The row exists and the tag alone does select it, so the empty answer
    # below comes from the contradictory pair, not from missing data.
    assert _uuids(search.search(include_tags=[tag])) == {row["uuid"]}

    for include, exclude in (
        ([tag], [tag]),
        ([tag, f"other-{token}"], [tag.upper()]),
    ):
        result = search.search(include_tags=include, exclude_tags=exclude)
        assert result["total"] == 0, f"include={include} exclude={exclude}"
        assert result["items"] == []


def test_legacy_tag_parameter_is_an_include_alias(make_asset):
    """``tag`` and ``include_tag`` must be the same filter, and merge as one set.

    merging matters: a client sending both must get the intersection of the two
    conditions, not a union, and the alias must not be counted twice.
    """
    token = uuid.uuid4().hex
    tag = f"alias-{token}"
    second = f"alias-second-{token}"

    only_first = make_asset(title=f"Alias first {token}", tags=[tag])
    both = make_asset(title=f"Alias both {token}", tags=[tag, second])

    alias = search.search(tag=tag)
    modern = search.search(include_tags=[tag])

    assert _uuids(alias) == {only_first["uuid"], both["uuid"]}
    assert _order(alias) == _order(modern)
    assert alias["total"] == modern["total"] == 2

    # Alias and repeated parameter are merged into one include set.
    assert _uuids(search.search(tag=tag, include_tags=[second])) == {both["uuid"]}
    # Repeating the alias value through both inputs is still one condition.
    assert _uuids(search.search(tag=tag, include_tags=[tag])) == _uuids(alias)


# --- result cards ----------------------------------------------------------
# Two fields were added to every card: ``description`` and ``tags``. Both are
# additive — the match set, its order and ``total`` must not move because a
# field appeared — and the tags for a page must cost one query, not one per row.


def test_card_carries_description_and_sorted_tags(make_asset):
    """Tags come back for the asset, sorted by name rather than by write order."""
    token = uuid.uuid4().hex
    later = f"zulu-{token}"
    earlier = f"alpha-{token}"
    created = make_asset(title=f"Projected asset {token}", description="Harbor brief summary",
                         tags=[later, earlier])

    result = search.search(q=token)
    card = next(item for item in result["items"] if item["uuid"] == created["uuid"])

    assert card["description"] == "Harbor brief summary"
    # Written zulu-first, so this only holds if the names are ordered by name.
    assert card["tags"] == [earlier, later]


def test_card_without_tags_reports_empty_list(make_asset):
    """An untagged asset answers ``[]`` and a missing description answers None.

    The key is present even when there is nothing to report, so a client never
    has to distinguish "no tags" from "field absent".
    """
    token = uuid.uuid4().hex
    created = make_asset(title=f"Bare asset {token}")

    result = search.search(q=token)
    card = next(item for item in result["items"] if item["uuid"] == created["uuid"])

    assert card["description"] is None
    assert card["tags"] == []


def test_card_fields_do_not_change_total_or_page_size(make_asset):
    """Adding fields must not add rows: the page still holds exactly its slice.

    A tag join on the main query would multiply rows per tag and show up here
    as an oversized page or an inflated ``total``.
    """
    token = uuid.uuid4().hex
    tag = f"bulk-{token}"
    for i in range(3):
        make_asset(title=f"Bulk asset {token} {i}", description=f"row {i}", tags=[tag])

    full = search.search(q=token)
    pages = [search.search(q=token, limit=2, offset=n) for n in (0, 2)]

    assert full["total"] == 3
    assert len(full["items"]) == 3
    assert [page["total"] for page in pages] == [3, 3]
    assert [len(page["items"]) for page in pages] == [2, 1]
    # Rows still join up exactly, and each one now carries the tag.
    assert [i["uuid"] for p in pages for i in p["items"]] == [i["uuid"] for i in full["items"]]
    assert all(item["tags"] == [tag] for item in full["items"])


def test_page_tags_are_one_query_whatever_the_page_size(make_asset, monkeypatch):
    """Five rows and one row cost the same number of statements.

    A per-row lookup would scale with the page size. Recording every statement
    the query layer issues is the only way to see that from the outside; the
    assertion is a comparison between two page sizes, not a fixed count, so it
    does not encode how many statements a search happens to need.
    """

    class _Recorder:
        def __init__(self, conn):
            self._conn = conn
            self.statements: list[str] = []

        def execute(self, sql, *args, **kwargs):
            self.statements.append(sql)
            return self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    token = uuid.uuid4().hex
    tag = f"batch-{token}"
    for i in range(5):
        make_asset(title=f"Batch asset {token} {i}", tags=[tag])

    recorder = _Recorder(search.get_conn())
    monkeypatch.setattr(search, "get_conn", lambda: recorder)

    narrow = search.search(q=token, limit=1)
    one_row = list(recorder.statements)
    recorder.statements.clear()
    wide = search.search(q=token, limit=5)
    five_rows = list(recorder.statements)

    assert len(narrow["items"]) == 1 and len(wide["items"]) == 5
    assert len(five_rows) == len(one_row), "the page size changed the query count"
    # Exactly one statement resolves the page's tags; the facet aggregate also
    # mentions asset_tags, so the id-set lookup is the one to count.
    assert len([sql for sql in five_rows if "asset_tags" in sql and " IN (" in sql]) == 1


# --- route layer -----------------------------------------------------------
# The 200-row ceiling is enforced by the route's Query(le=200), i.e. inside the
# framework, so it is the one boundary search() cannot demonstrate. httpx is a
# dev extra (CI installs requirements + pytest only), hence importorskip: the
# case is skipped where it cannot run and proves the status codes everywhere
# else.


def test_api_rejects_oversized_limit_and_clamps_recoverable_paging(admin_user, make_asset):
    pytest.importorskip("httpx", reason="TestClient needs httpx, a dev extra")
    from fastapi.testclient import TestClient

    from keepstack.app import app

    token = uuid.uuid4().hex
    for i in range(3):
        make_asset(title=f"Route paging asset {token} {i}")

    client = TestClient(app)
    # The client owns a worker thread that opens its own thread-local SQLite
    # connection; left open, that connection keeps the database file locked and
    # the session-scoped cleanup cannot remove the temp dir on Windows.
    try:
        login = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['token']}"}

        # Unchanged from before this ticket: oversize and non-numeric limits are
        # framework validation errors, not a silent clamp to 200.
        oversized = client.get("/api/assets", params={"limit": 9999}, headers=headers)
        non_numeric = client.get("/api/assets", params={"limit": "abc"}, headers=headers)
        assert oversized.status_code == 422
        assert non_numeric.status_code == 422

        # Recoverable values are corrected and answer 200.
        clamped = client.get("/api/assets", params={"limit": 0, "offset": -1}, headers=headers)
        first_page = client.get("/api/assets", params={"limit": 1}, headers=headers)
        assert clamped.status_code == 200
        assert len(clamped.json()["items"]) == 1
        assert clamped.json()["items"][0]["uuid"] == first_page.json()["items"][0]["uuid"]

        # A keyword that sanitises to nothing must reach 200, not 500.
        symbols = client.get("/api/assets", params={"q": "!!!"}, headers=headers)
        assert symbols.status_code == 200
        assert symbols.json()["total"] == client.get("/api/assets", headers=headers).json()["total"]
    finally:
        client.close()


def test_api_binds_repeated_tag_parameters(admin_user, make_asset, make_collection):
    """The query-layer cases call search() directly, so they never exercise the
    HTTP parameter shape. Here the ticket's four-condition scenario travels as
    repeated ``include_tag``/``exclude_tag`` query parameters, which is the only
    way a browser can send several values without inventing a separator.
    """
    pytest.importorskip("httpx", reason="TestClient needs httpx, a dev extra")
    from fastapi.testclient import TestClient

    from keepstack.app import app

    token = uuid.uuid4().hex
    word = uuid.uuid4().hex
    approved = f"approved-{token}"
    campaign = f"campaign-{token}"
    internal = f"internal-{token}"
    collection = make_collection(f"Collection {token}")

    target = make_asset(title=f"Harbor brief {word}", tags=[approved, campaign],
                        collection=collection)
    # Fails one condition each: the excluded tag, and the missing second tag.
    make_asset(title=f"Harbor brief {word}", tags=[approved, campaign, internal],
               collection=collection)
    make_asset(title=f"Harbor brief {word}", tags=[approved], collection=collection)

    client = TestClient(app)
    try:
        login = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['token']}"}

        combined = client.get("/api/assets", headers=headers, params=[
            ("q", word),
            ("collection_id", str(collection["id"])),
            ("include_tag", approved),
            ("include_tag", campaign),
            ("exclude_tag", internal),
        ])
        assert combined.status_code == 200
        assert [item["uuid"] for item in combined.json()["items"]] == [target["uuid"]]
        assert combined.json()["total"] == 1

        # The legacy alias answers exactly like the repeated parameter.
        alias = client.get("/api/assets", params={"q": word, "tag": approved}, headers=headers)
        modern = client.get("/api/assets", params=[("q", word), ("include_tag", approved)],
                            headers=headers)
        assert alias.status_code == modern.status_code == 200
        assert alias.json()["items"] == modern.json()["items"]
        # All three keyword hits carry ``approved``; none carry ``internal``.
        assert alias.json()["total"] == modern.json()["total"] == 3

        # A tag required and forbidden at once is an empty 200, not an error.
        contradiction = client.get("/api/assets", headers=headers, params=[
            ("include_tag", approved), ("exclude_tag", approved),
        ])
        assert contradiction.status_code == 200
        assert contradiction.json()["total"] == 0
        assert contradiction.json()["items"] == []
    finally:
        client.close()
