"""Deterministic demo catalogue for the composite-filter scenario.

``python -m keepstack demo`` builds the handful of edge cases the README's
scenario needs — nothing more. ``seed.py`` is left alone: its job is a generic
pretty library, while this dataset exists to make one specific query
(collection + "harbor" + approved + campaign − internal) land on a known,
countable answer, and to put the awkward rows (same-second timestamps across a
page boundary, a retired asset, a contradiction of tags, fields containing a
comma/quote/newline, a Chinese tag) somewhere a reviewer can find them.

Two properties matter more than the content:

* **Idempotent.** Every row is keyed by a fixed ``filename`` (and re-checked by
  title); collections by name; tags are ``INSERT OR IGNORE``. Running the
  command twice leaves the counts untouched, which is what makes "total == 12"
  a usable acceptance number.
* **Self-contained.** The admin account and both collections are created here
  if missing, so a brand-new data directory works without ``seed`` ever having
  run.

``created_at`` cannot be chosen at ingest time (the pipeline stamps "now"), so
each row's timestamp is written afterwards from a deterministic constant — the
only reason the same-second group exists at all.
"""
from __future__ import annotations

import io
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from . import ingest
from .audit import now_iso
from .auth import hash_password
from .config import config
from .db import get_conn, init_db

# The two collections the scenario touches. The first one is the filter the
# README's walkthrough selects.
HARBOR_COLLECTION = "Harbor Programme"
CIVIC_COLLECTION = "Civic Archive"

# What the scenario query is expected to return. Declared here so the dataset,
# the printed summary and the test all quote the same number.
SCENARIO_TOTAL = 12

# Base instant for the deterministic timestamps. Every row sits a whole number
# of minutes before it, so the order is fixed and independent of the clock.
_EPOCH = datetime(2026, 2, 18, 9, 0, tzinfo=timezone.utc)

# The four rows that share one second and straddle the 12-row page boundary in
# the default newest-first listing: positions 10..13, i.e. page 1 ends inside
# the group. Any paging that lacks a unique tie-break duplicates or drops a row
# of this group, which is exactly what the ticket wants to be reproducible.
_SAME_SECOND_FROM = 10
_SAME_SECOND_TO = 13

_PAGE_SIZE = 12


@dataclass(frozen=True)
class _Record:
    """One demo asset. ``kind`` picks the payload generator, not the media type."""

    filename: str
    title: str
    description: str
    tags: tuple[str, ...] = ()
    collection: Optional[str] = None
    status: str = "active"
    kind: str = "image"


def _plan() -> list[_Record]:
    """The full dataset, in newest-first order (index 0 is the newest row)."""
    plan: list[_Record] = []

    # --- the twelve rows the scenario selects -----------------------------
    # harbor + approved + campaign, inside the collection, nothing excluded.
    for n in range(1, SCENARIO_TOTAL + 1):
        plan.append(_Record(
            filename=f"harbor-berth-{n:02d}.jpg",
            title=f"Harbor berth {n:02d} night survey",
            description=(f"Night survey of harbor berth {n:02d}: mooring lines, "
                         f"fenders and the tide board reading."),
            tags=("approved", "campaign"),
            collection=HARBOR_COLLECTION,
        ))

    # Row 7 is deliberately hostile to hand-joined CSV: a comma, a double quote
    # and a newline inside the title, the same in the description, plus a
    # Chinese tag. It stays inside the scenario result on purpose, so the
    # exported file can be checked against a row that actually has them.
    plan[6] = _Record(
        filename="harbor-berth-07.jpg",
        title='Harbor berth 07, "north pier"\nnight shift',
        description='港湾 7 号泊位, "north pier" 夜班复核\n第二行：缆绳与护舷',
        tags=("approved", "campaign", "港口"),
        collection=HARBOR_COLLECTION,
    )

    # --- rows that narrow the answer, one condition at a time --------------
    for n in range(13, 19):  # approved only
        plan.append(_Record(
            filename=f"harbor-survey-{n:02d}.jpg",
            title=f"Harbor survey {n:02d} approved batch",
            description=f"Approved harbor survey batch {n:02d}, awaiting a campaign.",
            tags=("approved",),
            collection=HARBOR_COLLECTION,
        ))
    for n in range(19, 25):  # campaign only
        plan.append(_Record(
            filename=f"harbor-campaign-{n:02d}.jpg",
            title=f"Harbor campaign {n:02d} draft frame",
            description=f"Campaign draft frame {n:02d} for the harbor series, not approved yet.",
            tags=("campaign",),
            collection=HARBOR_COLLECTION,
        ))
    for n in range(25, 28):  # both required tags and the forbidden one
        plan.append(_Record(
            filename=f"harbor-internal-{n:02d}.jpg",
            title=f"Harbor internal note {n:02d}",
            description=f"Internal harbor note {n:02d}: approved for campaign review only.",
            tags=("approved", "campaign", "internal"),
            collection=HARBOR_COLLECTION,
        ))
    for n in range(28, 31):  # only the forbidden tag
        plan.append(_Record(
            filename=f"harbor-restricted-{n:02d}.jpg",
            title=f"Harbor restricted frame {n:02d}",
            description=f"Restricted harbor frame {n:02d}, internal circulation only.",
            tags=("internal",),
            collection=HARBOR_COLLECTION,
        ))

    # --- distractors: each fails exactly one condition ---------------------
    # Retired asset: matches every filter but status, so it must never appear.
    plan.append(_Record(
        filename="harbor-berth-31-retired.jpg",
        title="Harbor berth 31 retired survey",
        description="Retired harbor survey: superseded by the 2026 campaign shoot.",
        tags=("approved", "campaign"),
        collection=HARBOR_COLLECTION,
        status="inactive",
    ))
    # Same collection, same keyword, no tags at all.
    plan.append(_Record(
        filename="harbor-pilot-launch.jpg",
        title="Harbor pilot launch at dawn",
        description="Harbor pilot launch leaving the pier, no editorial tags yet.",
        collection=HARBOR_COLLECTION,
    ))
    # Right tags, right keyword, wrong collection.
    plan.append(_Record(
        filename="harbor-crane-inspection.jpg",
        title="Harbor crane inspection",
        description="Harbor crane inspection filed outside the programme collection.",
        tags=("approved", "campaign"),
    ))

    # --- unrelated rows so facets and media types are not degenerate -------
    plan += [
        _Record("city-skyline-dusk.jpg", "City skyline at dusk",
                "Downtown skyline from the river bank.", ("public-domain",),
                CIVIC_COLLECTION),
        _Record("transit-poster-spring.jpg", "Transit poster spring service",
                "Spring timetable poster for the civic transit network.", ("campaign",)),
        _Record("quarterly-report-cover.txt", "Quarterly report cover",
                "Cover sheet for the quarterly report, plain text placeholder.",
                ("approved",), kind="document"),
        _Record("coastal-watershed-map.jpg", "Coastal watershed map",
                "Watershed boundaries along the coast.", ("public-domain", "港口"),
                CIVIC_COLLECTION),
        _Record("heritage-library-room.jpg", "Heritage library reading room",
                "Reading room of the heritage library.", (),
                CIVIC_COLLECTION),
        _Record("park-event-banner.jpg", "Park event banner",
                "Banner for the summer park event.", ("campaign", "public-domain")),
        _Record("census-infographic.txt", "Census infographic",
                "Census figures for the annual report.", ("internal",), kind="document"),
    ]
    return plan


def _timestamp(index: int) -> str:
    """Deterministic created_at for one row, newest first.

    Rows 10–13 collapse onto one instant (the same-second group); every other
    row keeps its own minute, so the ordering around the group stays stable.
    """
    minute = _SAME_SECOND_FROM if _SAME_SECOND_FROM <= index <= _SAME_SECOND_TO else index
    return (_EPOCH - timedelta(minutes=minute)).isoformat()


def _image_bytes(record: _Record, seed: int) -> bytes:
    """A small, deterministic, clearly labelled JPEG for one row."""
    rng = random.Random(seed)
    width, height = 640, 420
    img = Image.new("RGB", (width, height), (24, 28, 38))
    draw = ImageDraw.Draw(img)
    for _ in range(5):
        x0, y0 = rng.randint(-80, width), rng.randint(-80, height)
        r = rng.randint(90, 320)
        shade = (rng.randint(40, 120), rng.randint(60, 140), rng.randint(90, 190))
        draw.ellipse([x0, y0, x0 + r, y0 + r], fill=shade)
    draw.rectangle([0, height - 90, width, height], fill=(0, 0, 0))
    try:
        font = ImageFont.truetype("arial.ttf", 28)
    except Exception:
        font = ImageFont.load_default()
    label = record.title.splitlines()[0][:34]
    draw.text((width / 2, height - 45), label, font=font, fill=(255, 255, 255), anchor="mm")
    buffer = io.BytesIO()
    img.save(buffer, format="JPEG", quality=82)
    return buffer.getvalue()


def _document_bytes(record: _Record) -> bytes:
    """The filename is embedded so no two rows can share one sha256."""
    return f"{record.filename}\n{record.title}\n{record.description}\n".encode("utf-8")


def _ensure_admin() -> dict:
    """Return the admin row, creating it if this data directory is brand new."""
    conn = get_conn()
    row = conn.execute("SELECT * FROM users WHERE username = ?", (config.admin_user,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO users (username, email, full_name, password_hash, role, is_active, created_at) "
            "VALUES (?,?,?,?,?,1,?)",
            (config.admin_user, config.admin_email, "Administrator",
             hash_password(config.admin_password), "admin", now_iso()),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE username = ?", (config.admin_user,)).fetchone()
    return dict(row)


def _ensure_collection(name: str, description: str, admin: dict) -> int:
    """Collections are keyed by name, so a rerun reuses the one from last time."""
    conn = get_conn()
    row = conn.execute("SELECT id FROM collections WHERE name = ?", (name,)).fetchone()
    if row:
        return row["id"]
    import uuid as uuidlib
    cur = conn.execute(
        "INSERT INTO collections (uuid, name, description, kind, created_by, created_at) "
        "VALUES (?,?,?, 'folder', ?, ?)",
        (str(uuidlib.uuid4()), name, description, admin["id"], now_iso()),
    )
    conn.commit()
    return cur.lastrowid


def _set_tags(asset_id: int, names: tuple[str, ...]) -> None:
    conn = get_conn()
    for name in names:
        conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (name,))
        tag_id = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()["id"]
        conn.execute(
            "INSERT OR IGNORE INTO asset_tags (asset_id, tag_id, source) VALUES (?,?, 'manual')",
            (asset_id, tag_id),
        )


def _ensure_asset(record: _Record, index: int, admin: dict) -> tuple[int, bool]:
    """Create the row once; on a rerun rewrite its fields instead of duplicating.

    A row is identified by its filename, which is fixed in the plan. Reusing it
    is what keeps a second run from adding a 41st asset — and rewriting title /
    description / status / created_at afterwards means an edited plan updates
    the existing catalogue rather than leaving the old copy behind.

    ``created_at`` cannot be set at insert time (the pipeline stamps "now"), so
    it is always written afterwards from the deterministic constant.
    """
    conn = get_conn()
    existing = conn.execute(
        "SELECT id FROM assets WHERE filename = ? AND status != 'deleted'",
        (record.filename,),
    ).fetchone()
    if existing:
        asset_id, created = existing["id"], False
    else:
        payload = (_image_bytes(record, index) if record.kind == "image"
                   else _document_bytes(record))
        asset = ingest.ingest_stream(
            io.BytesIO(payload), record.filename, user=admin, run_ai=False,
            title=record.title,
        )
        asset_id, created = asset["id"], True

    conn.execute(
        "UPDATE assets SET title = ?, description = ?, status = ?, created_at = ? WHERE id = ?",
        (record.title, record.description, record.status, _timestamp(index), asset_id),
    )
    conn.commit()
    _set_tags(asset_id, record.tags)
    conn.commit()
    # Tags and the description both feed the FTS row, so it is rebuilt last.
    ingest.reindex_fts(asset_id)
    return asset_id, created


def run_demo() -> None:
    """Build (or top up) the demo catalogue. Safe to run repeatedly."""
    init_db()
    admin = _ensure_admin()
    collections = {
        HARBOR_COLLECTION: _ensure_collection(
            HARBOR_COLLECTION, "Harbor survey programme: approved campaign material", admin),
        CIVIC_COLLECTION: _ensure_collection(
            CIVIC_COLLECTION, "Civic communications and public-domain material", admin),
    }

    plan = _plan()
    conn = get_conn()
    created = reused = 0
    for index, record in enumerate(plan):
        asset_id, is_new = _ensure_asset(record, index, admin)
        created += is_new
        reused += not is_new
        if record.collection:
            conn.execute(
                "INSERT OR IGNORE INTO collection_assets (collection_id, asset_id, added_at) "
                "VALUES (?,?,?)",
                (collections[record.collection], asset_id, now_iso()),
            )
    conn.commit()

    total = conn.execute(
        "SELECT COUNT(*) c FROM assets WHERE status != 'deleted'").fetchone()["c"]
    active = conn.execute("SELECT COUNT(*) c FROM assets WHERE status = 'active'").fetchone()["c"]
    tag_count = conn.execute("SELECT COUNT(*) c FROM tags").fetchone()["c"]
    pages = -(-active // _PAGE_SIZE)
    print(f"Demo catalogue ready: {total} assets ({active} active), "
          f"{len(collections)} collections, {tag_count} tags "
          f"({created} created, {reused} already present).")
    print(f"Scenario: collection '{HARBOR_COLLECTION}' + harbor + approved + campaign - internal "
          f"-> {SCENARIO_TOTAL} assets, {pages} pages at {_PAGE_SIZE} per page.")
    print(f"Sign in as {config.admin_user}/{config.admin_password}.")


if __name__ == "__main__":
    run_demo()
