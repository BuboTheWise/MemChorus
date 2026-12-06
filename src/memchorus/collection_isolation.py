"""Collection-identifier isolation (issue #340).

Root cause
----------
When a Hermes profile is created by cloning an existing one, the whole
``chroma.sqlite3`` store is copied wholesale. The clone therefore inherits
the *source's* collection and segment UUIDs verbatim. Two profiles that
share a ``chroma.sqlite3`` ancestor (or a common one) end up with **identical
collection ids**, and any resolution of "collection → data" that keys on the
uuid globally becomes ambiguous — a data-isolation failure.

This module delivers the three pieces #340 calls for:

1. **Provisioning-time guarantee** — :func:`ensure_profile_unique` checks a
   newly-provisioned profile's store against every other profile and
   reassigns any colliding collection/segment ids. Wired into
   ``memchorus-init`` (``auto_init.cli_main``) so a profile is never brought
   up sharing an id with the fleet.
2. **Verification** — :func:`run_isolation` in dry-run produces a
   cross-profile census of collection ids and reports every collision
   (``memchorus-collection-isolation --check``).
3. **Migration** — :func:`run_isolation` with ``dry_run=False`` reassigns
   colliding collection ids to fresh uuid4s (``memchorus-collection-isolation
   --apply``).

Safety properties (mirrors :mod:`memchorus.wing_migrate`)
---------------------------------------------------------
- dry-run is the default: read-only census, no writes, no backup;
- a backup (``chroma.sqlite3.bak-<ts>``) is taken before any apply;
- idempotent: a clean store is a no-op and a second apply changes nothing;
- **vectors and embedding rows are never rewritten** — only identifiers in
  ``collections`` / ``collection_metadata`` / ``segments`` /
  ``segment_metadata`` / ``embeddings`` / ``max_seq_id`` are repointed;
- a read-only census runs before any planning.

Why reassigning a collection id is safe
---------------------------------------
MemPalace resolves collections by **name inside a store**
(``get_collection("memchorus_drawers")``), not by the uuid. The uuid is
Chroma's internal identity and is only used for global uniqueness. So
changing the uuid (and the internal references to it) inside a single store
leaves every name-based code path working, while restoring cross-profile
uniqueness.

Scope note
----------
The Chroma ``databases`` table carries the well-known default database id
(:data:`DEFAULT_DATABASE_ID`), which is *intentionally* identical in every
store (it is a fixed constant, not a per-profile identity). Collision
detection keys on the ``collections`` table only, so that constant is never
flagged.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import hermes_home

__all__ = [
    "DEFAULT_DATABASE_ID",
    "CollectionRef",
    "ReassignAction",
    "IsolationResult",
    "known_profile_names",
    "profile_store_path",
    "discover_stores",
    "scan_collections",
    "find_collisions",
    "collection_row_count",
    "plan_reassignment",
    "reassign_collection",
    "run_isolation",
    "ensure_profile_unique",
    "main",
]

#: Chroma's well-known "default database" id. Present in every store and
#: intentionally identical across profiles — a fixed constant, not identity.
DEFAULT_DATABASE_ID = "00000000-0000-0000-0000-000000000000"

#: Tables + columns that reference a collection id or a segment id. These are
#: the *only* rows touched by :func:`reassign_collection` (identifier
#: repointing only — no embedding/vector data).
_COLLECTION_ID_COLS = (
    ("collections", "id"),
    ("collection_metadata", "collection_id"),
    ("segments", "collection"),
)
_SEGMENT_ID_COLS = (
    ("segment_metadata", "segment_id"),
    ("embeddings", "segment_id"),
    ("max_seq_id", "segment_id"),
)


# ---------------------------------------------------------------------------
# store discovery
# ---------------------------------------------------------------------------

def known_profile_names() -> List[str]:
    """Return the Hermes profile names present on this host, sorted.

    Reads ``<base_home>/profiles/`` for named profiles and always includes
    ``"default"``. Mirrors ``install_doctor._known_profile_names``.
    """
    base = hermes_home._base_home()
    profiles_dir = base / "profiles"
    names = {"default"}
    if profiles_dir.is_dir():
        for child in sorted(profiles_dir.iterdir()):
            if child.is_dir() and child.name != "default":
                names.add(child.name)
    return sorted(names)


def profile_store_path(profile: str) -> Path:
    """Return the canonical ``chroma.sqlite3`` path for *profile*.

    Resolves ``profile_home(profile)/.mempalace/palace/chroma.sqlite3``,
    falling back to the legacy one-level-deeper leaf
    (``.../.mempalace/chroma.sqlite3``) when that is what exists. Returns the
    canonical ``palace`` path even when no store exists yet (a fresh install
    is treated as an empty store by the census, not an error).
    """
    home = hermes_home.profile_home(profile)
    legacy = home / ".mempalace" / "chroma.sqlite3"
    if legacy.exists():
        return legacy
    return home / ".mempalace" / "palace" / "chroma.sqlite3"


def discover_stores() -> Dict[str, Path]:
    """Map every local profile to its ``chroma.sqlite3`` path.

    Profiles without a store on disk are still included (mapped to their
    canonical path) so the census reports them as empty rather than erroring.
    """
    return {p: profile_store_path(p) for p in known_profile_names()}


def legacy_global_stores() -> List[Path]:
    """Well-known legacy mempalace global store roots (pre-per-profile isolation).

    These are not profile stores, so :func:`discover_stores` does not include
    them — but they are exactly where the legacy ``mempalace_*`` collection
    names from issue #349 live (the shared global vector store from before
    per-profile palace isolation).  Only roots that actually exist with a
    ``chroma.sqlite3`` file are returned.
    """
    home = Path.home()
    candidates = [
        home / ".config" / "mempalace" / "palace",
        home / ".mempalace" / "palace",
    ]
    return [c for c in candidates if c.is_dir() and (c / "chroma.sqlite3").is_file()]


def _chroma_path(store: Path) -> Path:
    """Normalise a *store* that may be a dir or a direct sqlite path."""
    if store.name == "chroma.sqlite3":
        return store
    return store / "chroma.sqlite3"


# ---------------------------------------------------------------------------
# census (read-only)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CollectionRef:
    """One collection in one profile's store."""

    profile: str
    collection_id: str
    collection_name: str
    row_count: int
    segment_ids: Tuple[str, ...] = ()


def _open_ro(path: Path) -> Optional[sqlite3.Connection]:
    p = _chroma_path(path)
    if not p.exists():
        return None
    return sqlite3.connect(f"file:{p}?mode=ro", uri=True)


def scan_collections(
    stores: Optional[Dict[str, Path]] = None,
) -> Dict[str, List[CollectionRef]]:
    """Census every store: its collections with id, name, rows, segments.

    Returns ``{profile: [CollectionRef, ...]}``. A profile with no store (or
    an empty one) maps to ``[]``.
    """
    if stores is None:
        stores = discover_stores()
    census: Dict[str, List[CollectionRef]] = {}
    for profile, store in stores.items():
        con = _open_ro(store)
        if con is None:
            census[profile] = []
            continue
        try:
            cols = con.execute(
                "SELECT id, name FROM collections ORDER BY name"
            ).fetchall()
            refs: List[CollectionRef] = []
            for cid, name in cols:
                segs = [
                    r[0]
                    for r in con.execute(
                        "SELECT id FROM segments WHERE collection = ? ORDER BY id",
                        (cid,),
                    )
                ]
                if segs:
                    ph = ",".join("?" * len(segs))
                    rows = con.execute(
                        f"SELECT COUNT(*) FROM embeddings WHERE segment_id IN ({ph})",
                        segs,
                    ).fetchone()[0]
                else:
                    rows = 0
                refs.append(
                    CollectionRef(
                        profile=profile,
                        collection_id=cid,
                        collection_name=name,
                        row_count=rows,
                        segment_ids=tuple(segs),
                    )
                )
            census[profile] = refs
        finally:
            con.close()
    return census


def find_collisions(
    census: Dict[str, List[CollectionRef]],
) -> Dict[str, List[str]]:
    """Return ``{collection_id: [profiles...]}`` for ids shared by 2+ profiles.

    Only the ``collections`` table is considered, so the well-known default
    database id (which lives in the ``databases`` table) is never flagged.
    A profile that has the same id twice in one store is impossible (it is a
    primary key there), so every key here spans at least two distinct
    profiles.
    """
    by_id: Dict[str, set] = {}
    for profile, refs in census.items():
        for ref in refs:
            by_id.setdefault(ref.collection_id, set()).add(profile)
    return {
        cid: sorted(profs)
        for cid, profs in by_id.items()
        if len(profs) >= 2
    }


def collection_row_count(store: Path, collection_id: str) -> int:
    """Embedding rows belonging to *collection_id* in *store* (0 if absent)."""
    con = _open_ro(store)
    if con is None:
        return 0
    try:
        return con.execute(
            "SELECT COUNT(*) FROM embeddings e "
            "WHERE e.segment_id IN (SELECT id FROM segments WHERE collection = ?)",
            (collection_id,),
        ).fetchone()[0]
    finally:
        con.close()


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReassignAction:
    """One collection in one profile that must receive a fresh id."""

    profile: str
    collection_id: str          # the shared (old) id being replaced
    collection_name: str
    new_collection_id: str      # fresh uuid4
    new_segment_ids: Dict[str, str]   # old segment id -> fresh uuid4
    row_count: int

    def as_dict(self) -> Dict[str, Any]:
        return {
            "profile": self.profile,
            "collection_name": self.collection_name,
            "old_collection_id": self.collection_id,
            "new_collection_id": self.new_collection_id,
            "new_segment_ids": dict(self.new_segment_ids),
            "row_count": self.row_count,
        }


def plan_reassignment(
    census: Dict[str, List[CollectionRef]],
    collisions: Optional[Dict[str, List[str]]] = None,
    new_id_factory: Callable[[], Any] = uuid.uuid4,
) -> Tuple[List[ReassignAction], Dict[str, str]]:
    """Choose, per colliding id, which profile keeps it and which reassign.

    Keeper rule: the profile holding the **most rows** in that collection
    keeps the original id (the "primary" store); on a tie the lexicographic
    first profile name wins. Every other profile sharing that id is
    reassigned a fresh uuid4 (plus fresh uuid4s for its segments under that
    collection), so each store becomes globally unique.

    Returns ``(actions, keepers)`` where ``keepers`` maps
    ``collection_id -> keeper_profile`` (one entry per colliding id).
    """
    if collisions is None:
        collisions = find_collisions(census)
    # Index refs for fast keeper lookup.
    refs_by_id: Dict[str, Dict[str, CollectionRef]] = {}
    for profile, refs in census.items():
        for ref in refs:
            refs_by_id.setdefault(ref.collection_id, {})[profile] = ref

    actions: List[ReassignAction] = []
    keepers: Dict[str, str] = {}
    for cid in sorted(collisions):
        profs = collisions[cid]
        # Keeper = most rows, tie -> lexicographic first.
        def key(p: str) -> Tuple[int, str]:
            ref = refs_by_id.get(cid, {}).get(p)
            return (-(ref.row_count if ref else 0), p)
        keeper = min(profs, key=key)
        keepers[cid] = keeper
        name = refs_by_id[cid][keeper].collection_name
        for p in sorted(profs):
            if p == keeper:
                continue
            ref = refs_by_id[cid][p]
            actions.append(
                ReassignAction(
                    profile=p,
                    collection_id=cid,
                    collection_name=name,
                    new_collection_id=str(new_id_factory()),
                    new_segment_ids={
                        old_seg: str(new_id_factory())
                        for old_seg in ref.segment_ids
                    },
                    row_count=ref.row_count,
                )
            )
    return actions, keepers


# ---------------------------------------------------------------------------
# apply (identifier repointing only)
# ---------------------------------------------------------------------------

def reassign_collection(
    store: Path,
    old_col: str,
    new_col: str,
    seg_map: Dict[str, str],
) -> None:
    """Repoint a collection id (and its segment ids) inside *store*.

    Updates, within a single transaction:

    - ``collections.id``                 old_col -> new_col
    - ``collection_metadata.collection_id``
    - ``segments.collection``            old_col -> new_col
    - for each segment id in *seg_map*: ``segments.id``,
      ``segment_metadata.segment_id``, ``embeddings.segment_id``,
      ``max_seq_id.segment_id``

    Missing optional tables (``max_seq_id``) are skipped. No embedding/vector
    ``data`` is ever touched.
    """
    con = sqlite3.connect(str(_chroma_path(store)))
    try:
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        def _upd(table: str, column: str, old: str, new: str) -> None:
            if table in tables:
                con.execute(
                    f"UPDATE {table} SET {column} = ? WHERE {column} = ?",
                    (new, old),
                )
        for table, column in _COLLECTION_ID_COLS:
            _upd(table, column, old_col, new_col)
        for old_seg, new_seg in seg_map.items():
            _upd("segments", "id", old_seg, new_seg)
            for table, column in _SEGMENT_ID_COLS:
                _upd(table, column, old_seg, new_seg)
        con.commit()
    finally:
        con.close()


def _make_backup(store: Path) -> Path:
    p = _chroma_path(store)
    ts = time.strftime("%Y%m%d-%H%M%S")
    bak = p.with_name(f"{p.name}.bak-{ts}")
    n = 1
    while bak.exists():
        bak = p.with_name(f"{p.name}.bak-{ts}-{n}")
        n += 1
    shutil.copy2(p, bak)
    return bak


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------

@dataclass
class IsolationResult:
    dry_run: bool
    profiles_scanned: int
    collections_scanned: int
    collisions: Dict[str, List[str]] = field(default_factory=dict)
    keepers: Dict[str, str] = field(default_factory=dict)
    actions: List[ReassignAction] = field(default_factory=list)
    backup_paths: Dict[str, Path] = field(default_factory=dict)
    error: Optional[str] = None

    @property
    def clean(self) -> bool:
        return not self.collisions and not self.actions

    def as_dict(self) -> Dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "profiles_scanned": self.profiles_scanned,
            "collections_scanned": self.collections_scanned,
            "clean": self.clean,
            "collisions": {k: v for k, v in self.collisions.items()},
            "keepers": dict(self.keepers),
            "actions": [a.as_dict() for a in self.actions],
            "backup_paths": {k: str(v) for k, v in self.backup_paths.items()},
            "error": self.error,
        }

    def human_summary(self) -> str:
        if self.error:
            return f"collection isolation: ERROR — {self.error}"
        head = (
            f"Collection isolation "
            f"({self.profiles_scanned} profiles, "
            f"{self.collections_scanned} collections) — "
        )
        if not self.collisions:
            return head + "no cross-profile collection-id collisions."
        lines = [
            head + f"{len(self.collisions)} colliding collection id(s):"
        ]
        for cid, profs in self.collisions.items():
            keeper = self.keepers.get(cid)
            lines.append(
                f"  {cid} shared by {', '.join(profs)} — keeper: {keeper}"
            )
        if self.dry_run:
            lines.append(
                f"  dry run: {len(self.actions)} reassignment(s) planned, "
                f"nothing written. Re-run with --apply to fix."
            )
        else:
            lines.append(
                f"  applied {len(self.actions)} reassignment(s); "
                f"{len(self.backup_paths)} store(s) backed up."
            )
        return "\n".join(lines)


def run_isolation(
    profiles: Optional[List[str]] = None,
    dry_run: bool = True,
    make_backup: bool = True,
    stores: Optional[Dict[str, Path]] = None,
    new_id_factory: Callable[[], Any] = uuid.uuid4,
) -> IsolationResult:
    """Census + (optionally) repair cross-profile collection-id collisions.

    With ``dry_run=True`` (default) this is read-only: it reports collisions
    and the reassignments it *would* make. With ``dry_run=False`` it takes a
    backup of each affected store and reassigns the colliding ids.
    """
    if stores is None:
        stores = discover_stores()
    if profiles:
        stores = {p: stores[p] for p in profiles if p in stores}

    census = scan_collections(stores)
    collisions = find_collisions(census)
    collections_scanned = sum(len(v) for v in census.values())
    actions, keepers = plan_reassignment(census, collisions, new_id_factory)

    backup_paths: Dict[str, Path] = {}
    error: Optional[str] = None
    if not dry_run and actions:
        try:
            for action in actions:
                store = stores[action.profile]
                if make_backup and action.profile not in backup_paths:
                    backup_paths[action.profile] = _make_backup(store)
                reassign_collection(
                    store,
                    action.collection_id,
                    action.new_collection_id,
                    action.new_segment_ids,
                )
        except Exception as exc:  # noqa: BLE001 - surfaced in result.error
            error = f"{type(exc).__name__}: {exc}"

    return IsolationResult(
        dry_run=dry_run,
        profiles_scanned=len(stores),
        collections_scanned=collections_scanned,
        collisions=collisions,
        keepers=keepers,
        actions=actions,
        backup_paths=backup_paths,
        error=error,
    )


def ensure_profile_unique(
    profile: str,
    dry_run: bool = False,
    make_backup: bool = True,
    new_id_factory: Callable[[], Any] = uuid.uuid4,
) -> IsolationResult:
    """Provisioning-time guarantee: make *profile* unique vs the fleet.

    Scans *profile*'s store and, for every collection id it shares with any
    *other* profile, reassigns a fresh id to *profile*'s copy. The provisioned
    profile always yields on a collision (it is the newcomer), so after this
    runs no two profiles share a collection id.

    This is the hook wired into ``memchorus-init`` so a profile is never
    brought up colliding with the fleet (acceptance criterion 1 of #340).
    """
    stores = discover_stores()
    if profile not in stores:
        stores[profile] = profile_store_path(profile)
    my_store = stores[profile]

    # All collection ids held by the rest of the fleet.
    others = {p: s for p, s in stores.items() if p != profile}
    others_census = scan_collections(others)
    fleet_ids = {
        ref.collection_id
        for refs in others_census.values()
        for ref in refs
    }

    my_census = scan_collections({profile: my_store})
    my_refs = my_census.get(profile, [])
    colliding = [r for r in my_refs if r.collection_id in fleet_ids]

    actions = [
        ReassignAction(
            profile=profile,
            collection_id=r.collection_id,
            collection_name=r.collection_name,
            new_collection_id=str(new_id_factory()),
            new_segment_ids={
                old_seg: str(new_id_factory()) for old_seg in r.segment_ids
            },
            row_count=r.row_count,
        )
        for r in colliding
    ]

    backup_paths: Dict[str, Path] = {}
    error: Optional[str] = None
    if not dry_run and actions:
        try:
            if make_backup:
                backup_paths[profile] = _make_backup(my_store)
            for action in actions:
                reassign_collection(
                    my_store,
                    action.collection_id,
                    action.new_collection_id,
                    action.new_segment_ids,
                )
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"

    return IsolationResult(
        dry_run=dry_run,
        profiles_scanned=len(stores),
        collections_scanned=len(my_refs),
        collisions={
            a.collection_id: [profile]
            for a in actions
        },
        actions=actions,
        backup_paths=backup_paths,
        error=error,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point (``memchorus-collection-isolation``)."""
    parser = argparse.ArgumentParser(
        description=(
            "Detect and repair cross-profile ChromaDB collection-id "
            "collisions (issue #340). Dry run by default; use --apply to "
            "reassign colliding ids (with a per-store backup)."
        )
    )
    parser.add_argument(
        "--profile",
        help="Scope to a single profile (default: every local profile).",
    )
    parser.add_argument(
        "--palace-dir",
        help=(
            "Treat a single directory as the only store (overrides profile "
            "discovery). Useful for testing or a specific palace root."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the reassignments (default is a read-only dry run).",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip the per-store backup (only relevant with --apply).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of a human summary.",
    )
    args = parser.parse_args(argv)

    profiles = [args.profile] if args.profile else None
    if args.palace_dir:
        d = Path(args.palace_dir)
        store = d if d.name == "chroma.sqlite3" else d / "palace" / "chroma.sqlite3"
        if not store.exists():
            store = d / "chroma.sqlite3"
        # Give the lone store the profile name we're told (or "default").
        stores = {args.profile or "default": store}
    else:
        stores = None  # let run_isolation discover

    try:
        result = run_isolation(
            profiles=profiles,
            dry_run=not args.apply,
            make_backup=not args.no_backup,
            stores=stores,
        )
    except Exception as exc:  # noqa: BLE001
        if args.json:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}))
        else:
            print(f"collection isolation: ERROR — {type(exc).__name__}: {exc}")
        return 2

    if args.json:
        print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    else:
        print(result.human_summary())

    if result.error:
        return 1
    # Exit 0 when clean (no collisions) or when we just applied the fix;
    # exit 1 when collisions were found but we only dry-ran (still to fix).
    if not result.dry_run and result.actions:
        return 0
    if result.collisions:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
