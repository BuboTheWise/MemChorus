"""Embedding-integrity census and orphan repair (issue #338).

Root cause
----------
A MemPalace "palace" is a Chroma-compatible SQLite store (``chroma.sqlite3``).
Search resolves *collection by name inside a store*, while the *embedding rows*
live in ``embeddings`` and are reached through ``segments``:

    collections(id, name)  <-  segments(id, collection)  <-  embeddings(segment_id)

Two provisioning/migration steps from the profile-isolation era (#357, #340)
recreate a profile's collection under a **new UUID** without repointing the
existing ``segments`` rows. The result is a store where the *live* collection
(looked up by name) has zero rows, while the **old** rows still sit under a
segment whose ``collection`` id is no longer in the ``collections`` table.

Those rows exist on disk but are *invisible to search* — exactly the
"1 embedding per collection" symptom in #338. On one box (the active default
profile's store) 2,406 memory rows were stranded this way.

This module provides three pieces:

1. **Detection** — :func:`orphan_report` / :func:`collection_census` read a
   store (or every profile store) and separate *live* rows from *orphaned*
   rows, without importing chromadb (raw ``sqlite3`` only, read-only).
2. **Repair** — :func:`repair_orphans` repoints each orphaned collection's
   segments onto the store's live collection (the ``memchorus_drawers``
   primary when it is the only live collection). Backed up first; vectors are
   never rewritten, only the ``segments.collection`` identifier.
3. **CLI** — ``python -m memchorus.embedding_integrity`` (dry-run by default;
   ``--apply`` to repair) and ``memchorus-doctor --embedding-count``.

Safety properties (mirror :mod:`memchorus.collection_isolation`)
----------------------------------------------------------------
- dry-run is the default: read-only census, no writes, no backup;
- a timestamped backup is taken before any apply;
- idempotent: a clean store is a no-op and a second apply changes nothing;
- only the ``segments.collection`` identifier (and matching
  ``collection_metadata`` / ``collections`` rows) is repointed — no
  embedding/vector ``data`` is ever touched;
- a read-only census runs before any planning.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import collection_isolation as ci

__all__ = [
    "OrphanReport",
    "RepairResult",
    "ProfileCensus",
    "orphan_report",
    "repair_orphans",
    "collection_census",
    "fleet_verdict",
    "main",
]


# ---------------------------------------------------------------------------
# low-level store access
# ---------------------------------------------------------------------------

def _chroma_path(store: Any) -> Path:
    """Normalise a *store* that may be a dir or a direct sqlite path."""
    return ci._chroma_path(Path(store))


def _open_ro(path: Path) -> Optional[sqlite3.Connection]:
    """Open *path* read-only, or ``None`` if it is missing / not a store."""
    p = _chroma_path(path)
    if not p.is_file():
        return None
    try:
        return sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def _tables(con: sqlite3.Connection) -> set:
    return {
        r[0]
        for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _has_tables(con: sqlite3.Connection) -> bool:
    """True when the store has the Chroma core tables we census.

    A file that opens but is not a real database (e.g. a 16-byte stub) raises
    ``sqlite3.Error`` on the first query — treat that as "no tables" so a
    malformed store is reported empty/healthy rather than crashing the census.
    """
    try:
        t = _tables(con)
    except sqlite3.Error:
        return False
    return {"collections", "segments", "embeddings"}.issubset(t)


# ---------------------------------------------------------------------------
# detection (read-only)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class OrphanReport:
    """The embedding-integrity state of a single store.

    Attributes:
        store: normalised path to ``chroma.sqlite3``.
        live_collections: ``{collection_id: collection_name}`` for the rows
            whose parent id **is** in the ``collections`` table.
        live_row_counts: ``{collection_id: embedding_rows}`` for live ids
            (a live id with no rows is present with value ``0``).
        orphaned_collections: ``{collection_id: embedding_rows}`` for ids that
            ``segments`` reference but that are **absent** from
            ``collections`` — stranded, invisible to search.
        orphaned_rows: total embedding rows in ``orphaned_collections``.
    """

    store: Path
    live_collections: Dict[str, str] = field(default_factory=dict)
    live_row_counts: Dict[str, int] = field(default_factory=dict)
    orphaned_collections: Dict[str, int] = field(default_factory=dict)
    orphaned_rows: int = 0

    @property
    def healthy(self) -> bool:
        """No stranded rows — every segment resolves to a live collection."""
        return self.orphaned_rows == 0

    @property
    def total_rows(self) -> int:
        return sum(self.live_row_counts.values()) + self.orphaned_rows

    def as_dict(self) -> Dict[str, Any]:
        return {
            "store": str(self.store),
            "live_collections": {k: v for k, v in self.live_collections.items()},
            "live_row_counts": {k: v for k, v in self.live_row_counts.items()},
            "orphaned_collections": {k: v for k, v in self.orphaned_collections.items()},
            "orphaned_rows": self.orphaned_rows,
            "total_rows": self.total_rows,
        }


def _row_counts_by_collection(con: sqlite3.Connection) -> Dict[str, int]:
    """``{collection_id: embedding_rows}`` via the segments→embeddings join.

    Collections with zero rows do not appear (inner join); callers treat a
    missing id as ``0``.
    """
    out: Dict[str, int] = {}
    cur = con.execute(
        "SELECT s.collection, COUNT(e.id) "
        "FROM segments s JOIN embeddings e ON e.segment_id = s.id "
        "GROUP BY s.collection"
    )
    for cid, n in cur:
        out[cid] = n
    return out


def orphan_report(store: Any) -> OrphanReport:
    """Census one store, separating live rows from orphaned rows.

    Read-only. A missing or tableless file yields an empty, healthy report
    (zero rows on both sides) so it is safe to census the whole fleet.
    """
    path = _chroma_path(Path(store))
    con = _open_ro(path)
    if con is None or not _has_tables(con):
        return OrphanReport(store=path)
    try:
        live: Dict[str, str] = {}
        try:
            live = {
                cid: name
                for cid, name in con.execute("SELECT id, name FROM collections")
            }
        except sqlite3.OperationalError:
            live = {}
        row_counts = _row_counts_by_collection(con)
        all_seg_cols = {c for (c,) in con.execute("SELECT DISTINCT collection FROM segments")}
        orphaned = {
            cid: row_counts.get(cid, 0)
            for cid in all_seg_cols
            if cid not in live
        }
        return OrphanReport(
            store=path,
            live_collections=live,
            live_row_counts={cid: row_counts.get(cid, 0) for cid in live},
            orphaned_collections=orphaned,
            orphaned_rows=sum(orphaned.values()),
        )
    finally:
        con.close()


# ---------------------------------------------------------------------------
# repair
# ---------------------------------------------------------------------------

@dataclass
class RepairResult:
    """Outcome of repairing one store's orphans."""

    store: Path
    recovered_rows: int = 0
    repointed_collections: Dict[str, str] = field(default_factory=dict)
    backup_path: Optional[Path] = None
    error: Optional[str] = None

    @property
    def clean(self) -> bool:
        """Nothing was (or needed to be) repointed."""
        return self.recovered_rows == 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "store": str(self.store),
            "recovered_rows": self.recovered_rows,
            "repointed_collections": {k: v for k, v in self.repointed_collections.items()},
            "backup_path": str(self.backup_path) if self.backup_path else None,
            "error": self.error,
        }

    def human_summary(self) -> str:
        if self.error:
            return f"repair: ERROR — {self.error} (store {self.store})"
        if self.clean:
            return f"repair: clean — {self.store} has no orphaned rows"
        targets = {v for v in self.repointed_collections.values()}
        tname = ", ".join(sorted(targets)) if targets else "?"
        return (
            f"repair: repointed {len(self.repointed_collections)} orphaned "
            f"collection(s) onto {tname}; recovered {self.recovered_rows} "
            f"row(s) at {self.store}"
            + (f" (backup {self.backup_path})" if self.backup_path else "")
        )


#: Collection names that hold agent memories, preferred as a repair target
#: when a store has several live collections (the ``*_drawers`` primary).
_PRIMARY_DRAWER_NAMES = ("memchorus_drawers", "mempalace_drawers")


def _pick_target(
    live_collections: Dict[str, str],
    live_row_counts: Dict[str, int],
) -> Optional[str]:
    """Choose the live collection an orphan should be repointed onto.

    ``live_collections`` is ``{collection_id: collection_name}`` (as produced
    by :func:`orphan_report`). Returns the target **collection id**:

    - exactly one live collection  -> that one (the #338 hermes-default shape);
    - several  -> the ``*_drawers`` primary if present (memories live there);
    - otherwise the live collection holding the most rows.
    """
    if not live_collections:
        return None
    if len(live_collections) == 1:
        return next(iter(live_collections))
    for name in _PRIMARY_DRAWER_NAMES:
        for cid, cname in live_collections.items():
            if cname == name:
                return cid
    return max(
        live_collections,
        key=lambda cid: live_row_counts.get(cid, 0),
    )


def repair_orphans(
    store: Any,
    dry_run: bool = True,
    make_backup: bool = True,
) -> RepairResult:
    """Repoint each orphaned collection's segments onto the live collection.

    With ``dry_run=True`` (the default) the plan and recovered-row counts are
    computed but nothing is written and no backup is made. With ``dry_run=False``
    a timestamped backup is taken first (unless ``make_backup=False``) and the
    repoint is applied via :func:`memchorus.collection_isolation.
    reassign_collection` — which rewrites only the ``segments.collection``
    identifier (and matching metadata), never the embedding rows themselves.

    Idempotent: a second run on a repaired store finds zero orphans and is a
    no-op.
    """
    path = _chroma_path(Path(store))
    rep = orphan_report(path)
    result = RepairResult(store=path)
    if not rep.orphaned_collections:
        return result

    # The stranded-row count is the data-loss figure regardless of whether a
    # target exists — report it up front so a no-target store still surfaces
    # how many rows are stranded.
    result.recovered_rows = sum(rep.orphaned_collections.values())

    target = _pick_target(rep.live_collections, rep.live_row_counts)
    if target is None:
        result.error = (
            "no live collection to repoint onto — the store has segments but "
            "no rows in the `collections` table; this needs manual recovery"
        )
        return result

    for orphan_cid in rep.orphaned_collections:
        result.repointed_collections[orphan_cid] = target

    if dry_run:
        return result

    if make_backup:
        result.backup_path = ci._make_backup(path)
    for orphan_cid in sorted(rep.orphaned_collections):
        # Empty seg_map: segment ids are already unique within the store, so
        # we repoint the collection pointer and keep the segment/embedding ids.
        ci.reassign_collection(path, orphan_cid, target, {})
    return result


# ---------------------------------------------------------------------------
# fleet census + verdict
# ---------------------------------------------------------------------------

@dataclass
class ProfileCensus:
    """One profile's store census plus derived data-flow signals."""

    profile: str
    report: OrphanReport

    @property
    def has_store(self) -> bool:
        """The profile has at least one live (named) collection."""
        return len(self.report.live_collections) > 0

    @property
    def real_data(self) -> bool:
        """At least one live collection holds >= 2 rows (i.e. beyond a single
        provisioning seed row) — real memories are flowing to this profile."""
        return any(n >= 2 for n in self.report.live_row_counts.values())

    @property
    def seed_only(self) -> bool:
        """A store exists but no collection has more than a single row — the
        profile is provisioned but saves have not landed (the other half of
        #338's "1 embedding per collection")."""
        return self.has_store and not self.real_data

    def as_dict(self) -> Dict[str, Any]:
        return {
            "profile": self.profile,
            "report": self.report.as_dict(),
            "has_store": self.has_store,
            "real_data": self.real_data,
            "seed_only": self.seed_only,
            "orphaned_rows": self.report.orphaned_rows,
        }


def collection_census(stores: Dict[str, Path]) -> Dict[str, ProfileCensus]:
    """Census every profile store in *stores* (profile -> store path)."""
    return {
        profile: ProfileCensus(profile=profile, report=orphan_report(store))
        for profile, store in stores.items()
    }


def fleet_verdict(
    census: Dict[str, ProfileCensus],
) -> Tuple[str, List[str]]:
    """Collapse a fleet census into a single PASS/WARN/FAIL verdict.

    Returns ``(status, problems)`` where ``status`` is one of ``pass``,
    ``warn``, ``fail``, ``skip`` and ``problems`` is a list of human-readable
    findings (empty on ``pass``/``skip``).

    - ``fail``  — any profile store has **orphaned** rows (confirmed data loss,
      invisible to search), or stores exist but hold **zero** total rows.
    - ``warn``  — no orphans, but at least one profile store is **seed-only**
      (provisioned, yet no real memories have landed).
    - ``pass``  — no orphans and every store with collections holds real data.
    - ``skip``  — no profile store has any live collection.
    """
    with_stores = [p for p, c in census.items() if c.has_store]
    if not with_stores:
        return "skip", []

    problems: List[str] = []
    orphan_profiles = [
        (p, c.report.orphaned_rows)
        for p, c in census.items()
        if c.report.orphaned_rows > 0
    ]
    for p, n in orphan_profiles:
        problems.append(
            f"{p}: {n} orphaned embedding(s) invisible to search — "
            f"repair with `memchorus-embedding-integrity --apply`"
        )
    if orphan_profiles:
        return "fail", problems

    total_live_rows = sum(
        sum(c.report.live_row_counts.values()) for c in census.values()
    )
    if total_live_rows == 0:
        return "fail", [
            f"{len(with_stores)} profile store(s) exist but hold 0 embedding "
            f"rows — no memory data is stored"
        ]

    seed_only = [p for p in with_stores if census[p].seed_only]
    if seed_only:
        return "warn", [
            f"{p}: only seed rows (no real memories yet) — verify saves are "
            f"reaching the profile's MCP server"
            for p in seed_only
        ]
    return "pass", []


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _human_fleet(census: Dict[str, ProfileCensus], status: str) -> str:
    status_glyph = {"pass": "PASS", "warn": "WARN", "fail": "FAIL", "skip": "SKIP"}[status]
    lines = [f"Embedding-integrity census — {status_glyph}"]
    for profile in sorted(census):
        c = census[profile]
        if not c.has_store and c.report.orphaned_rows == 0 and c.report.total_rows == 0:
            lines.append(f"  {profile}: (no store)")
            continue
        live = ", ".join(
            f"{name}={c.report.live_row_counts.get(cid, 0)}"
            for cid, name in sorted(c.report.live_collections.items())
        ) or "-"
        orphan = c.report.orphaned_rows
        flag = ""
        if orphan:
            flag = f"  <-- {orphan} ORPHANED"
        elif c.seed_only:
            flag = "  <-- seed-only"
        lines.append(f"  {profile}: live[{live}] orphaned={orphan}{flag}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    """``memchorus-embedding-integrity`` entry point.

    Usage::

        memchorus-embedding-integrity                 # dry-run census (all profiles)
        memchorus-embedding-integrity --apply         # repair orphans (backup first)
        memchorus-embedding-integrity --profile NAME  # one profile only
        memchorus-embedding-integrity --json          # machine-readable

    Exit code: ``0`` when the post-(optional) census is clean (no orphans),
    ``1`` when orphans remain (dry-run still shows them, or apply could not
    clear them), ``2`` on unexpected error.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    apply_ = "--apply" in args

    # Resolve the target stores (single profile if requested).
    try:
        stores = ci.discover_stores()
    except Exception as exc:  # pragma: no cover - defensive
        if as_json:
            print(json.dumps({"error": f"store discovery failed: {exc}"}, indent=2))
        else:
            print(f"error: store discovery failed: {exc}")
        return 2

    profile_arg = None
    if "--profile" in args:
        i = args.index("--profile")
        if i + 1 < len(args):
            profile_arg = args[i + 1]
    if profile_arg:
        stores = {k: v for k, v in stores.items() if k == profile_arg}

    # Census (pre-repair), then optionally repair, then a post census.
    census = collection_census(stores)
    repairs = []
    if apply_:
        for profile, store in stores.items():
            if census[profile].report.orphaned_rows:
                repairs.append(repair_orphans(store, dry_run=False, make_backup=True))
        # Re-census to confirm the orphans are gone.
        census = collection_census(stores)

    status, problems = fleet_verdict(census)
    if as_json:
        payload = {
            "status": status,
            "problems": problems,
            "applied": apply_,
            "census": {p: c.as_dict() for p, c in census.items()},
            "repairs": [r.as_dict() for r in repairs],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(_human_fleet(census, status))
        for r in repairs:
            print(r.human_summary())
        for p in problems:
            print(f"  ! {p}")

    return 0 if status == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
