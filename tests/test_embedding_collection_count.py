"""Tests for :mod:`memchorus.embedding_integrity` (issue #338).

Builds throwaway Chroma-compatible SQLite stores (the minimal table set the
module reads/writes) and exercises the detect → repair → verify pipeline plus
the doctor gate and CLI:

- ``orphan_report`` separates *live* rows (segments whose ``collection`` id is
  in the ``collections`` table) from *orphaned* rows (segments whose
  ``collection`` id is absent — stranded, invisible to search);
- ``repair_orphans`` is a no-op on a healthy store, is a write-free no-op in
  dry-run, and — with ``--apply`` — repoints the orphaned collection onto the
  store's live collection, takes a backup, never touches the vector rows, and
  is idempotent;
- target selection prefers the ``*_drawers`` primary when a store has several
  live collections;
- ``fleet_verdict`` collapses a fleet census into pass / warn / fail / skip;
- ``check_embedding_collection_count`` (the ``memchorus-doctor --embedding-count``
  gate) FAILs on orphans, WARNs on seed-only stores, PASSes when healthy;
- the ``memchorus-embedding-integrity`` CLI returns the right exit codes and
  machine-readable JSON.

Conventions mirror :mod:`tests.test_collection_isolation` — the same
Chroma-compatible 8-table schema and ``ci.DEFAULT_DATABASE_ID`` seed.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from memchorus import collection_isolation as ci
from memchorus import embedding_integrity as ei

# Fixed, recognizable ids for the test stores.
LIVE = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
ORPHAN = "b8b8913f-a22a-4cd2-a907-cc1cd878c8bf"
SEED = "33333333-3333-3333-3333-333333333333"


# ---------------------------------------------------------------------------
# store builder
# ---------------------------------------------------------------------------

def _make_store(
    path: Path,
    live: dict[str, list[tuple[str, int]]] | None = None,
    orphan: dict[str, list[tuple[str, int]]] | None = None,
    names: dict[str, str] | None = None,
) -> Path:
    """Create a minimal Chroma-compatible SQLite store at *path*.

    ``live``   maps ``collection_id -> [(segment_id, n_rows), ...]`` **and**
        inserts a ``collections`` row (search-visible).
    ``orphan`` maps ``collection_id -> [(segment_id, n_rows), ...]`` but does
        **not** insert a ``collections`` row — exactly the stranded state
        #338's repair left behind.
    ``names``  maps ``collection_id -> name`` (defaults to ``memchorus_drawers``
        for the first live id, ``other`` otherwise).
    """
    live = live or {}
    orphan = orphan or {}
    names = names or {}
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    try:
        con.executescript(
            """
            CREATE TABLE collections (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL
            );
            CREATE TABLE collection_metadata (
                id INTEGER PRIMARY KEY,
                collection_id TEXT NOT NULL,
                key TEXT NOT NULL,
                string_value TEXT
            );
            CREATE TABLE segments (
                id TEXT PRIMARY KEY,
                collection TEXT NOT NULL,
                kind INTEGER DEFAULT 0
            );
            CREATE TABLE segment_metadata (
                id INTEGER PRIMARY KEY,
                segment_id TEXT NOT NULL,
                key TEXT NOT NULL,
                string_value TEXT
            );
            CREATE TABLE embeddings (
                id INTEGER PRIMARY KEY,
                embedding_id TEXT,
                segment_id TEXT NOT NULL,
                data BLOB
            );
            CREATE TABLE max_seq_id (
                id INTEGER PRIMARY KEY,
                collection TEXT,
                partition INTEGER,
                shard INTEGER,
                segment_id TEXT,
                last_seq_id INTEGER
            );
            CREATE TABLE databases (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL
            );
            CREATE TABLE tenants (
                id TEXT PRIMARY KEY
            );
            """
        )
        con.execute(
            "INSERT INTO databases (id, name) VALUES (?, 'default')",
            (ci.DEFAULT_DATABASE_ID,),
        )
        con.execute("INSERT INTO tenants (id) VALUES ('default')")

        first_live = True
        for cid, segs in live.items():
            name = names.get(cid, "memchorus_drawers" if first_live else "other")
            first_live = False
            con.execute(
                "INSERT INTO collections (id, name) VALUES (?, ?)", (cid, name)
            )
            con.execute(
                "INSERT INTO collection_metadata "
                "(collection_id, key, string_value) VALUES (?, 'hnsw:space', ?)",
                (cid, "cosine"),
            )
            for seg_id, n_rows in segs:
                _add_segment(con, seg_id, cid, n_rows)

        # Orphaned: same segment/embedding shape, but NO collections row.
        for cid, segs in orphan.items():
            for seg_id, n_rows in segs:
                _add_segment(con, seg_id, cid, n_rows)

        con.commit()
    finally:
        con.close()
    return path


def _add_segment(con: sqlite3.Connection, seg_id: str, cid: str, n_rows: int) -> None:
    con.execute("INSERT INTO segments (id, collection) VALUES (?, ?)", (seg_id, cid))
    con.execute(
        "INSERT INTO segment_metadata (segment_id, key, string_value) "
        "VALUES (?, 'type', ?)",
        (seg_id, "embedding"),
    )
    for i in range(n_rows):
        con.execute(
            "INSERT INTO embeddings (embedding_id, segment_id, data) "
            "VALUES (?, ?, X'00')",
            (f"{seg_id}-{i}", seg_id),
        )
    con.execute(
        "INSERT INTO max_seq_id (collection, partition, shard, segment_id, last_seq_id) "
        "VALUES (?, 0, 0, ?, 1)",
        (cid, seg_id),
    )


def _store_dir(store: Path) -> Path:
    return store.parent


def _count_backups(store: Path) -> int:
    return len(list(store.parent.glob("chroma.sqlite3.bak-*")))


# ---------------------------------------------------------------------------
# orphan_report
# ---------------------------------------------------------------------------

def test_orphan_report_healthy_store_reports_live_rows(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        live={LIVE: [("seg-live", 5)]},
    )
    rep = ei.orphan_report(store)
    assert rep.healthy
    assert rep.orphaned_rows == 0
    assert rep.live_collections.get(LIVE) == "memchorus_drawers"
    assert rep.live_row_counts.get(LIVE) == 5
    assert rep.total_rows == 5


def test_orphan_report_separates_orphaned_rows(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        live={LIVE: [("seg-live", 1)]},
        orphan={ORPHAN: [("seg-orph", 12)]},
    )
    rep = ei.orphan_report(store)
    assert not rep.healthy
    assert rep.orphaned_rows == 12
    assert rep.orphaned_collections.get(ORPHAN) == 12
    assert rep.live_row_counts.get(LIVE) == 1
    assert rep.total_rows == 13
    # Orphans are NOT attributed to any live collection.
    assert LIVE not in rep.orphaned_collections


def test_orphan_report_missing_store_is_empty_and_healthy(tmp_path: Path) -> None:
    rep = ei.orphan_report(tmp_path / "nope" / "chroma.sqlite3")
    assert rep.healthy
    assert rep.total_rows == 0
    assert rep.orphaned_rows == 0


def test_orphan_report_tableless_file_is_empty(tmp_path: Path) -> None:
    p = tmp_path / "palace" / "chroma.sqlite3"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"SQLite format 3\x00")  # 16-byte stub, no tables
    rep = ei.orphan_report(p)
    assert rep.healthy
    assert rep.total_rows == 0


# ---------------------------------------------------------------------------
# repair_orphans
# ---------------------------------------------------------------------------

def test_repair_orphans_noop_on_healthy_store(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        live={LIVE: [("seg-live", 5)]},
    )
    result = ei.repair_orphans(store, dry_run=False, make_backup=True)
    assert result.clean
    assert result.recovered_rows == 0
    assert result.backup_path is None  # no backup on a no-op
    assert ei.orphan_report(store).orphaned_rows == 0


def test_repair_orphans_dry_run_is_write_free(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        live={LIVE: [("seg-live", 1)]},
        orphan={ORPHAN: [("seg-orph", 12)]},
    )
    before = ei.orphan_report(store)
    result = ei.repair_orphans(store, dry_run=True, make_backup=True)
    assert not result.clean
    assert result.recovered_rows == 12
    assert result.backup_path is None  # dry-run never backs up
    assert result.error is None
    assert _count_backups(store) == 0
    # Store untouched.
    after = ei.orphan_report(store)
    assert after.orphaned_rows == before.orphaned_rows == 12


def test_repair_orphans_apply_recovers_and_is_idempotent(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        live={LIVE: [("seg-live", 1)]},
        orphan={ORPHAN: [("seg-orph", 12)]},
    )
    result = ei.repair_orphans(store, dry_run=False, make_backup=True)
    assert not result.clean
    assert result.recovered_rows == 12
    assert result.backup_path is not None and result.backup_path.exists()
    assert result.repointed_collections.get(ORPHAN) == LIVE

    # Orphans gone; the live collection now holds the recovered rows.
    rep = ei.orphan_report(store)
    assert rep.orphaned_rows == 0
    assert rep.live_row_counts.get(LIVE) == 13  # 1 seed + 12 recovered
    assert rep.total_rows == 13

    # Vector rows preserved — nothing was deleted.
    con = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    total = con.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
    con.close()
    assert total == 13

    # Idempotent: a second apply is a clean no-op.
    second = ei.repair_orphans(store, dry_run=False, make_backup=True)
    assert second.clean
    assert second.recovered_rows == 0
    assert ei.orphan_report(store).live_row_counts.get(LIVE) == 13


def test_repair_target_prefers_drawers_primary(tmp_path: Path) -> None:
    # Two live collections: the `*_drawers` primary (1 row) and a larger
    # `other` (10 rows). The orphan must be repointed onto the primary, not
    # the larger collection.
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        live={
            LIVE: [("seg-a", 1)],
            OTHER: [("seg-b", 10)],
        },
        orphan={ORPHAN: [("seg-orph", 5)]},
        names={LIVE: "memchorus_drawers", OTHER: "other"},
    )
    result = ei.repair_orphans(store, dry_run=False, make_backup=True)
    assert result.repointed_collections.get(ORPHAN) == LIVE
    rep = ei.orphan_report(store)
    assert rep.orphaned_rows == 0
    assert rep.live_row_counts.get(LIVE) == 6  # 1 + 5
    assert rep.live_row_counts.get(OTHER) == 10  # unchanged


def test_repair_no_live_target_reports_error(tmp_path: Path) -> None:
    # Orphans but no live collection at all -> nothing to repoint onto.
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        orphan={ORPHAN: [("seg-orph", 3)]},
    )
    result = ei.repair_orphans(store, dry_run=False, make_backup=True)
    assert result.error
    assert "no live collection" in result.error
    assert result.recovered_rows == 3


# ---------------------------------------------------------------------------
# fleet verdict
# ---------------------------------------------------------------------------

def _census_of(tmp_path: Path, **kwargs) -> dict[str, ei.ProfileCensus]:
    store = _make_store(tmp_path / "palace" / "chroma.sqlite3", **kwargs)
    return ei.collection_census({"default": store})


def test_fleet_verdict_skip_when_no_stores() -> None:
    status, problems = ei.fleet_verdict({})
    assert status == "skip"
    assert problems == []


def test_fleet_verdict_fail_on_orphans(tmp_path: Path) -> None:
    census = _census_of(tmp_path, live={LIVE: [("s", 1)]}, orphan={ORPHAN: [("o", 12)]})
    status, problems = ei.fleet_verdict(census)
    assert status == "fail"
    assert any("12 orphaned" in p for p in problems)


def test_fleet_verdict_warn_on_seed_only(tmp_path: Path) -> None:
    census = _census_of(tmp_path, live={LIVE: [("s", 1)]})
    status, problems = ei.fleet_verdict(census)
    assert status == "warn"
    assert any("seed" in p for p in problems)


def test_fleet_verdict_pass_when_healthy(tmp_path: Path) -> None:
    census = _census_of(tmp_path, live={LIVE: [("s", 5)]})
    status, problems = ei.fleet_verdict(census)
    assert status == "pass"
    assert problems == []


def test_fleet_verdict_fail_on_zero_rows(tmp_path: Path) -> None:
    # A live collection with zero rows (provisioned, empty) -> FAIL.
    census = _census_of(tmp_path, live={LIVE: [("s", 0)]})
    status, problems = ei.fleet_verdict(census)
    assert status == "fail"


# ---------------------------------------------------------------------------
# doctor gate (check_embedding_collection_count)
# ---------------------------------------------------------------------------

@pytest.fixture
def _stores(monkeypatch: pytest.MonkeyPatch):
    """Patch ``collection_isolation.discover_stores`` to a test fleet so the
    doctor gate is deterministic (does not read the real profiles)."""

    def _set(fleet: dict[str, Path]) -> None:
        monkeypatch.setattr(
            "memchorus.collection_isolation.discover_stores",
            lambda: dict(fleet),
        )

    return _set


def test_check_gate_fail_on_orphans(
    tmp_path: Path, _stores,
) -> None:
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        live={LIVE: [("s", 1)]},
        orphan={ORPHAN: [("o", 12)]},
    )
    _stores({"default": store})
    import memchorus.install_doctor as id_
    chk = id_.check_embedding_collection_count()
    assert chk.status == id_.FAIL
    assert "orphaned" in chk.message


def test_check_gate_warn_on_seed_only(
    tmp_path: Path, _stores,
) -> None:
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        live={LIVE: [("s", 1)]},
    )
    _stores({"default": store})
    import memchorus.install_doctor as id_
    chk = id_.check_embedding_collection_count()
    assert chk.status == id_.WARN


def test_check_gate_pass_when_healthy(
    tmp_path: Path, _stores,
) -> None:
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        live={LIVE: [("s", 5)]},
    )
    _stores({"default": store})
    import memchorus.install_doctor as id_
    chk = id_.check_embedding_collection_count()
    assert chk.status == id_.PASS


def test_check_gate_in_run_checks() -> None:
    import inspect

    import memchorus.install_doctor as id_
    assert "check_embedding_collection_count" in inspect.getsource(id_.run_checks)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_dry_run_then_apply(
    tmp_path: Path, _stores, capsys: pytest.CaptureFixture,
) -> None:
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        live={LIVE: [("s", 1)]},
        orphan={ORPHAN: [("o", 12)]},
    )
    _stores({"default": store})

    # Dry-run (default): exit 1 (orphans remain), JSON reports them.
    rc = ei.main(["--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["status"] == "fail"
    assert out["applied"] is False
    assert ei.orphan_report(store).orphaned_rows == 12

    # Apply: exit 0, orphans cleared, a backup was made.
    rc2 = ei.main(["--apply", "--json"])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0
    assert out2["status"] == "pass"
    assert out2["applied"] is True
    assert ei.orphan_report(store).orphaned_rows == 0


def test_cli_exit_zero_on_healthy(
    tmp_path: Path, _stores,
) -> None:
    store = _make_store(
        tmp_path / "palace" / "chroma.sqlite3",
        live={LIVE: [("s", 5)]},
    )
    _stores({"default": store})
    assert ei.main([]) == 0


def test_cli_profile_filter(
    tmp_path: Path, _stores,
) -> None:
    good = _make_store(tmp_path / "good" / "chroma.sqlite3", live={LIVE: [("s", 5)]})
    bad = _make_store(
        tmp_path / "bad" / "chroma.sqlite3",
        live={LIVE: [("s", 1)]},
        orphan={ORPHAN: [("o", 3)]},
    )
    _stores({"default": good, "oracle": bad})

    # Selecting only the healthy profile -> pass.
    assert ei.main(["--profile", "default"]) == 0
    # Selecting the broken profile -> fail.
    assert ei.main(["--profile", "oracle"]) == 1


# ---------------------------------------------------------------------------
# fleet-level "verified across all profile palaces" (acceptance criterion)
# ---------------------------------------------------------------------------

def test_repair_across_all_profiles_is_clean(tmp_path: Path) -> None:
    """Apply repair to a mixed fleet (healthy + orphan + seed-only) and assert
    the post-repair census has zero orphans everywhere, with real data intact."""
    fleet = {}
    fleet["alpha"] = _make_store(
        tmp_path / "alpha" / "chroma.sqlite3", live={LIVE: [("s", 5)]}
    )
    fleet["beta"] = _make_store(
        tmp_path / "beta" / "chroma.sqlite3",
        live={LIVE: [("s", 1)]},
        orphan={ORPHAN: [("o", 12)]},
    )
    fleet["gamma"] = _make_store(
        tmp_path / "gamma" / "chroma.sqlite3", live={LIVE: [("s", 1)]}
    )

    census = ei.collection_census(fleet)
    status, _ = ei.fleet_verdict(census)
    assert status == "fail"  # beta has orphans before repair

    for profile, store in fleet.items():
        if census[profile].report.orphaned_rows:
            ei.repair_orphans(store, dry_run=False, make_backup=True)

    after = ei.collection_census(fleet)
    for profile in fleet:
        assert after[profile].report.orphaned_rows == 0, profile
    # alpha's 5 rows and beta's 13 rows are preserved.
    assert after["alpha"].report.live_row_counts.get(LIVE) == 5
    assert after["beta"].report.live_row_counts.get(LIVE) == 13
    status2, _ = ei.fleet_verdict(after)
    assert status2 in ("pass", "warn")  # gamma is seed-only -> warn, no orphans
