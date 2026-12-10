"""Shared fixtures for the quiz test suites.

Environment baseline: ``keepstack.config`` reads ``KEEPSTACK_*`` at import
time and binds ``config.data_dir`` for the whole process, so the throwaway
data directory must be chosen here, before anything imports ``keepstack``.
Every test module then shares one session-scoped schema and one set of
factories instead of re-inventing setup.

Factories create real rows through the normal ingest pipeline so the FTS
index, blobs and tags behave exactly like production. They are session
scoped, as required by the ticket, while an autouse fixture removes the
rows a single test created when that test finishes: session scope keeps
setup cheap, per-test cleanup keeps later page/export totals deterministic.

**Do not call ``make_asset`` / ``make_collection`` from a session-scoped
fixture.** Rows are bookkept by the function-scoped isolation fixture, so
anything created during session setup is attributed to whichever test
happens to run first and is deleted when *that* test finishes. Later tests
reusing the session fixture would then see rows that no longer exist. Create
data inside the test that needs it; the factories are cheap because the
schema and the admin user are already in place.
"""
from __future__ import annotations

import gc
import io
import os
import shutil
import tempfile
import time
import uuid
import warnings
from typing import Optional, Union

# --- environment baseline (must precede any keepstack import) --------------
os.environ["KEEPSTACK_DATA_DIR"] = tempfile.mkdtemp(prefix="keepstack-test-")
os.environ["KEEPSTACK_AI_ENABLED"] = "false"

import pytest  # noqa: E402

from keepstack import db as _db  # noqa: E402
from keepstack.audit import now_iso  # noqa: E402
from keepstack.auth import hash_password  # noqa: E402
from keepstack.config import config as _config  # noqa: E402
from keepstack.db import get_conn  # noqa: E402
from keepstack.db import init_db as _init_db  # noqa: E402
from keepstack.ingest import ingest_stream, reindex_fts  # noqa: E402

# Rows produced by the session-scoped factories, oldest first. The autouse
# fixture at the bottom slices off whatever one test appended and deletes it.
_created_assets: list[int] = []
_created_collections: list[int] = []


@pytest.fixture(scope="session", autouse=True)
def init_db() -> None:
    """Create the schema once per session in the throwaway data directory."""
    _init_db()


@pytest.fixture(scope="session", autouse=True)
def _reclaim_data_dir(init_db):
    """Remove the throwaway data directory when the session ends.

    Every run creates a fresh ``keepstack-test-*`` tree under the system temp
    dir; nothing else deletes it, so repeated runs would leak one directory
    (database, WAL files, blobs, thumbnails) per run. Close the main thread's
    connection first — on Windows the open database file cannot be removed.
    ``keepstack.db`` has no public close helper and this ticket must not touch
    production code, hence the direct access to the thread-local.

    A connection opened on another thread survives that close: the HTTP-layer
    cases run the app inside ``TestClient``'s worker thread, whose connection is
    only released once the thread itself is collected. So collect garbage, then
    retry the removal a few times before giving up — and say so. Silently
    swallowing the failure is how "one leaked directory per run" came back
    unnoticed after this fixture was added to stop exactly that.
    """
    yield
    conn = getattr(_db._local, "conn", None)
    if conn is not None:
        conn.close()
        _db._local.conn = None
    gc.collect()
    for _ in range(10):
        shutil.rmtree(_config.data_dir, ignore_errors=True)
        if not _config.data_dir.exists():
            return
        time.sleep(0.2)
    warnings.warn(
        f"test data directory was not removed (still locked): {_config.data_dir}",
        stacklevel=2,
    )


@pytest.fixture(scope="session")
def admin_user(init_db) -> dict:
    """The admin account used as ``uploaded_by`` and as a route-level ``user``."""
    conn = get_conn()
    row = conn.execute("SELECT * FROM users WHERE username = ?", ("admin",)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO users (username, email, full_name, password_hash, role, is_active, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("admin", "admin@example.org", "Fixture Admin", hash_password("admin"), "admin", 1, now_iso()),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE username = ?", ("admin",)).fetchone()
    return dict(row)


@pytest.fixture(scope="session")
def make_collection(init_db):
    """Factory: create a collection row (removed after the test that made it)."""

    def _make(
        name: Optional[str] = None,
        *,
        description: Optional[str] = None,
        parent_id: Optional[int] = None,
        kind: str = "folder",
    ) -> dict:
        conn = get_conn()
        label = name or f"Fixture Collection {uuid.uuid4().hex[:8]}"
        cur = conn.execute(
            "INSERT INTO collections (uuid, name, description, parent_id, kind, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (str(uuid.uuid4()), label, description, parent_id, kind, now_iso()),
        )
        conn.commit()
        _created_collections.append(cur.lastrowid)
        return dict(conn.execute("SELECT * FROM collections WHERE id = ?", (cur.lastrowid,)).fetchone())

    return _make


@pytest.fixture(scope="session")
def make_asset(admin_user):
    """Factory: ingest an asset with optional title/description/created_at/status/tags/collection.

    The payload is unique per call so content-addressed dedup never collapses
    two fixtures into one row. ``created_at`` and ``status`` are written after
    ingest because the pipeline always stamps "now" and "active".
    """

    def _make(
        *,
        title: Optional[str] = None,
        description: Optional[str] = None,
        created_at: Optional[str] = None,
        status: str = "active",
        tags: Optional[list[str]] = None,
        collection: Optional[Union[dict, int]] = None,
        filename: Optional[str] = None,
    ) -> dict:
        suffix = uuid.uuid4().hex
        asset = ingest_stream(
            io.BytesIO(f"fixture payload {suffix}".encode()),
            filename or f"fixture-{suffix}.txt",
            user=admin_user,
            run_ai=False,
            title=title or f"Fixture Asset {suffix}",
        )
        conn = get_conn()
        conn.execute(
            "UPDATE assets SET description = ?, created_at = ?, status = ? WHERE id = ?",
            (description, created_at or now_iso(), status, asset["id"]),
        )
        for raw in tags or []:
            name = raw.strip().lower()
            if not name:
                continue
            conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (name,))
            tag_id = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()["id"]
            conn.execute(
                "INSERT OR IGNORE INTO asset_tags (asset_id, tag_id) VALUES (?, ?)",
                (asset["id"], tag_id),
            )
        if collection is not None:
            collection_id = collection["id"] if isinstance(collection, dict) else int(collection)
            conn.execute(
                "INSERT OR IGNORE INTO collection_assets (collection_id, asset_id, added_at) "
                "VALUES (?,?,?)",
                (collection_id, asset["id"], now_iso()),
            )
        conn.commit()
        reindex_fts(asset["id"])
        _created_assets.append(asset["id"])
        return dict(conn.execute("SELECT * FROM assets WHERE id = ?", (asset["id"],)).fetchone())

    return _make


@pytest.fixture(autouse=True)
def _isolate_fixture_rows():
    """Delete the assets/collections one test created, keeping the session DB clean."""
    asset_mark = len(_created_assets)
    collection_mark = len(_created_collections)
    yield
    new_assets = _created_assets[asset_mark:]
    new_collections = _created_collections[collection_mark:]
    del _created_assets[asset_mark:]
    del _created_collections[collection_mark:]
    if not new_assets and not new_collections:
        return
    conn = get_conn()
    for asset_id in new_assets:
        conn.execute("DELETE FROM asset_fts WHERE rowid = ?", (asset_id,))
        conn.execute("DELETE FROM assets WHERE id = ?", (asset_id,))
    for collection_id in new_collections:
        conn.execute("DELETE FROM collections WHERE id = ?", (collection_id,))
    conn.commit()
