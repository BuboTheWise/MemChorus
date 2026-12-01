"""Tests for :mod:`memchorus.collection_isolation` (issue #340).

Builds throwaway Chroma-compatible SQLite stores (the minimal set of tables the
module reads/writes) and exercises the census → plan → apply → verify pipeline:

- census reports collections with id / name / rows / segments;
- collision detection flags only cross-profile shared ids (never the
  well-known default database id);
- the keeper is the profile with the most rows in a colliding collection;
- dry run leaves stores untouched and reports the planned reassignments;
- apply repoints the non-keeper's collection id + segment ids in every
  referencing table, backs up the store, and is idempotent;
- ``ensure_profile_unique`` (the provisioning hook) makes the provisioned
  profile yield on any collision;
- the CLI returns the right exit codes and machine-readable JSON.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from memchorus import collection_isolation as ci

# A fixed, recognizable collision id shared by two profiles in the tests.
SHARED = "57ca2722-d572-41a4-9479-5ba5a9911e83"
UNIQ_A = "11111111-1111-1111-1111-111111111111"
UNIQ_B = "22222222-2222-2222-2222-222222222222"


# ---------------------------------------------------------------------------
# store builder
# ---------------------------------------------------------------------------

def _make_store(
    path: Path,
    collections: dict[str, list[tuple[str, int]]],
) -> Path:
    """Create a minimal Chroma-compatible SQLite store at *path*.

    ``collections`` maps ``collection_id -> [(segment_id, n_rows), ...]``.
    Also seeds the ``databases`` table with the well-known default database
    id so the "not a real collision" assertion has something to hold.
    """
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

        for cid, segs in collections.items():
            name = "mempalace_drawers" if cid == SHARED else f"col-{cid[:8]}"
            con.execute(
                "INSERT INTO collections (id, name) VALUES (?, ?)", (cid, name)
            )
            con.execute(
                "INSERT INTO collection_metadata "
                "(collection_id, key, string_value) VALUES (?, 'hnsw:space', ?)",
                (cid, "cosine"),
            )
            for seg_id, n_rows in segs:
                con.execute(
                    "INSERT INTO segments (id, collection) VALUES (?, ?)",
                    (seg_id, cid),
                )
                con.execute(
                    "INSERT INTO segment_metadata "
                    "(segment_id, key, string_value) VALUES (?, 'type', ?)",
                    (seg_id, "embedding"),
                )
                for i in range(n_rows):
                    con.execute(
                        "INSERT INTO embeddings (embedding_id, segment_id, data) "
                        "VALUES (?, ?, X'00')",
                        (f"{seg_id}-{i}", seg_id),
                    )
                con.execute(
                    "INSERT INTO max_seq_id "
                    "(collection, partition, shard, segment_id, last_seq_id) "
                    "VALUES (?, 0, 0, ?, 1)",
                    (cid, seg_id),
                )
        con.commit()
    finally:
        con.close()
    return path


def _ids_in(store: Path, table: str, column: str) -> set:
    con = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    try:
        return {r[0] for r in con.execute(f"SELECT {column} FROM {table}")}
    finally:
        con.close()


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def fleet(tmp_path: Path) -> dict[str, Path]:
    """Two profiles sharing collection id SHARED; alpha holds more rows.

    alpha (keeper):  SHARED with 3 rows  +  UNIQ_A (2 rows)
    beta  (yields):  SHARED with 1 row   +  UNIQ_B (2 rows)
    """
    a = _make_store(
        tmp_path / "alpha" / ".mempalace" / "palace" / "chroma.sqlite3",
        {
            SHARED: [("seg-a1", 2), ("seg-a2", 1)],
            UNIQ_A: [("seg-a3", 2)],
        },
    )
    b = _make_store(
        tmp_path / "beta" / ".mempalace" / "palace" / "chroma.sqlite3",
        {
            SHARED: [("seg-b1", 1)],
            UNIQ_B: [("seg-b2", 1), ("seg-b3", 1)],
        },
    )
    return {"alpha": a, "beta": b}


@pytest.fixture
def no_factory():
    """Deterministic fresh-id factory so assertions are stable."""
    counter = iter(range(1000))
    return lambda: f"9f000000-0000-4000-8000-{next(counter):012d}"


# ---------------------------------------------------------------------------
# census
# ---------------------------------------------------------------------------

class TestCensus:
    def test_scan_collections_reports_ids_names_rows(self, fleet):
        census = ci.scan_collections(fleet)
        assert set(census) == {"alpha", "beta"}
        alpha = {r.collection_id: r for r in census["alpha"]}
        assert alpha[SHARED].row_count == 3
        assert alpha[SHARED].collection_name == "mempalace_drawers"
        assert set(alpha[SHARED].segment_ids) == {"seg-a1", "seg-a2"}
        assert alpha[UNIQ_A].row_count == 2

    def test_missing_store_is_empty_not_error(self, tmp_path):
        ghost = {"ghost": tmp_path / "nope" / "chroma.sqlite3"}
        census = ci.scan_collections(ghost)
        assert census == {"ghost": []}


class TestCollisions:
    def test_flags_shared_id_only(self, fleet):
        census = ci.scan_collections(fleet)
        collisions = ci.find_collisions(census)
        # Only the shared id is a collision; the unique ones are not.
        assert set(collisions) == {SHARED}
        assert set(collisions[SHARED]) == {"alpha", "beta"}

    def test_default_database_id_never_flagged(self, fleet):
        # The default DB id lives in the `databases` table, not `collections`;
        # it must not appear as a collision even though it is identical in
        # every store.
        census = ci.scan_collections(fleet)
        collisions = ci.find_collisions(census)
        assert ci.DEFAULT_DATABASE_ID not in collisions
        for profs in collisions.values():
            assert ci.DEFAULT_DATABASE_ID not in profs

    def test_no_collision_when_ids_differ(self, tmp_path):
        s1 = _make_store(
            tmp_path / "p1" / "chroma.sqlite3", {UNIQ_A: [("s", 1)]}
        )
        s2 = _make_store(
            tmp_path / "p2" / "chroma.sqlite3", {UNIQ_B: [("s", 1)]}
        )
        census = ci.scan_collections({"p1": s1, "p2": s2})
        assert ci.find_collisions(census) == {}


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------

class TestPlanning:
    def test_keeper_is_most_rows(self, fleet, no_factory):
        census = ci.scan_collections(fleet)
        actions, keepers = ci.plan_reassignment(census, None, no_factory)
        # alpha (3 rows) keeps SHARED; beta (1 row) is reassigned.
        assert keepers[SHARED] == "alpha"
        assert len(actions) == 1
        act = actions[0]
        assert act.profile == "beta"
        assert act.collection_id == SHARED
        assert act.new_collection_id != SHARED
        # beta's segment under SHARED gets a fresh id; the mapping is 1:1.
        assert set(act.new_segment_ids) == {"seg-b1"}
        assert act.new_segment_ids["seg-b1"] != "seg-b1"
        assert act.row_count == 1

    def test_tie_breaks_lexicographically(self, no_factory):
        # Both profiles hold the same row count -> lexicographic first keeps.
        census = {
            "zed": [ci.CollectionRef("zed", SHARED, "c", 5, ("s",))],
            "ann": [ci.CollectionRef("ann", SHARED, "c", 5, ("s",))],
        }
        actions, keepers = ci.plan_reassignment(census, None, no_factory)
        assert keepers[SHARED] == "ann"
        assert [a.profile for a in actions] == ["zed"]

    def test_clean_census_yields_no_actions(self, no_factory):
        census = {
            "p": [ci.CollectionRef("p", UNIQ_A, "c", 1, ("s",))]
        }
        actions, keepers = ci.plan_reassignment(census, None, no_factory)
        assert actions == []
        assert keepers == {}


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------

class TestApply:
    def test_dry_run_leaves_stores_untouched(self, fleet, no_factory):
        result = ci.run_isolation(stores=fleet, dry_run=True,
                                  new_id_factory=no_factory)
        assert not result.clean
        assert result.collisions == {SHARED: ["alpha", "beta"]}
        # beta still carries the shared id (nothing written).
        assert SHARED in _ids_in(fleet["beta"], "collections", "id")
        assert "seg-b1" in _ids_in(fleet["beta"], "segments", "id")
        assert result.backup_paths == {}

    def test_apply_reassigns_non_keeper_only(self, fleet, no_factory):
        result = ci.run_isolation(stores=fleet, dry_run=False,
                                  new_id_factory=no_factory)
        assert result.error is None
        act = result.actions[0]
        assert act.profile == "beta"

        # beta's shared id is gone, replaced by the fresh one.
        beta_cols = _ids_in(fleet["beta"], "collections", "id")
        assert SHARED not in beta_cols
        assert act.new_collection_id in beta_cols

        # alpha (keeper) is untouched.
        assert SHARED in _ids_in(fleet["alpha"], "collections", "id")

        # beta's segment id under the reassigned collection is repointed in
        # every referencing table; the old one is gone.
        assert "seg-b1" not in _ids_in(fleet["beta"], "segments", "id")
        new_seg = act.new_segment_ids["seg-b1"]
        assert new_seg in _ids_in(fleet["beta"], "segments", "id")
        assert new_seg in _ids_in(fleet["beta"], "embeddings", "segment_id")
        assert new_seg in _ids_in(fleet["beta"], "max_seq_id", "segment_id")
        # collection_id column references follow along.
        assert act.new_collection_id in _ids_in(
            fleet["beta"], "collection_metadata", "collection_id")
        assert SHARED not in _ids_in(
            fleet["beta"], "collection_metadata", "collection_id")

        # A backup of beta's store was taken.
        assert "beta" in result.backup_paths
        assert result.backup_paths["beta"].exists()
        # alpha's store was not backed up (it was not modified).
        assert "alpha" not in result.backup_paths

    def test_apply_is_idempotent(self, fleet, no_factory):
        ci.run_isolation(stores=fleet, dry_run=False,
                         new_id_factory=no_factory)
        second = ci.run_isolation(stores=fleet, dry_run=True,
                                 new_id_factory=no_factory)
        assert second.collisions == {}
        assert second.actions == []
        assert second.clean

    def test_apply_preserves_row_counts(self, fleet, no_factory):
        before = {
            p: ci.collection_row_count(s, SHARED) for p, s in fleet.items()
        }
        assert before == {"alpha": 3, "beta": 1}
        ci.run_isolation(stores=fleet, dry_run=False,
                         new_id_factory=no_factory)
        # beta's rows survive under its new collection id.
        new_cid = next(
            c for c in _ids_in(fleet["beta"], "collections", "id")
            if c != SHARED and c != UNIQ_B
        )
        assert ci.collection_row_count(fleet["beta"], new_cid) == 1
        # alpha unchanged.
        assert ci.collection_row_count(fleet["alpha"], SHARED) == 3


# ---------------------------------------------------------------------------
# provisioning hook (ensure_profile_unique)
# ---------------------------------------------------------------------------

class TestEnsureProfileUnique:
    def _patch_discovery(self, monkeypatch, fleet):
        monkeypatch.setattr(ci, "discover_stores", lambda: dict(fleet))

    def test_provisioned_profile_yields_on_collision(
        self, fleet, monkeypatch, no_factory
    ):
        self._patch_discovery(monkeypatch, fleet)
        result = ci.ensure_profile_unique("beta", dry_run=False,
                                          new_id_factory=no_factory)
        assert result.error is None
        assert len(result.actions) == 1
        assert result.actions[0].profile == "beta"
        # beta no longer shares the id with the fleet.
        assert SHARED not in _ids_in(fleet["beta"], "collections", "id")
        # the rest of the fleet is untouched.
        assert SHARED in _ids_in(fleet["alpha"], "collections", "id")

    def test_provisioned_keeper_also_yields(self, fleet, monkeypatch,
                                            no_factory):
        # ensure_profile_unique has NO keeper rule: the provisioned profile
        # always yields. So even though alpha is the "keeper" under
        # run_isolation, provisioning alpha against a fleet that also holds
        # SHARED reassigns alpha's copy.
        self._patch_discovery(monkeypatch, fleet)
        result = ci.ensure_profile_unique("alpha", dry_run=False,
                                          new_id_factory=no_factory)
        assert len(result.actions) == 1
        assert result.actions[0].profile == "alpha"
        assert SHARED not in _ids_in(fleet["alpha"], "collections", "id")
        # beta (the other profile) is untouched.
        assert SHARED in _ids_in(fleet["beta"], "collections", "id")

    def test_dry_run_reports_without_writing(self, fleet, monkeypatch,
                                            no_factory):
        self._patch_discovery(monkeypatch, fleet)
        result = ci.ensure_profile_unique("beta", dry_run=True,
                                          new_id_factory=no_factory)
        assert len(result.actions) == 1
        # nothing written: beta still carries the shared id.
        assert SHARED in _ids_in(fleet["beta"], "collections", "id")
        assert result.backup_paths == {}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class TestCLI:
    def _patch_discovery(self, monkeypatch, fleet):
        monkeypatch.setattr(ci, "discover_stores", lambda: dict(fleet))

    def test_dry_run_reports_exit_1(self, fleet, monkeypatch, capsys):
        self._patch_discovery(monkeypatch, fleet)
        rc = ci.main(["--json"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 1  # collisions found, dry run
        assert out["clean"] is False
        assert out["collisions"] == {SHARED: ["alpha", "beta"]}
        assert out["dry_run"] is True

    def test_apply_exit_0_and_clean(self, fleet, monkeypatch, capsys):
        self._patch_discovery(monkeypatch, fleet)
        rc = ci.main(["--json", "--apply"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["error"] is None
        assert len(out["actions"]) == 1
        # a backup path was recorded for the modified profile
        assert "beta" in out["backup_paths"]

    def test_clean_fleet_exit_0(self, tmp_path, monkeypatch, capsys):
        s1 = _make_store(tmp_path / "p1" / "chroma.sqlite3", {UNIQ_A: [("s", 1)]})
        s2 = _make_store(tmp_path / "p2" / "chroma.sqlite3", {UNIQ_B: [("s", 1)]})
        monkeypatch.setattr(ci, "discover_stores", lambda: {"p1": s1, "p2": s2})
        rc = ci.main(["--json"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["clean"] is True
        assert out["collisions"] == {}

    def test_palace_dir_override(self, fleet, capsys):
        # Point --palace-dir straight at beta's store; the collision with the
        # (unscanned) alpha is invisible when only one store is in scope, so
        # this exercises the single-store path returning clean.
        rc = ci.main([
            "--palace-dir", str(fleet["beta"].parent.parent),
            "--profile", "beta",
            "--json",
        ])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["clean"] is True


# ---------------------------------------------------------------------------
# schema coverage of the repoint
# ---------------------------------------------------------------------------

class TestReassignRepointsAllTables:
    def test_every_referencing_table_updated(self, tmp_path, no_factory):
        store = _make_store(
            tmp_path / "s" / "chroma.sqlite3",
            {SHARED: [("seg-x", 2)]},
        )
        new_cid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        new_seg = "11111111-2222-4333-8444-555555555555"
        ci.reassign_collection(store, SHARED, new_cid, {"seg-x": new_seg})

        assert _ids_in(store, "collections", "id") == {new_cid}
        assert _ids_in(store, "collection_metadata", "collection_id") == {new_cid}
        assert _ids_in(store, "segments", "collection") == {new_cid}
        assert _ids_in(store, "segments", "id") == {new_seg}
        assert _ids_in(store, "segment_metadata", "segment_id") == {new_seg}
        assert _ids_in(store, "embeddings", "segment_id") == {new_seg}
        assert _ids_in(store, "max_seq_id", "segment_id") == {new_seg}
        # embedding rows are preserved (repointed, not deleted).
        con = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
        n = con.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
        con.close()
        assert n == 2

    def test_missing_max_seq_id_is_tolerated(self, tmp_path):
        store = tmp_path / "s" / "chroma.sqlite3"
        store.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(store))
        con.executescript(
            """
            CREATE TABLE collections (id TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE collection_metadata (collection_id TEXT, key TEXT,
                                              string_value TEXT);
            CREATE TABLE segments (id TEXT PRIMARY KEY, collection TEXT);
            CREATE TABLE segment_metadata (segment_id TEXT, key TEXT,
                                           string_value TEXT);
            CREATE TABLE embeddings (segment_id TEXT, embedding_id TEXT,
                                     data BLOB);
            """
        )
        con.execute(
            "INSERT INTO collections (id, name) VALUES (?, 'c')", (SHARED,)
        )
        con.execute(
            "INSERT INTO collection_metadata "
            "(collection_id, key, string_value) VALUES (?, 'k', 'v')", (SHARED,)
        )
        con.execute(
            "INSERT INTO segments (id, collection) VALUES (?, ?)",
            ("seg", SHARED),
        )
        con.execute(
            "INSERT INTO segment_metadata (segment_id, key, string_value) "
            "VALUES (?, 'k', 'v')", ("seg",),
        )
        con.execute(
            "INSERT INTO embeddings (segment_id, embedding_id, data) "
            "VALUES (?, 'e', X'00')", ("seg",),
        )
        con.commit()
        con.close()
        # No max_seq_id table — reassign must not raise.
        ci.reassign_collection(
            store, SHARED, "cccccccc-dddd-4eee-8fff-000000000000",
            {"seg": "abababab-cdcd-4efe-8faf-010101010101"},
        )
        assert _ids_in(store, "collections", "id") == {
            "cccccccc-dddd-4eee-8fff-000000000000"
        }
