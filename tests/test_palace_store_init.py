"""Regression tests for the ChromaDB init bugs (issues #358, #364, #369).

Three related init-robustness failures were filed:

* **#358** — the profile installer left an 11-byte ``fake-sqlite`` placeholder
  file where the ChromaDB should be (a *file* that is not a SQLite database).
* **#364** — a profile's palace was never initialized (absent) — no DB at the
  canonical leaf at all.
* **#369** — the init created ``chroma.sqlite3`` as a *directory* containing
  the real DB (a dir shadowing the DB filename), on several profiles.

The shared fix lives in :mod:`memchorus.palace_store` — one classifier that
recognizes every store state, and one healer that drives any broken state to a
valid ChromaDB at the canonical leaf.  This module pins that behavior:

* :func:`classify` detects all five states (absent / fake-sqlite / dir-as-DB /
  corrupt / healthy).
* :func:`heal` repairs each broken state, *preserving* any existing documents,
  and leaves a valid file at the leaf (never a directory, never a placeholder).
* the fresh-bootstrap path (``ensure_standard_collections``) yields a **file**
  at the canonical leaf — the direct regression for #369's dir-as-DB and #358's
  placeholder — with the full standard collection set present.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from memchorus import palace_store as ps
from memchorus.auto_provision import (
    ensure_standard_collections,
    expected_collections,
    resolve_palace_path,
)

SQLITE_MAGIC = b"SQLite format 3\x00"
# A file that has a valid SQLite header but an invalid page size: it passes the
# header check yet cannot be opened as a database -> CORRUPT (distinct from a
# pure placeholder that lacks the header entirely).
CORRUPT_HEADER = SQLITE_MAGIC + b"\xff\xff" + b"\x00" * 200
STANDARD_SET = set(expected_collections())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _is_sqlite_file(p: Path) -> bool:
    if not p.is_file():
        return False
    with open(p, "rb") as fh:
        return fh.read(16) == SQLITE_MAGIC


def _collection_names(p: Path) -> list[str]:
    if not p.is_file():
        return []
    con = sqlite3.connect(str(p))
    try:
        rows = con.execute("select name from collections").fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    return sorted(r[0] for r in rows)


def _make_real_db(palace_dir: Path) -> Path:
    """Create a real ChromaDB (a FILE) at ``<palace_dir>/chroma.sqlite3``."""
    import chromadb

    palace_dir.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(palace_dir))
    client.get_or_create_collection("memchorus_drawers")
    client.close()  # type: ignore[attr-defined]  # not in chromadb 1.5.x stubs; exists at runtime
    return palace_dir / "chroma.sqlite3"


def _leaf(tmp_path: Path, sub: str = "palace") -> Path:
    return tmp_path / sub / "chroma.sqlite3"


# ---------------------------------------------------------------------------
# classify() — every store state is detected
# ---------------------------------------------------------------------------
class TestClassify:
    def test_absent(self, tmp_path):
        assert ps.classify(leaf=_leaf(tmp_path)).state is ps.StoreState.ABSENT

    def test_fake_sqlite_placeholder(self, tmp_path):
        leaf = _leaf(tmp_path)
        leaf.parent.mkdir(parents=True)
        leaf.write_bytes(b"fake-sqlite")
        c = ps.classify(leaf=leaf)
        assert c.state is ps.StoreState.FAKE_SQLITE

    def test_dir_as_db(self, tmp_path):
        leaf = _leaf(tmp_path)
        leaf.mkdir(parents=True)  # leaf is a DIRECTORY
        c = ps.classify(leaf=leaf)
        assert c.state is ps.StoreState.DIR_AS_DB

    def test_healthy(self, tmp_path):
        leaf = _make_real_db(_leaf(tmp_path).parent)
        assert ps.classify(leaf=leaf).state is ps.StoreState.HEALTHY

    def test_corrupt_has_sqlite_header_but_unopenable(self, tmp_path):
        """CORRUPT: a file that *passes* the SQLite header check but cannot be
        opened as a database — distinct from FAKE_SQLITE (no header at all)."""
        leaf = _leaf(tmp_path)
        leaf.parent.mkdir(parents=True)
        leaf.write_bytes(CORRUPT_HEADER)
        c = ps.classify(leaf=leaf)
        assert c.state is ps.StoreState.CORRUPT


# ---------------------------------------------------------------------------
# heal() — every broken state is driven to a valid ChromaDB
# ---------------------------------------------------------------------------
class TestHeal:
    def test_dir_as_db_promotes_nested_and_provisions(self, tmp_path):
        leaf = _leaf(tmp_path)
        _make_real_db(leaf)  # nested DB inside a dir named chroma.sqlite3
        assert leaf.is_dir()
        assert ps.classify(leaf=leaf).state is ps.StoreState.DIR_AS_DB

        r = ps.heal(dry_run=False, leaf=leaf)
        assert r.ok, r.actions
        assert leaf.is_file(), "leaf must be a file after heal"
        assert _is_sqlite_file(leaf)
        names = set(_collection_names(leaf))
        assert STANDARD_SET <= names, f"missing standard set: {names}"
        assert ps.verify(leaf=leaf).state is ps.StoreState.HEALTHY

    def test_dir_as_db_empty_nested_db(self, tmp_path):
        """Real-world #369: the nested DB is empty (schema only); heal promotes
        it and provisions the full standard set."""
        import chromadb

        leaf = _leaf(tmp_path)
        leaf.mkdir(parents=True)
        chromadb.PersistentClient(path=str(leaf)).close()  # type: ignore[attr-defined]
        assert leaf.is_dir()

        r = ps.heal(dry_run=False, leaf=leaf)
        assert r.ok
        assert leaf.is_file()
        assert _is_sqlite_file(leaf)
        assert STANDARD_SET <= set(_collection_names(leaf))
        assert ps.verify(leaf=leaf).state is ps.StoreState.HEALTHY

    def test_dir_as_db_preserves_existing_documents(self, tmp_path):
        """The critical data-preservation guarantee: a document already in the
        nested DB must survive the promote."""
        import chromadb

        leaf = _leaf(tmp_path)
        leaf.mkdir(parents=True)
        client = chromadb.PersistentClient(path=str(leaf))
        col = client.get_or_create_collection("memchorus_drawers")
        col.add(ids=["d1"], documents=["hello world"])
        client.close()  # type: ignore[attr-defined]
        assert leaf.is_dir()

        r = ps.heal(dry_run=False, leaf=leaf)
        assert r.ok

        # Re-open at the promoted location and read the document back.
        reopened = chromadb.PersistentClient(path=str(leaf.parent))
        c2 = reopened.get_collection("memchorus_drawers")
        assert c2.count() == 1
        assert c2.get(ids=["d1"])["documents"] == ["hello world"]

    def test_fake_sqlite_removed_and_provisioned(self, tmp_path):
        leaf = _leaf(tmp_path)
        leaf.parent.mkdir(parents=True)
        leaf.write_bytes(b"fake-sqlite")

        r = ps.heal(dry_run=False, leaf=leaf)
        assert r.ok
        assert leaf.is_file()
        assert _is_sqlite_file(leaf)
        assert "memchorus_drawers" in _collection_names(leaf)
        assert ps.verify(leaf=leaf).state is ps.StoreState.HEALTHY

    def test_absent_provisions(self, tmp_path):
        leaf = _leaf(tmp_path)
        leaf.parent.mkdir(parents=True)
        r = ps.heal(dry_run=False, leaf=leaf)
        assert r.ok
        assert leaf.is_file()
        assert _is_sqlite_file(leaf)
        assert ps.verify(leaf=leaf).state is ps.StoreState.HEALTHY

    def test_healthy_is_noop(self, tmp_path):
        leaf = _make_real_db(_leaf(tmp_path).parent)
        r = ps.heal(dry_run=False, leaf=leaf)
        assert r.ok
        # A healthy store is left untouched: no removal/promote/provision action.
        assert r.before is ps.StoreState.HEALTHY
        assert r.after is ps.StoreState.HEALTHY
        assert r.healed  # healed == "after is HEALTHY"
        assert not any(
            a.startswith(("removed", "promoted", "backed up", "provisioned"))
            for a in r.actions
        ), f"healthy store must not be mutated: {r.actions}"
        assert leaf.is_file()
        assert ps.verify(leaf=leaf).state is ps.StoreState.HEALTHY

    def test_dry_run_makes_no_changes(self, tmp_path):
        leaf = _leaf(tmp_path)
        leaf.parent.mkdir(parents=True)
        leaf.write_bytes(b"fake-sqlite")
        r = ps.heal(dry_run=True, leaf=leaf)
        assert not r.ok or r.healed  # classified, not repaired
        # dry-run must not have removed the placeholder
        assert leaf.is_file()
        assert leaf.read_bytes() == b"fake-sqlite"


# ---------------------------------------------------------------------------
# Fresh-bootstrap regression (#369 dir-collision + #358 placeholder)
# ---------------------------------------------------------------------------
class TestFreshBootstrap:
    def test_leaf_is_file_not_dir(self, tmp_path):
        """Issue #369 regression: a fresh bootstrap must create the canonical
        leaf as a FILE, never as a directory."""
        palace_root = tmp_path / "profiles" / "fresh" / ".mempalace" / "palace"
        palace_root.mkdir(parents=True)
        ensured, counts, backend = ensure_standard_collections(
            profile="fresh", data_dir=str(palace_root)
        )
        assert backend == "chroma"
        leaf = palace_root / "chroma.sqlite3"
        assert leaf.exists(), "bootstrap did not create the leaf"
        assert leaf.is_file(), f"leaf is not a file (dir-as-DB): {leaf}"
        assert not leaf.is_dir()
        assert _is_sqlite_file(leaf)

    def test_full_standard_set_present(self, tmp_path):
        palace_root = tmp_path / "profiles" / "fresh" / ".mempalace" / "palace"
        palace_root.mkdir(parents=True)
        ensured, counts, _ = ensure_standard_collections(
            profile="fresh", data_dir=str(palace_root)
        )
        names = set(_collection_names(palace_root / "chroma.sqlite3"))
        assert STANDARD_SET <= names, f"missing standard set: {names}"

    def test_not_a_fake_sqlite_placeholder(self, tmp_path):
        """Issue #358 regression: the leaf must be a real SQLite DB, never a
        placeholder."""
        palace_root = tmp_path / "p" / ".mempalace" / "palace"
        palace_root.mkdir(parents=True)
        ensure_standard_collections(profile="p", data_dir=str(palace_root))
        leaf = palace_root / "chroma.sqlite3"
        assert ps.classify(leaf=leaf).state is ps.StoreState.HEALTHY
        assert leaf.read_bytes()[:16] == SQLITE_MAGIC

    def test_resolve_palace_path_is_dir_not_file(self, tmp_path):
        """Root-cause invariant for #369: the bootstrap resolves the *palace
        root* (a directory), so the backend creates the file *inside* it — never
        the file path passed to makedirs (which is what produced the dir-as-DB).
        """
        palace_root = tmp_path / "prof" / ".mempalace" / "palace"
        palace_root.mkdir(parents=True)
        resolved = Path(resolve_palace_path(profile="prof", data_dir=str(palace_root)))
        assert resolved.name != "chroma.sqlite3", (
            f"resolve_palace_path returned the FILE: {resolved}"
        )

    def test_bootstrap_is_idempotent(self, tmp_path):
        """Running bootstrap twice must not break the store (get-or-create)."""
        palace_root = tmp_path / "profiles" / "idem" / ".mempalace" / "palace"
        palace_root.mkdir(parents=True)
        for _ in range(2):
            ensure_standard_collections(profile="idem", data_dir=str(palace_root))
        leaf = palace_root / "chroma.sqlite3"
        assert leaf.is_file()
        assert _is_sqlite_file(leaf)
        assert STANDARD_SET <= set(_collection_names(leaf))
        assert ps.verify(leaf=leaf).state is ps.StoreState.HEALTHY


# ---------------------------------------------------------------------------
# verify() — reads back the store and reports the standard set
# ---------------------------------------------------------------------------
class TestVerify:
    def test_verify_reports_collections(self, tmp_path):
        leaf = _make_real_db(_leaf(tmp_path).parent)
        leaf.parent.mkdir(parents=True, exist_ok=True)
        import chromadb

        client = chromadb.PersistentClient(path=str(leaf.parent))
        for name in ["memchorus_drawers", "memchorus_closets"]:
            client.get_or_create_collection(name)
        v = ps.verify(leaf=leaf)
        assert v.state is ps.StoreState.HEALTHY
        assert "memchorus_drawers" in v.collections
