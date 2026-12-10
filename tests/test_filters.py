"""Query-layer tests for composite filtering.

Covers the parameter-binding defect fixed here: before this ticket any query
carrying ``tag`` or ``collection_id`` returned zero rows, alone or combined.
The assertions deliberately look only at the returned uuid set and ``total`` —
the contract is "which assets match", not how the SQL is assembled.

Each case tags its rows with a unique token, so rows created by other suites
can neither satisfy nor break a filter. Keyword tests use a second token that
appears only in titles: tag names are indexed by FTS too, so reusing one token
for both would make the keyword match through the tag column.
"""
from __future__ import annotations

import sqlite3
import uuid

import pytest

from keepstack import search
from keepstack.db import get_conn, init_db as _init_db


def _uuids(result: dict) -> set[str]:
    return {item["uuid"] for item in result["items"]}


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


def test_keyword_ranking_stays_relevance_ordered(make_asset):
    """Ranking must still be bm25, not insertion/PK order.

    The rank is computed where the FTS MATCH applies; a rewrite that leaves it
    out silently falls back to whatever order the scan produced, which is
    exactly the kind of regression no other case here would catch.
    """
    token = uuid.uuid4().hex
    # Same length, same token, one/two/three occurrences of "harbor".
    once = make_asset(title=f"harbor alpha bravo charlie {token}")
    twice = make_asset(title=f"harbor harbor alpha charlie {token}")
    thrice = make_asset(title=f"harbor harbor harbor alpha {token}")

    result = search.search(q=f"harbor {token}")

    assert [item["uuid"] for item in result["items"]] == [
        thrice["uuid"], twice["uuid"], once["uuid"],
    ]
    assert result["total"] == 3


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


@pytest.mark.xfail(raises=sqlite3.OperationalError, strict=True,
                   reason="MATCH '' raises until the keyword sanitising ticket lands")
def test_symbol_only_keyword_still_errors(make_asset):
    """Pins today's behaviour so the follow-up ticket cannot miss it.

    ``_fts_query("!!!")`` yields an empty query string and FTS5 rejects
    ``MATCH ''``. Turning that into "no keyword" belongs to the sorting
    ticket; when it does, this case starts failing loudly and gets replaced by
    its real assertion.
    """
    make_asset(title=f"Symbol query bystander {uuid.uuid4().hex}")

    search.search(q="!!!")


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
