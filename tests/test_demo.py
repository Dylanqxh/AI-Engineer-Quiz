"""Demo-catalogue tests (T07).

The demo script is a deliverable, so it is exercised the way the ticket
describes it: as a command, against a data directory of its own. Running it in
a subprocess keeps the shared test database untouched (the demo writes rows
outside the fixture factories, which the per-test cleanup would otherwise have
to know about) and proves the thing a reviewer will actually type —
``python -m keepstack demo`` — including that a brand-new directory works
without ``seed``.

Assertions read the database directly or ask ``search.search()`` in a second
subprocess; nothing here inspects the script's internals. The one number that
is hard-coded (12) is the scenario total quoted in the module docstring and
printed by the command, so a plan change fails loudly instead of silently
redefining the demo.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PAGE_SIZE = 12
SCENARIO_TOTAL = 12
_COLLECTION = "Harbor Programme"


def _env(data_dir: Path) -> dict:
    """A clean environment: the demo must not inherit the test session's DB."""
    env = os.environ.copy()
    env["KEEPSTACK_DATA_DIR"] = str(data_dir)
    env["KEEPSTACK_AI_ENABLED"] = "false"
    env["KEEPSTACK_OCR_ENABLED"] = "false"
    return env


def _run_demo(data_dir: Path) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "keepstack", "demo"],
        cwd=str(REPO_ROOT), env=_env(data_dir),
        capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _search(data_dir: Path, queries: list[dict]) -> list[dict]:
    """Run several ``search()`` calls in one child process, one JSON per query."""
    script = (
        "import json, sys\n"
        "from keepstack import search\n"
        "out = []\n"
        "for kwargs in json.loads(sys.argv[1]):\n"
        "    r = search.search(**kwargs)\n"
        "    out.append({'total': r['total'],\n"
        "                'items': [{'uuid': i['uuid'], 'title': i['title'],\n"
        "                           'tags': i['tags']} for i in r['items']]})\n"
        "print(json.dumps(out))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, json.dumps(queries)],
        cwd=str(REPO_ROOT), env=_env(data_dir),
        capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _counts(db_path: Path) -> dict:
    conn = sqlite3.connect(str(db_path))
    try:
        return {
            "assets": conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0],
            "active": conn.execute("SELECT COUNT(*) FROM assets WHERE status='active'").fetchone()[0],
            "collections": conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0],
            "tags": conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0],
            "collection_assets": conn.execute("SELECT COUNT(*) FROM collection_assets").fetchone()[0],
        }
    finally:
        conn.close()


def _rows(db_path: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


@pytest.fixture(scope="module")
def demo_dir(tmp_path_factory) -> Path:
    """One populated demo directory shared by the read-only cases."""
    data_dir = tmp_path_factory.mktemp("keepstack-demo")
    _run_demo(data_dir)
    return data_dir


def test_demo_is_idempotent(demo_dir):
    """A second run changes no counts — that is what makes total==12 usable."""
    before = _counts(demo_dir / "keepstack.db")

    _run_demo(demo_dir)

    assert _counts(demo_dir / "keepstack.db") == before
    # 30 scenario rows, three single-condition distractors, seven unrelated ones.
    assert before["assets"] == 40
    assert before["active"] == 39
    # One retired asset proves the status filter is exercised; ≥4 pages of 12
    # proves the dataset can actually be paged through.
    assert before["assets"] - before["active"] == 1
    assert -(-before["active"] // PAGE_SIZE) >= 4


def test_demo_contains_the_boundary_rows(demo_dir):
    """Every awkward shape the scenario needs is present, in the right place."""
    db_path = demo_dir / "keepstack.db"

    # ≥3 rows sharing one second, and the group straddles a page boundary in
    # the default newest-first order — otherwise "stable paging" is untested.
    groups = _rows(db_path, "SELECT created_at, COUNT(*) n FROM assets "
                            "WHERE status='active' GROUP BY created_at HAVING n >= 3")
    assert groups, "no same-second group"
    straddles = []
    for created_at, size in groups:
        newer = _rows(db_path,
                      f"SELECT COUNT(*) FROM assets WHERE status='active' "
                      f"AND created_at > '{created_at}'")[0][0]
        straddles.append((created_at, size, newer // PAGE_SIZE != (newer + size - 1) // PAGE_SIZE))
    assert any(flag for _, _, flag in straddles), straddles

    assert _rows(db_path, "SELECT COUNT(*) FROM assets WHERE status='inactive'")[0][0] >= 1
    # A title and a description with a comma, a double quote and a newline.
    assert _rows(db_path,
                 "SELECT COUNT(*) FROM assets WHERE title LIKE '%,%' "
                 "AND title LIKE '%\"%' AND instr(title, char(10)) > 0")[0][0] >= 1
    assert _rows(db_path,
                 "SELECT COUNT(*) FROM assets WHERE description LIKE '%,%' "
                 "AND description LIKE '%\"%' AND instr(description, char(10)) > 0")[0][0] >= 1
    # A tag whose name is not ASCII, so the CSV's UTF-8 path is exercised.
    assert _rows(db_path, "SELECT COUNT(*) FROM tags WHERE name GLOB '*[^ -~]*'")[0][0] >= 1
    # At least one row that is both required and forbidden: it must drop out.
    assert _rows(db_path,
                 "SELECT COUNT(*) FROM assets a WHERE EXISTS ("
                 " SELECT 1 FROM asset_tags at JOIN tags t ON t.id=at.tag_id"
                 " WHERE at.asset_id=a.id AND t.name='approved') AND EXISTS ("
                 " SELECT 1 FROM asset_tags at JOIN tags t ON t.id=at.tag_id"
                 " WHERE at.asset_id=a.id AND t.name='internal')")[0][0] >= 1
    # At least one harbor asset with no tags at all (the noise row).
    assert _rows(db_path,
                 "SELECT COUNT(*) FROM assets a WHERE a.status='active' "
                 "AND a.title LIKE '%Harbor%' AND NOT EXISTS ("
                 " SELECT 1 FROM asset_tags at WHERE at.asset_id=a.id)")[0][0] >= 1


def test_demo_scenario_query_is_predictable(demo_dir):
    """The README's query answers 12; each dropped condition widens it by name."""
    collection_id = _rows(demo_dir / "keepstack.db",
                          f"SELECT id FROM collections WHERE name = '{_COLLECTION}'")[0][0]

    scenario = dict(q="harbor", include_tags=["approved", "campaign"],
                    exclude_tags=["internal"], collection_id=collection_id)
    scoped, unscoped, unexcluded = _search(demo_dir, [
        scenario,
        {k: v for k, v in scenario.items() if k != "collection_id"},
        {k: v for k, v in scenario.items() if k != "exclude_tags"},
    ])

    assert scoped["total"] == SCENARIO_TOTAL
    assert len(scoped["items"]) == SCENARIO_TOTAL
    for item in scoped["items"]:
        assert "approved" in item["tags"] and "campaign" in item["tags"], item["title"]
        assert "internal" not in item["tags"], item["title"]

    # The out-of-collection row carries both tags but not the collection.
    assert unscoped["total"] == SCENARIO_TOTAL + 1
    # The three internal rows are in the collection and carry both required tags.
    assert unexcluded["total"] == SCENARIO_TOTAL + 3


def test_demo_bootstraps_a_brand_new_data_directory(tmp_path):
    """No ``seed``, no pre-existing user: the command still stands up the demo."""
    data_dir = tmp_path / "empty"
    data_dir.mkdir()

    output = _run_demo(data_dir)

    assert "Demo catalogue ready" in output
    assert _counts(data_dir / "keepstack.db")["collections"] == 2
    assert _rows(data_dir / "keepstack.db",
                 "SELECT COUNT(*) FROM users WHERE username = 'admin'")[0][0] == 1
