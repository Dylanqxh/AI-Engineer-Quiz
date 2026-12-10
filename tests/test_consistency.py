"""Edit-consistency tests: an edit through the existing entry points must show up
in the *next* query and in the *next* export.

README asks for automated coverage of "修改后的查询结果", and SPEC §3-F4 phrases
the same thing as "改标题 → 新关键词命中、旧关键词不再命中；加标签 → 包含筛选命中；
删标签 → 不再命中；三者在导出里同样体现". Nothing pinned that behaviour before: the
write paths already call ``reindex_fts``, so the tests below do not change
production code — they lock the contract down so a later refactor that drops a
reindex call fails here instead of silently answering from a stale index.

Like ``test_api.py`` these call the route functions directly with an explicit
``user`` (SPEC §5.2): FastAPI's dependency injection only runs inside the
framework, and CI installs ``requirements.txt + pytest`` without httpx, so a
``TestClient`` case would be skipped exactly where the guarantee matters most.
The export side is read through the same helpers ``test_api.py`` uses, so both
suites agree on what "the file contains" means.

Every case uses its own token, and keyword tokens are kept separate from tag
names: tag names are indexed by FTS too, so reusing one token for both would let
a keyword match through the tags column and hide a stale title or description.
"""
from __future__ import annotations

import uuid

from keepstack import search
from keepstack.app import add_tag, export_assets, remove_tag, update_asset

from tests.test_api import _exported_uuids, _records, _request


def _edit(uuid_, body, admin_user):
    """PATCH one asset through the real route, as a signed-in contributor would."""
    return update_asset(uuid_, _request(), body, user=admin_user)


def test_editing_the_title_changes_the_next_query_and_export(admin_user, make_asset):
    """New keyword hits, the old one stops hitting, and the file says so too.

    The old keyword is asserted to be gone, not merely that the new one works:
    an index that was never rebuilt would still answer the old keyword, which is
    the failure this test exists to catch.
    """
    token = uuid.uuid4().hex
    old_word = f"oldword{token}"
    new_word = f"newword{token}"
    asset = make_asset(title=f"Harbor brief {old_word}")

    assert [i["uuid"] for i in search.search(q=old_word)["items"]] == [asset["uuid"]]
    assert _exported_uuids(export_assets(_request(), q=old_word, user=admin_user)) == [asset["uuid"]]

    _edit(asset["uuid"], {"title": f"Harbor brief {new_word}"}, admin_user)

    assert search.search(q=old_word)["total"] == 0
    assert search.search(q=new_word)["total"] == 1
    assert [i["uuid"] for i in search.search(q=new_word)["items"]] == [asset["uuid"]]

    assert _exported_uuids(export_assets(_request(), q=old_word, user=admin_user)) == []
    records = _records(export_assets(_request(), q=new_word, user=admin_user))
    assert len(records) == 2
    assert records[1][0] == asset["uuid"]
    assert records[1][1] == f"Harbor brief {new_word}"


def test_editing_the_description_changes_the_next_query_and_export(admin_user, make_asset):
    """The description is an FTS column and an export column; both must follow."""
    token = uuid.uuid4().hex
    old_word = f"olddesc{token}"
    new_word = f"newdesc{token}"
    asset = make_asset(title=f"Berth survey {token}", description=f"notes about {old_word}")

    assert [i["uuid"] for i in search.search(q=old_word)["items"]] == [asset["uuid"]]

    _edit(asset["uuid"], {"description": f"notes about {new_word}"}, admin_user)

    assert search.search(q=old_word)["total"] == 0
    assert [i["uuid"] for i in search.search(q=new_word)["items"]] == [asset["uuid"]]

    records = _records(export_assets(_request(), q=new_word, user=admin_user))
    assert len(records) == 2
    assert records[1][2] == f"notes about {new_word}"


def test_adding_a_tag_makes_the_include_filter_and_the_export_match(admin_user, make_asset):
    """An untagged asset joins the include filter, and the file carries the tag.

    The keyword half is what makes this more than a filter test: tag names are an
    FTS column, so a tag written without a reindex would answer the include
    filter correctly and still be invisible to a keyword search for that tag.
    The title deliberately does not carry the token, so the keyword can only
    match through the tags column.
    """
    token = uuid.uuid4().hex
    tag = f"added{token}"
    asset = make_asset(title="Tagless asset awaiting a tag")

    assert search.search(include_tags=[tag])["total"] == 0
    assert search.search(q=tag)["total"] == 0

    add_tag(asset["uuid"], _request(), {"name": tag}, user=admin_user)

    result = search.search(include_tags=[tag])
    assert result["total"] == 1
    assert [i["uuid"] for i in result["items"]] == [asset["uuid"]]
    assert result["items"][0]["tags"] == [tag]

    assert [i["uuid"] for i in search.search(q=tag)["items"]] == [asset["uuid"]]

    records = _records(export_assets(_request(), include_tag=[tag], user=admin_user))
    assert len(records) == 2
    assert records[1][0] == asset["uuid"]
    assert records[1][5] == tag


def test_removing_a_tag_stops_the_include_filter_and_the_export_matching(admin_user, make_asset):
    """The tag stops selecting the asset — and the asset is still reachable.

    Three separate guarantees, because each fails differently: the filter and
    the export read ``asset_tags`` directly, the keyword search reads the FTS
    tags column (so a removal without a reindex still answers the keyword), and
    the title keyword proves the removal did not drop the asset out of the index
    altogether.
    """
    token = uuid.uuid4().hex
    word = f"keepword{token}"
    tag = f"dropped{token}"
    asset = make_asset(title=f"Still searchable {word}", tags=[tag])

    assert search.search(include_tags=[tag])["total"] == 1
    assert [i["uuid"] for i in search.search(q=tag)["items"]] == [asset["uuid"]]

    remove_tag(asset["uuid"], tag, user=admin_user)

    assert search.search(include_tags=[tag])["total"] == 0
    assert search.search(include_tags=[tag])["items"] == []
    assert _records(export_assets(_request(), include_tag=[tag], user=admin_user))[1:] == []
    assert search.search(q=tag)["total"] == 0

    still_there = search.search(q=word)
    assert [i["uuid"] for i in still_there["items"]] == [asset["uuid"]]
    assert still_there["items"][0]["tags"] == []


def test_an_edited_asset_keeps_list_and_export_in_step(admin_user, make_asset, make_collection):
    """After an edit, the file is still exactly what the pages add up to.

    The edit narrows the match set, so this also pins the case where a stale
    index would make the export and the list disagree about the same conditions.
    """
    token = uuid.uuid4().hex
    word = f"stepword{token}"
    tag = f"step-{token}"
    collection = make_collection(f"Consistency {token}")
    edited = make_asset(title=f"Harbor {word} first", tags=[tag], collection=collection)
    make_asset(title=f"Harbor {word} second", tags=[tag], collection=collection)

    filters = dict(q=word, include_tags=[tag], collection_id=collection["id"])
    assert search.search(**filters)["total"] == 2

    _edit(edited["uuid"], {"title": f"Harbor {word} first, renamed"}, admin_user)

    listing = search.search(**filters)
    assert listing["total"] == 2

    merged: list[str] = []
    for page in range(2):
        merged += [i["uuid"] for i in search.search(**filters, limit=1, offset=page)["items"]]

    response = export_assets(_request(), q=word, include_tag=[tag],
                             collection_id=collection["id"], user=admin_user)
    records = _records(response)

    assert len(records) - 1 == listing["total"] == 2
    assert [record[0] for record in records[1:]] == merged
    titles = {record[1] for record in records[1:]}
    assert f"Harbor {word} first, renamed" in titles
