"""Migration script to standardize ChromaDB collection names.

Renames collections that use legacy naming conventions (e.g. mempalace_,
mem_chorus_) to the canonical memchorus_ prefix.

Uses pure sqlite3 — no chromadb.Client() needed. This avoids the
ephemeral default that can't see existing persistent stores.

Usage:
    python /path/to/memchorus/fix_collections.py [--dry-run]

Acceptance:
    * Every collection starts with memchorus_
    * No data loss — embeddings, segments, and metadata preserved
"""

from __future__ import annotations

import argparse
import sys
import os
import sqlite3
from pathlib import Path

# Legacy prefixes that should be mapped to memchorus_
LEGACY_PREFIXES = ("mempalace_", "mem_chorus_", "palace_", "mem_")

# Collections that are intentionally NOT prefixed (e.g. meta)
EXEMPT_NAMES = frozenset(["metadatas"])


def _is_legacy(name: str) -> bool:
    """Return True if *name* uses a legacy (non-memchorus_) prefix."""
    if name in EXEMPT_NAMES:
        return False
    for pfx in LEGACY_PREFIXES:
        if name.startswith(pfx):
            return True
    return False


def _canonical_name(name: str) -> str:
    """Normalize *name* to the memchorus_ prefix."""
    for pfx in LEGACY_PREFIXES:
        if name.startswith(pfx):
            remainder = name[len(pfx):]
            return f"memchorus_{remainder}"
    # Already memchorus_ — just return as-is
    return name


def _resolve_sqlite_path(path: str | Path) -> str | Path | None:
    """Resolve discover_stores() paths that may be dirs with chroma.sqlite3 inside."""
    if os.path.isdir(path):
        inner = os.path.join(path, "chroma.sqlite3")
        if os.path.isfile(inner):
            return inner
    elif os.path.isfile(path):
        return path
    return None


def _embedding_count(conn: sqlite3.Connection, col_id: str) -> int:
    """Embedding rows reachable through the collection's segments (v1.x schema)."""
    try:
        return conn.execute(
            """
            SELECT COUNT(*) FROM embeddings e
            JOIN segments s ON s.id = e.segment_id
            WHERE s.collection = ?
            """,
            (col_id,),
        ).fetchone()[0]
    except sqlite3.OperationalError:
        # Older schema (chromadb 0.x) keeps rows in docs directly.
        return conn.execute(
            "SELECT COUNT(*) FROM docs WHERE collection = ?", (col_id,)
        ).fetchone()[0]


def migrate_store(path: str | Path, dry_run: bool) -> dict:
    """Rename legacy collections in one ChromaDB store via sqlite3.

    Uses pure sqlite3 — no chromadb.Client() needed. This avoids the
    ephemeral default that can't see existing persistent stores.

    The rename is **in place**: the collection row's ``id`` is unchanged,
    so every child reference (``segments.collection``,
    ``collection_metadata.collection_id``) stays valid.  Reassigning a new
    UUID to the segments while leaving ``collections.id`` untouched (the
    original approach) orphaned the rows — Chroma resolves
    collection-name → id → segments, so any id mismatch strands the data.

    A collision guard skips a rename whose target name already exists in
    the same store (two collections with one name would be ambiguous);
    such pairs need a manual merge via ``memchorus-doctor --wing-migrate``
    or :func:`memchorus.collection_isolation.reassign_collection`.

    Returns a dict with migration details.
    """
    sqlite_path = _resolve_sqlite_path(path)
    if sqlite_path is None:
        return {"store": path, "renamed": [], "skipped": [], "collisions": [], "error": None, "no_store": True}

    conn = sqlite3.connect(sqlite_path)
    conn.execute("PRAGMA journal_mode=WAL")

    # Get all collection names
    try:
        cursor = conn.execute(
            "SELECT id, name FROM collections WHERE name != 'metadatas' ORDER BY name"
        )
        rows = cursor.fetchall()
    except sqlite3.OperationalError as exc:
        # Not a real Chroma store (placeholder sqlite file, e.g. issue #358).
        conn.close()
        print(f"[skip] store has no collections table ({exc})")
        return {"store": path, "renamed": [], "skipped": [], "collisions": [], "error": None, "not_a_store": True}
    conn.commit()

    result: dict = {"store": path, "renamed": [], "skipped": [], "collisions": [], "error": None}

    for col_id, col_name in rows:
        if not _is_legacy(col_name):
            result["skipped"].append(col_name)
            continue

        new_name = _canonical_name(col_name)

        # Collision guard: target name must not already exist in this store.
        existing = conn.execute(
            "SELECT 1 FROM collections WHERE name = ?", (new_name,)
        ).fetchone()
        if existing is not None:
            print(
                f"[skip] '{col_name}' → '{new_name}' already exists in this "
                f"store — merge required before rename"
            )
            result["collisions"].append({"from": col_name, "to": new_name})
            continue

        emb_count = _embedding_count(conn, col_id)

        if dry_run:
            print(f"[dry-run] would rename '{col_name}' → '{new_name}' ({emb_count} rows)")
            result["renamed"].append({
                "from": col_name, "to": new_name, "dry": True,
                "rows": emb_count,
            })
            continue

        # In-place rename — id unchanged, all child references stay valid.
        conn.execute(
            "UPDATE collections SET name = ? WHERE id = ? AND name = ?",
            (new_name, col_id, col_name),
        )

        # Post-verify: the rows must still be reachable under the new name.
        verify = conn.execute(
            """
            SELECT COUNT(*) FROM embeddings e
            JOIN segments s ON s.id = e.segment_id
            JOIN collections c ON c.id = s.collection
            WHERE c.name = ?
            """,
            (new_name,),
        ).fetchone()[0]
        if verify != emb_count:
            conn.rollback()
            conn.close()
            result["error"] = (
                f"verification failed after renaming '{col_name}' → '{new_name}': "
                f"expected {emb_count} rows, found {verify}"
            )
            print(f"[error] {result['error']} — store rolled back")
            return result

        print(f"[ok] renamed '{col_name}' → '{new_name}' ({emb_count} rows)")
        result["renamed"].append({
            "from": col_name, "to": new_name,
            "rows": emb_count,
        })

    conn.commit()
    conn.close()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="memchorus-fix-collections",
        description="Rename legacy ChromaDB collections to memchorus_ prefix.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview changes without modifying the store.",
    )
    parser.add_argument(
        "--store",
        default=None,
        help="Path to a single ChromaDB store to fix.",
    )
    args = parser.parse_args()

    # Resolve the target store list.
    if args.store:
        stores: list[tuple[str, Path]] = [("custom", args.store)]
    else:
        # Auto-discover all profile stores
        from memchorus.collection_isolation import discover_stores, legacy_global_stores

        stores = [
            (profile, store)
            for profile, store in sorted(discover_stores().items())
            if store is not None
        ]
        # Legacy global stores are not profile stores, but they are where
        # the legacy mempalace_* collection names live (issue #349).  Several
        # roots can coexist — label each distinctly so none shadows another.
        seen = {str(s) for _, s in stores}
        home = Path.home()
        for g in legacy_global_stores():
            if str(g) in seen:
                continue
            try:
                label = f"legacy-global (~/{g.relative_to(home)})"
            except ValueError:
                label = f"legacy-global ({g})"
            stores.append((label, g))

    exit_code = 0
    for profile, store in stores:
        res = migrate_store(store, args.dry_run)
        if res.get("error"):
            exit_code = 1
            continue
        for c in res.get("collisions", []):
            print(f"[collision] {profile}: {c['from']} → {c['to']} — merge required before rename")
            exit_code = 1
        renamed = [f"{r['from']} → {r['to']}" for r in res["renamed"]]
        if renamed:
            verb = "would rename" if args.dry_run else "renamed"
            print(f"[ok] {profile}: {verb} {', '.join(renamed)}")
        elif not res.get("collisions") and not res.get("not_a_store") and not res.get("no_store"):
            print(f"[skip] {profile}: no legacy collections")

    # ── Validation: every target store must now be canonical ─────
    violations_found: list[tuple[str, list[str]]] = []
    for profile, store in stores:
        sqlite_path = _resolve_sqlite_path(store)
        if sqlite_path is None:
            continue  # nothing to validate
        try:
            conn = sqlite3.connect(sqlite_path)
            all_names = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM collections WHERE name != 'metadatas'"
                ).fetchall()
            ]
            conn.close()
        except Exception:
            continue  # not a Chroma store (placeholder) — nothing to validate

        violations = [n for n in all_names if _is_legacy(n)]
        if violations:
            violations_found.append((profile, violations))
            print(f"[error] {profile} still has legacy collections: {violations}")
        else:
            print(f"[ok] {profile}: all collections use memchorus_ prefix")

    if violations_found or exit_code:
        sys.exit(1)
    print("all stores conform to the memchorus_ naming convention")


if __name__ == "__main__":
    main()
