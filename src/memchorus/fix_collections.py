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
import uuid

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


def _resolve_sqlite_path(path: str) -> str | None:
    """Resolve discover_stores() paths that may be dirs with chroma.sqlite3 inside."""
    if os.path.isdir(path):
        inner = os.path.join(path, "chroma.sqlite3")
        if os.path.isfile(inner):
            return inner
    elif os.path.isfile(path):
        return path
    return None


def migrate_store(path: str, dry_run: bool) -> dict:
    """Rename legacy collections in one ChromaDB store via sqlite3.

    Uses pure sqlite3 — no chromadb.Client() needed. This avoids the
    ephemeral default that can't see existing persistent stores.
    Returns a dict with migration details.
    """
    sqlite_path = _resolve_sqlite_path(path)
    if sqlite_path is None:
        return {"store": path, "renamed": [], "skipped": [], "error": "no sqlite file"}

    conn = sqlite3.connect(sqlite_path)
    conn.execute("PRAGMA journal_mode=WAL")

    # Get all collection names
    cursor = conn.execute(
        "SELECT id, name FROM collections WHERE name != 'metadatas' ORDER BY name"
    )
    rows = cursor.fetchall()
    conn.commit()

    result: dict = {"store": path, "renamed": [], "skipped": [], "error": None}

    for col_id, col_name in rows:
        if _is_legacy(col_name):
            new_name = _canonical_name(col_name)

            if dry_run:
                print(f"[dry-run] would rename '{col_name}' → '{new_name}'")
                # Count existing rows for preview
                seg_count = conn.execute(
                    "SELECT COUNT(*) FROM segments WHERE collection = ?", (col_id,)
                ).fetchone()[0]
                result["renamed"].append({
                    "from": col_name, "to": new_name, "dry": True,
                    "estimated_rows": seg_count,
                })
                continue

            # Generate a new UUID for the renamed collection
            new_col_id = str(uuid.uuid4())

            # 1. Rename the collection in the collections table
            conn.execute(
                "UPDATE collections SET name = ? WHERE id = ? AND name = ?",
                (new_name, col_id, col_name),
            )

            # 2. Update all child segments that reference this collection_id
            #    with the new UUID (collections table name change is separate)
            # Note: segments.collection stores the collection UUID
            seg_count = conn.execute(
                "SELECT COUNT(*) FROM segments WHERE collection = ?", (col_id,)
            ).fetchone()[0]

            # 3. Update segments.collection to point to new_col_id
            conn.execute(
                "UPDATE segments SET collection = ? WHERE collection = ?",
                (new_col_id, col_id),
            )

            # 4. Update related tables that store collection_id
            # In chromadb 1.5.x the schema references collections by ID
            # in segments, embeddings, segment_metadata, embedding_metadata
            tables_to_update = ["segments", "embedding_metadata", "segment_metadata"]
            for table in tables_to_update:
                # Check if the table has a collection column
                col_info = conn.execute(
                    f"PRAGMA table_info({table})"
                ).fetchall()
                col_names = [c[1] for c in col_info]
                if "collection" in col_names:
                    conn.execute(
                        f"UPDATE {table} SET collection = ? WHERE collection = ?",
                        (new_col_id, col_id),
                    )

            print(f"[ok] renamed '{col_name}' → '{new_name}' ({seg_count} segments)")

            result["renamed"].append({
                "from": col_name, "to": new_name,
                "seg_count": seg_count,
            })

        else:
            result["skipped"].append(col_name)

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

    if args.store:
        res = migrate_store(args.store, args.dry_run)
    else:
        # Auto-discover all profile stores
        from memchorus.collection_isolation import discover_stores

        stores = discover_stores()
        for profile, store in sorted(stores.items()):
            if store is None:
                continue
            res = migrate_store(store, args.dry_run)
            # Print a summary line
            renamed = [r["from"] for r in res["renamed"]]
            if renamed:
                print(f"[ok] {profile}: {', '.join(renamed)}")
            else:
                print(f"[skip] {profile}: no legacy collections")

    # ── Validation ───────────────────────────────────────────────
    from memchorus.collection_isolation import discover_stores as _discover_stores
    for profile, store in sorted(_discover_stores().items()):
        if store is None:
            continue
        sqlite_path = _resolve_sqlite_path(store)
        if sqlite_path is None:
            print(f"[warn] {profile}: cannot resolve sqlite path")
            continue
        try:
            conn = sqlite3.connect(sqlite_path)
            cursor = conn.execute(
                "SELECT name FROM collections WHERE name != 'metadatas'"
            )
            all_names = [row[0] for row in cursor.fetchall()]
            conn.close()
        except Exception:
            print(f"[warn] {profile}: cannot read collections")
            continue

        violations = [n for n in all_names if _is_legacy(n)]
        if violations:
            print(f"[error] {profile} still has legacy collections: {violations}")
            sys.exit(1)
        print(f"[ok] {profile}: all collections use memchorus_ prefix")


if __name__ == "__main__":
    main()
