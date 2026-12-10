"""Search and discovery.

Three complementary modes over one catalog:

  * keyword  - FTS5 full-text across title, description, tags, metadata
  * filter   - faceted structured filters (media type, tag, status, dates)
  * semantic - embedding cosine ranking ("natural language" / more-like-this)

Facet counts are returned alongside results so the UI can render a live,
drill-down sidebar.
"""
from __future__ import annotations

from typing import Iterator, Optional

from . import ai
from .db import get_conn

# Every sort ends with the id in the same direction as its primary key. SQLite
# leaves the order of equal keys undefined, and equal keys are the norm here:
# created_at only has second resolution, titles repeat, sizes repeat. Without a
# unique tie-break two pages of one query can only be stitched together by
# luck — a row may show up twice and another never show up at all.
SORTS = {
    "newest": "a.created_at DESC, a.id DESC",
    "oldest": "a.created_at ASC, a.id ASC",
    "name": "a.title ASC, a.id ASC",
    "largest": "a.size DESC, a.id DESC",
}

# asset_fts stays in FROM for keyword queries because MATCH can only be
# evaluated against it. It is not a ranking source: the requested sort wins even
# when there is a keyword. That is safe row-count-wise too — the virtual table
# holds exactly one row per asset (rowid = assets.id), so it can never multiply
# rows the way a tags or collections join would.
_FTS_CLAUSE = "assets a JOIN asset_fts ON asset_fts.rowid = a.id"
_PLAIN_CLAUSE = "assets a"

# One predicate per tag name, each binding its own value. Include is an
# EXISTS, exclude a NOT EXISTS, so "all of these" and "none of those" compose
# without grouping, joins or row multiplication. Tags are stored lowercased
# and matched by full name, never by fragment.
_TAG_PRESENT = ("EXISTS (SELECT 1 FROM asset_tags at JOIN tags t ON t.id = at.tag_id "
                "WHERE at.asset_id = a.id AND t.name = ?)")
_TAG_ABSENT = ("NOT EXISTS (SELECT 1 FROM asset_tags at JOIN tags t ON t.id = at.tag_id "
               "WHERE at.asset_id = a.id AND t.name = ?)")


def _fts_query(q: str) -> str:
    """Turn user text into a safe FTS5 prefix query."""
    terms = [t for t in "".join(c if c.isalnum() or c.isspace() else " " for c in q).split() if t]
    return " ".join(f'"{t}"*' for t in terms)


def _normalise_tags(values) -> list[str]:
    """Canonical form of a tag name list: stripped, lowercased, de-duplicated.

    Tags are stored lowercased by every write path, so this is the only
    reasonable comparison form. De-duplication matters before the SQL is built:
    a name repeated in ``include_tag`` must not narrow the result a second
    time, and the include/exclude intersection check must see each name once.
    Order is preserved so the generated SQL and its values stay predictable.
    """
    names: list[str] = []
    for value in values:
        name = (value or "").strip().lower()
        if name and name not in names:
            names.append(name)
    return names


def _tag_filters(tag: Optional[str], include_tags, exclude_tags) -> tuple[list[str], list[str]]:
    """Resolve tag conditions into a single (include, exclude) pair.

    ``tag`` is the pre-existing single-tag parameter. It is an alias for
    ``include_tag``, not a third kind of filter, so both are merged into one
    include set and de-duplicated — a client that sends both must not get the
    two conditions OR-ed or counted twice.
    """
    include = _normalise_tags([*(include_tags or []), *([tag] if tag else [])])
    exclude = _normalise_tags(exclude_tags or [])
    return include, exclude


def build_query(
    *,
    q: str = "",
    media_type: Optional[str] = None,
    tag: Optional[str] = None,
    include_tags: Optional[list[str]] = None,
    exclude_tags: Optional[list[str]] = None,
    collection_id: Optional[int] = None,
    status: str = "active",
    sort: str = "newest",
) -> dict:
    """Turn filter conditions into SQL fragments together with their values.

    Fragments and bind values are appended in the same block, and the FROM
    clause is chosen in the same block too, so a condition can never pick up
    another condition's value — the defect this replaced kept a JOIN fragment
    list and a fixed parameter list apart, which shifted every placeholder that
    followed a tag or collection condition.

    Tag and collection filters are EXISTS predicates rather than joins: they
    live entirely inside the fragment that owns their placeholder, and they
    cannot add rows to the outer query whatever they match.

    Tag conditions arrive as two lists: every ``include_tags`` name must be
    present (AND), every ``exclude_tags`` name must be absent (AND NOT).
    ``tag`` is the legacy single-name alias for the include side and is merged
    with it. A name that appears on both sides is the caller's contradiction —
    ``search()`` answers it without running the query at all.

    Returns ``{"from": str, "where": [str], "params": [Any], "order": str}``.
    One ``params`` list binds ``from``+``where`` and is reused, unchanged and in
    the same order, by both COUNT(*) and the paged SELECT.
    """
    from_ = _PLAIN_CLAUSE
    where: list[str] = []
    params: list = []

    where.append("a.status = ?")
    params.append(status)

    # A keyword that sanitises down to nothing ("!!!", or just spaces) is the
    # same thing as no keyword: MATCH '' is a syntax error, and an empty
    # condition must never narrow the result set.
    keyword = _fts_query(q)
    if keyword:
        from_ = _FTS_CLAUSE
        where.append("asset_fts MATCH ?")
        params.append(keyword)
    if media_type:
        where.append("a.media_type = ?")
        params.append(media_type)

    include, exclude = _tag_filters(tag, include_tags, exclude_tags)
    for name in include:
        where.append(_TAG_PRESENT)
        params.append(name)
    for name in exclude:
        where.append(_TAG_ABSENT)
        params.append(name)

    if collection_id:
        where.append("EXISTS (SELECT 1 FROM collection_assets ca "
                     "WHERE ca.asset_id = a.id AND ca.collection_id = ?)")
        params.append(collection_id)

    # Only whitelisted fragments reach ORDER BY, so this is not an injection
    # point. The sort applies with or without a keyword; an unknown sort falls
    # back to newest rather than surfacing an error.
    order = SORTS.get(sort, SORTS["newest"])

    return {"from": from_, "where": where, "params": params, "order": order}


def search(
    *,
    q: str = "",
    media_type: Optional[str] = None,
    tag: Optional[str] = None,
    include_tags: Optional[list[str]] = None,
    exclude_tags: Optional[list[str]] = None,
    collection_id: Optional[int] = None,
    status: str = "active",
    sort: str = "newest",
    mode: str = "keyword",
    limit: int = 60,
    offset: int = 0,
) -> dict:
    conn = get_conn()

    # SQLite silently treats a negative OFFSET as 0 and a zero LIMIT as "no
    # rows", so a UI that computes page numbers could quietly show page one
    # while claiming another offset. Clamp the recoverable cases here; the 200
    # row ceiling stays in the route's Query(le=200) so an oversized limit keeps
    # answering 422 exactly as it did before.
    limit = max(limit, 1)
    offset = max(offset, 0)

    # Semantic mode ranks the candidate pool by embedding similarity.
    if mode == "semantic" and q.strip():
        return _semantic_search(q, media_type, status, limit, offset)

    include, exclude = _tag_filters(tag, include_tags, exclude_tags)

    # "Must have X and must not have X" admits no row. Answering it from the
    # condition itself is not only cheaper than asking SQLite the same
    # question: it keeps the result well defined instead of a count that
    # depends on how AND-ing NOT EXISTS happens to be planned. Facets are a
    # whole-library aggregate that never reflects filters, so they stay
    # identical to a normal search and the response keeps its shape.
    if set(include) & set(exclude):
        return {"total": 0, "items": [], "facets": _facets(status), "mode": mode}

    spec = build_query(q=q, media_type=media_type, include_tags=include,
                       exclude_tags=exclude, collection_id=collection_id,
                       status=status, sort=sort)
    where_sql = " AND ".join(spec["where"])

    # COUNT(*) and the page share the same FROM/where/params, so total always
    # describes the same result set the page was sliced from.
    total = conn.execute(
        f"SELECT COUNT(*) AS c FROM {spec['from']} WHERE {where_sql}", spec["params"]
    ).fetchone()["c"]

    rows = conn.execute(
        f"""SELECT a.* FROM {spec['from']} WHERE {where_sql}
            ORDER BY {spec['order']} LIMIT ? OFFSET ?""",
        [*spec["params"], limit, offset],
    ).fetchall()

    return {
        "total": total,
        "items": _attach_tags([_card(dict(r)) for r in rows], conn),
        "facets": _facets(status),
        "mode": mode,
    }


# The export is the flat CSV form of one asset per row, in this order. The list
# endpoint's cards carry the same fields; the order is fixed here rather than
# derived from the card so a column cannot move when a card field is renamed.
EXPORT_COLUMNS = ("uuid", "title", "description", "filename", "media_type", "tags",
                  "created_at")

# Rows per fetch during an export. Big enough that the per-batch tag lookup is
# amortised over a whole screen of results, small enough that a huge export
# never materialises its result set in memory — which is the point of streaming.
_EXPORT_CHUNK = 500


def export_all(
    *,
    q: str = "",
    media_type: Optional[str] = None,
    tag: Optional[str] = None,
    include_tags: Optional[list[str]] = None,
    exclude_tags: Optional[list[str]] = None,
    collection_id: Optional[int] = None,
    status: str = "active",
    sort: str = "newest",
) -> Iterator[list[str]]:
    """Yield one export row per matching asset, in list order, with no paging.

    The conditions, the FROM clause and the ORDER BY all come from
    ``build_query`` — the builder the list endpoint uses — so the file holds
    exactly the rows the pages add up to, in exactly their order. The only
    difference is the absence of LIMIT/OFFSET: "the export is not limited to
    the current page" is then a property of the code rather than something two
    call sites have to keep agreeing on.

    Rows are fetched in batches so memory stays flat, and each batch resolves
    its tags with one ``IN (...)`` statement instead of joining them into the
    main query — the same reason ``_attach_tags`` does, plus rows would be
    multiplied per tag. ``"|"`` joins the sorted names because a comma is the
    CSV separator; sorting makes a repeated export of one asset byte-identical.

    A required tag that is also forbidden admits no row, so the generator stops
    before running the query at all, exactly like ``search()``.
    """
    include, exclude = _tag_filters(tag, include_tags, exclude_tags)
    if set(include) & set(exclude):
        return

    spec = build_query(q=q, media_type=media_type, include_tags=include,
                       exclude_tags=exclude, collection_id=collection_id,
                       status=status, sort=sort)
    where_sql = " AND ".join(spec["where"])
    conn = get_conn()
    cursor = conn.execute(
        f"""SELECT a.id, a.uuid, a.title, a.description, a.filename, a.media_type,
                   a.created_at
            FROM {spec['from']} WHERE {where_sql} ORDER BY {spec['order']}""",
        spec["params"],
    )
    try:
        while True:
            batch = cursor.fetchmany(_EXPORT_CHUNK)
            if not batch:
                return
            tags_by_asset = _tag_names([row["id"] for row in batch], conn)
            for row in batch:
                yield [
                    row["uuid"],
                    row["title"] or "",
                    row["description"] or "",
                    row["filename"],
                    row["media_type"] or "",
                    "|".join(tags_by_asset.get(row["id"], [])),
                    row["created_at"],
                ]
    finally:
        # A client that hangs up mid-download leaves the cursor open; closing it
        # here also releases the read transaction that WAL would otherwise hold.
        cursor.close()


def _semantic_search(q, media_type, status, limit, offset) -> dict:
    conn = get_conn()
    qvec = ai.embed(q)
    where = ["status = ?", "embedding IS NOT NULL"]
    params: list = [status]
    if media_type:
        where.append("media_type = ?")
        params.append(media_type)
    rows = conn.execute(
        f"SELECT * FROM assets WHERE {' AND '.join(where)}", params
    ).fetchall()
    scored = []
    for r in rows:
        score = ai.cosine(qvec, ai.unpack_embedding(r["embedding"]))
        scored.append((score, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    page = scored[offset:offset + limit]
    items = []
    for score, r in page:
        card = _card(dict(r))
        card["score"] = round(score, 4)
        items.append(card)
    return {"total": len(scored), "items": items, "facets": _facets(status), "mode": "semantic"}


def more_like(asset_id: int, limit: int = 12) -> list[dict]:
    conn = get_conn()
    base = conn.execute("SELECT embedding FROM assets WHERE id = ?", (asset_id,)).fetchone()
    if not base or not base["embedding"]:
        return []
    bvec = ai.unpack_embedding(base["embedding"])
    rows = conn.execute(
        "SELECT * FROM assets WHERE id != ? AND status = 'active' AND embedding IS NOT NULL",
        (asset_id,),
    ).fetchall()
    scored = [(ai.cosine(bvec, ai.unpack_embedding(r["embedding"])), r) for r in rows]
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for score, r in scored[:limit]:
        card = _card(dict(r))
        card["score"] = round(score, 4)
        out.append(card)
    return out


def _facets(status: str) -> dict:
    conn = get_conn()
    media = conn.execute(
        "SELECT media_type, COUNT(*) c FROM assets WHERE status = ? GROUP BY media_type ORDER BY c DESC",
        (status,),
    ).fetchall()
    tags = conn.execute(
        """SELECT t.name, COUNT(*) c FROM tags t
           JOIN asset_tags at ON at.tag_id = t.id
           JOIN assets a ON a.id = at.asset_id AND a.status = ?
           GROUP BY t.name ORDER BY c DESC LIMIT 25""",
        (status,),
    ).fetchall()
    return {
        "media_types": [{"value": r["media_type"], "count": r["c"]} for r in media],
        "tags": [{"value": r["name"], "count": r["c"]} for r in tags],
    }


def _tag_names(asset_ids: list[int], conn) -> dict[int, list[str]]:
    """Resolve the tag names of many assets with one statement.

    Names come back ordered by name, which is what makes a card's (and an
    export row's) tag list stable across identical requests. ``asset_tags`` is
    keyed by (asset_id, tag_id) and ``tags.name`` is UNIQUE, so a name cannot
    repeat within one asset. An asset with no tags simply has no row and is
    absent from the mapping.
    """
    if not asset_ids:
        return {}
    placeholders = ", ".join("?" for _ in asset_ids)
    rows = conn.execute(
        f"""SELECT at.asset_id, t.name FROM asset_tags at JOIN tags t ON t.id = at.tag_id
            WHERE at.asset_id IN ({placeholders}) ORDER BY t.name""",
        asset_ids,
    ).fetchall()
    by_asset: dict[int, list[str]] = {}
    for row in rows:
        by_asset.setdefault(row["asset_id"], []).append(row["name"])
    return by_asset


def _attach_tags(items: list[dict], conn) -> list[dict]:
    """Give each card in one page its tag names, with one query for the page.

    Tags are deliberately *not* joined into the search query: a join would
    multiply rows per tag and make COUNT(*) and the page disagree about both
    ``total`` and the number of rows a page holds. Instead the ids of the rows
    that were actually returned are collected first and resolved in a single
    ``IN (...)`` lookup, so the cost is one statement per page rather than one
    per row. A row with no tags keeps the empty list, not a missing key.
    """
    if not items:
        return items
    by_asset = _tag_names([item["id"] for item in items], conn)
    for item in items:
        item["tags"] = by_asset.get(item["id"], [])
    return items


def _card(a: dict) -> dict:
    """Compact asset representation for grid/list views."""
    return {
        "id": a["id"],
        "uuid": a["uuid"],
        "title": a["title"],
        "description": a["description"],
        "filename": a["filename"],
        "media_type": a["media_type"],
        "mime_type": a["mime_type"],
        "ext": a["ext"],
        "size": a["size"],
        "width": a["width"],
        "height": a["height"],
        "alt_text": a["alt_text"],
        "status": a["status"],
        "created_at": a["created_at"],
    }
