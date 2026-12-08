"""Unified palace-store state detection + repair (issues #358, #364, #369).

Root cause (shared by all three issues)
---------------------------------------

The profile init path — :func:`memchorus.auto_init.cli_main` →
:func:`memchorus.auto_provision.ensure_standard_collections` → mempalace's
``get_backend("chroma").get_or_create_collection`` — is *best-effort*: it
swallows backend errors and never verifies that a **valid** ChromaDB actually
materialised at the canonical leaf::

    <home>/.mempalace/palace/chroma.sqlite3

As a result three legacy broken states can persist *undetected* after a
"profile" is marked ready:

``dir_as_db``   (issue #369)
    The leaf path ``.../palace/chroma.sqlite3`` exists as a **directory**
    containing the real SQLite file (ChromaDB wrote the DB *inside* a
    directory that was itself named ``chroma.sqlite3``).  The code resolves
    the leaf as a file, so ``sqlite3`` / the backend cannot open it as a DB.
    Profiles affected on this fleet: oracle, glaux_full_tmp,
    bubo_test_07217ee7.

``absent``      (issue #364)
    The leaf (and often the whole ``.mempalace`` tree) was never created —
    either init never ran for the profile or provisioning was skipped
    (mempalace backend not importable in that interpreter).  Profile affected:
    cthugtha.

``fake_sqlite`` (issue #358)
    A tiny placeholder file (e.g. an 11-byte ``fake-sqlite`` sentinel) sits at
    the leaf in place of a real database.  ``sqlite3.connect`` succeeds
    lazily but the file is not a database ("file is not a database").

This module gives the init path, the doctor, and operators one place to
:class:`classify` a profile's store, :func:`heal` it (promoting a nested real
DB, removing a placeholder, or provisioning a missing one), and :func:`verify`
the result.  It reuses :func:`memchorus.auto_provision.ensure_standard_collections`
so the provisioned collection set stays the single source of truth.
"""
from __future__ import annotations

import shutil
import sqlite3
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import List, Optional

# The canonical DB file name inside a palace.  ChromaDB names its primary
# SQLite file this; the palace *directory* is its parent.
CHROMA_DB_NAME = "chroma.sqlite3"

# WAL / sidecar files that must travel with the promoted DB (issue #369).
_DB_SIDECAR_SUFFIXES = ("-wal", "-shm")


class StoreState(str, Enum):
    """Classification of a profile's palace store.

    ``healthy``      valid ChromaDB at the canonical leaf.
    ``dir_as_db``    leaf is a directory wrapping the real DB (issue #369).
    ``fake_sqlite``  placeholder file, not a real database (issue #358).
    ``corrupt``      a real SQLite file that is missing the Chroma schema.
    ``absent``       no DB at the canonical leaf at all (issue #364).
    """

    HEALTHY = "healthy"
    DIR_AS_DB = "dir_as_db"
    FAKE_SQLITE = "fake_sqlite"
    CORRUPT = "corrupt"
    ABSENT = "absent"


@dataclass
class StoreReport:
    """Outcome of :func:`classify` for one profile."""

    profile: str
    leaf: Path
    state: StoreState
    detail: str = ""
    collections: List[str] = field(default_factory=list)

    @property
    def healthy(self) -> bool:
        return self.state is StoreState.HEALTHY


@dataclass
class HealReport:
    """Outcome of :func:`heal` for one profile."""

    profile: str
    leaf: Path
    before: StoreState
    after: StoreState
    ok: bool
    actions: List[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def healed(self) -> bool:
        return self.after is StoreState.HEALTHY


# ── path resolution ──────────────────────────────────────────────────────────

def profile_home(profile: Optional[str]) -> Path:
    """Resolve a profile's home directory (shared with the rest of the package)."""
    from memchorus.hermes_home import profile_home as _profile_home
    return Path(_profile_home(profile))


def palace_dir(profile: Optional[str]) -> Path:
    """The profile's canonical palace directory (``<home>/.mempalace/palace``)."""
    return profile_home(profile) / ".mempalace" / "palace"


def canonical_leaf(profile: Optional[str]) -> Path:
    """The canonical ChromaDB leaf (``<palace>/chroma.sqlite3``)."""
    return palace_dir(profile) / CHROMA_DB_NAME


# ── low-level predicates ─────────────────────────────────────────────────────

def _header_is_sqlite(p: Path) -> bool:
    """True if the first 16 bytes are the SQLite file-format header."""
    try:
        with p.open("rb") as fh:
            return fh.read(16).startswith(b"SQLite format 3")
    except OSError:
        return False


def _openable_collections(p: Path) -> Optional[List[str]]:
    """Return the collection names in a readable ChromaDB, else ``None``.

    Distinguishes "valid DB" (a list, possibly empty) from "not a database /
    not openable" (``None``).  Read-only, never mutates the file.
    """
    uri = f"file:{p}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return None
    try:
        tables = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if "collections" not in tables:
            return []
        rows = con.execute("SELECT name FROM collections ORDER BY name")
        return [row[0] for row in rows]
    except sqlite3.Error:
        return None
    finally:
        con.close()


def _looks_like_placeholder(p: Path) -> bool:
    """True for the known non-database placeholder sentinels (issue #358)."""
    try:
        size = p.stat().st_size
    except OSError:
        return True
    if size > 4096:  # a real DB is always larger than a short sentinel
        return False
    try:
        blob = p.read_bytes()
    except OSError:
        return True
    text = blob.lower()
    return b"fake-sqlite" in text or b"placeholder" in text or not blob


# ── classify ─────────────────────────────────────────────────────────────────

def classify(profile: Optional[str] = None,
             leaf: Optional[Path] = None) -> StoreReport:
    """Classify a profile's palace store into one of :class:`StoreState`.

    Parameters
    ----------
    profile :
        Profile slug (default: active-profile resolution).
    leaf :
        Optional explicit leaf path (used by tests and the doctor).
    """
    leaf = Path(leaf) if leaf is not None else canonical_leaf(profile)
    prof = (profile or "").strip() or "default"

    if leaf.is_dir():
        nested = _find_nested_db(leaf)
        detail = (
            f"leaf is a directory (issue #369); nested real DB: {nested or 'none found'}"
        )
        return StoreReport(prof, leaf, StoreState.DIR_AS_DB, detail)

    if not leaf.exists():
        return StoreReport(
            prof, leaf, StoreState.ABSENT,
            f"no DB at {leaf} (issue #364); palace dir = {leaf.parent}",
        )

    if not leaf.is_file():
        return StoreReport(prof, leaf, StoreState.CORRUPT, "neither file nor directory")

    if not _header_is_sqlite(leaf):
        return StoreReport(
            prof, leaf, StoreState.FAKE_SQLITE,
            f"not a SQLite database ({leaf.stat().st_size} bytes; issue #358)",
        )

    collections = _openable_collections(leaf)
    if collections is None:
        return StoreReport(prof, leaf, StoreState.CORRUPT, "SQLite header but DB not openable")
    return StoreReport(prof, leaf, StoreState.HEALTHY,
                       f"valid ChromaDB; collections={collections}", collections)


def _find_nested_db(d: Path) -> Optional[Path]:
    """Find the real SQLite DB inside a ``dir_as_db`` leaf (issue #369).

    Prefers a child literally named ``chroma.sqlite3`` that is a valid DB;
    falls back to any valid SQLite file under the directory.
    """
    preferred = d / CHROMA_DB_NAME
    if preferred.is_file() and _header_is_sqlite(preferred):
        return preferred
    for cand in sorted(d.rglob("*.sqlite3")):
        if cand.is_file() and _header_is_sqlite(cand):
            return cand
    return None


# ── heal ─────────────────────────────────────────────────────────────────────

def _promote_dir_as_db(d: Path) -> List[str]:
    """Promote the contents of a ``dir_as_db`` leaf up to the canonical layout.

    ``<palace>/chroma.sqlite3/`` (a directory) is converted to
    ``<palace>/chroma.sqlite3`` (a file) by moving the nested real DB to the
    leaf path and hoisting any sibling ChromaDB sidecars (hnsw uuid dirs,
    ``-wal``/``-shm``) into the palace directory, then removing the empty
    wrapper directory.

    Returns a list of human-readable actions taken.
    """
    parent = d.parent
    actions: List[str] = []

    # 1. Identify the real DB inside the wrapper.
    real_db = _find_nested_db(d)
    if real_db is None:
        raise FileNotFoundError(
            f"dir_as_db leaf {d} contains no valid SQLite file — cannot promote"
        )

    # 2. Move the real DB (and any sidecars that sit next to it) out of the
    #    wrapper, through a temp path so we can overwrite the leaf path.
    db_tmp = parent / f".{CHROMA_DB_NAME}.promote-tmp"
    if db_tmp.exists():
        db_tmp.unlink()
    shutil.move(str(real_db), str(db_tmp))
    actions.append(f"moved nested DB {real_db} → {db_tmp}")

    for suffix in _DB_SIDECAR_SUFFIXES:
        side = real_db.parent / (real_db.name + suffix)
        if side.is_file():
            dst = parent / (real_db.name + suffix)
            if dst.exists():
                dst.unlink()
            shutil.move(str(side), str(dst))
            actions.append(f"moved sidecar {side.name} → {parent / side.name}")

    # 3. Hoist any remaining top-level entries (hnsw uuid dirs, etc.).
    for entry in sorted(d.iterdir()):
        if entry == real_db or (entry.parent != d):
            continue
        dst = parent / entry.name
        if dst.exists():
            # Collision: a palace-level entry of the same name already exists.
            # The hoisted (nested) one is the one that belongs to this DB.
            _remove(dst)
        shutil.move(str(entry), str(dst))
        actions.append(f"hoisted {entry.name} → {parent / entry.name}")

    # 4. Remove the now-empty wrapper directory.
    if d.exists() and not _dir_is_empty(d):
        # Defensive: if leftovers remain, archive them rather than lose data.
        archive = parent / f"{d.name}.promoted-{_ts()}"
        shutil.move(str(d), str(archive))
        actions.append(f"wrapper not empty after promote — archived to {archive}")
    else:
        _remove(d)
        actions.append("removed empty wrapper directory")

    # 5. Settle the promoted DB onto the canonical leaf.
    final_leaf = parent / CHROMA_DB_NAME
    if final_leaf.exists():
        _remove(final_leaf)
    shutil.move(str(db_tmp), str(final_leaf))
    actions.append(f"settled promoted DB onto leaf {final_leaf}")
    return actions


def _dir_is_empty(d: Path) -> bool:
    try:
        next(d.iterdir())
        return False
    except StopIteration:
        return True
    except OSError:
        return True


def _remove(p: Path) -> None:
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    elif p.exists() or p.is_symlink():
        p.unlink()


def _ts() -> str:
    import time
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime())


def _provision(profile: str, palace_root: Optional[Path] = None) -> List[str]:
    """Run the standard collection provisioning (reuses auto_provision).

    When ``palace_root`` is given it is forwarded as the raw palace root so
    provisioning lands at the *leaf's own* palace directory — this is what makes
    non-canonical leaves (e.g. the legacy no-dot ``~/.hermes/mempalace`` orphan,
    issue #358) provision where they belong instead of defaulting to the
    "default" profile's store.
    """
    from memchorus.auto_provision import ensure_standard_collections
    ensured, counts, backend = ensure_standard_collections(
        profile=profile, data_dir=str(palace_root) if palace_root else None
    )
    return [
        f"provisioned {name} (rows={counts.get(name)})" for name in ensured
    ]


def heal(profile: Optional[str] = None,
         dry_run: bool = False,
         leaf: Optional[Path] = None) -> HealReport:
    """Bring a profile's palace store to a healthy state.

    Strategy per state:

    * ``healthy``     → no-op.
    * ``absent``      → provision the standard collections (creates the DB).
    * ``fake_sqlite`` → remove the placeholder, then provision.
    * ``dir_as_db``   → **promote** the nested real DB to the canonical leaf
                        (data preserved), then ensure the standard collections
                        exist in it.
    * ``corrupt``     → back up the bad file, then provision fresh.

    ``dry_run=True`` classifies and reports the planned action without writing.
    """
    before = classify(profile=profile, leaf=leaf)
    prof = before.profile
    lf = before.leaf
    actions: List[str] = []

    if dry_run:
        plan = _plan_action(before.state)
        return HealReport(prof, lf, before.state, before.state, False,
                          [f"[dry-run] would: {plan}"], dry_run=True)

    if before.state is StoreState.HEALTHY:
        return HealReport(prof, lf, before.state, before.state, True,
                          ["already healthy — no-op"])

    if before.state is StoreState.ABSENT:
        actions += _provision(prof, lf.parent)
    elif before.state is StoreState.FAKE_SQLITE:
        actions.append(f"removed placeholder {lf} ({lf.stat().st_size} bytes)")
        _remove(lf)
        actions += _provision(prof, lf.parent)
    elif before.state is StoreState.DIR_AS_DB:
        actions += _promote_dir_as_db(lf)
        # The promoted DB may be empty of the standard set; ensure it exists.
        actions += _provision(prof, lf.parent)
    elif before.state is StoreState.CORRUPT:
        backup = lf.with_name(f"{lf.name}.corrupt-{_ts()}")
        _remove(backup)
        shutil.move(str(lf), str(backup))
        actions.append(f"backed up corrupt store → {backup}")
        actions += _provision(prof, lf.parent)
    else:  # pragma: no cover - classify is exhaustive
        raise ValueError(f"unexpected store state: {before.state}")

    after = classify(profile=profile, leaf=leaf)
    ok = after.state is StoreState.HEALTHY
    if not ok:
        actions.append(
            f"post-heal state is {after.state.value}: {after.detail}"
        )
    return HealReport(prof, lf, before.state, after.state, ok, actions)


def _plan_action(state: StoreState) -> str:
    return {
        StoreState.HEALTHY: "no-op (already healthy)",
        StoreState.ABSENT: "provision standard collections (create DB)",
        StoreState.FAKE_SQLITE: "remove placeholder + provision standard collections",
        StoreState.DIR_AS_DB: "promote nested real DB to canonical leaf + ensure collections",
        StoreState.CORRUPT: "back up corrupt store + provision fresh",
    }[state]


# ── verify ───────────────────────────────────────────────────────────────────

def verify(profile: Optional[str] = None,
           leaf: Optional[Path] = None) -> StoreReport:
    """Verify the store is healthy; returns the :class:`StoreReport`.

    A store is healthy iff the canonical leaf is a real, openable ChromaDB.
    The collection set is reported so the caller can assert specific names.
    """
    report = classify(profile=profile, leaf=leaf)
    if report.state is not StoreState.HEALTHY:
        return report
    # Re-open read-only and run a real query to prove the DB serves reads.
    lf = report.leaf
    try:
        con = sqlite3.connect(f"file:{lf}?mode=ro", uri=True)
        n_collections = con.execute(
            "SELECT COUNT(*) FROM collections").fetchone()[0]
        n_docs = 0
        try:
            n_docs = con.execute(
                "SELECT COALESCE(SUM(count), 0) FROM collections"
            ).fetchone()[0]
        except sqlite3.OperationalError:
            # No 'count' column in this schema version — not an error for health.
            n_docs = -1
        con.close()
        report.detail = (
            f"valid ChromaDB; {n_collections} collection(s), "
            f"~{n_docs} doc(s); collections={report.collections}"
        )
    except sqlite3.Error as exc:
        report.state = StoreState.CORRUPT
        report.detail = f"DB opened but query failed: {exc}"
    return report


def all_profiles(hermes_home: Optional[Path] = None) -> List[str]:
    """List all known profile slugs (default + any under ``profiles/``)."""
    from memchorus.hermes_home import hermes_home as _home
    base = Path(hermes_home) if hermes_home else Path(_home())
    slugs: List[str] = ["default"]
    profiles_dir = base / "profiles"
    if profiles_dir.is_dir():
        for entry in sorted(profiles_dir.iterdir()):
            if entry.is_dir() and not entry.name.startswith("."):
                slugs.append(entry.name)
    return slugs
