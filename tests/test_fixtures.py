"""Self-check for the shared fixtures in ``conftest.py``.

Deliberately one case: prove the factories produce rows that the existing
query layer can find. Business behaviour is covered by the dedicated suites
added in later tickets; fixture internals are not tested here.
"""
from __future__ import annotations

import uuid

from keepstack import search
from keepstack.db import get_conn


def test_make_asset_is_searchable(make_asset, make_collection):
    collection = make_collection("Fixture Collection")
    token = uuid.uuid4().hex
    asset = make_asset(
        title=f"Harbor fixture {token}",
        description="Created by the shared test fixtures.",
        created_at="2026-01-01T00:00:00Z",
        tags=["approved"],
        collection=collection,
    )

    res = search.search(q=token)

    assert res["total"] == 1
    card = res["items"][0]
    assert card["uuid"] == asset["uuid"]
    assert card["created_at"] == "2026-01-01T00:00:00Z"

    conn = get_conn()
    tag_names = {
        r["name"]
        for r in conn.execute(
            "SELECT t.name FROM tags t JOIN asset_tags at ON at.tag_id = t.id WHERE at.asset_id = ?",
            (asset["id"],),
        )
    }
    assert "approved" in tag_names
    collection_ids = {
        r["collection_id"]
        for r in conn.execute("SELECT collection_id FROM collection_assets WHERE asset_id = ?", (asset["id"],))
    }
    assert collection["id"] in collection_ids
