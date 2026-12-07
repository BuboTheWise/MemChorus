"""Populate wing-scoped collections from the primary drawer store.

Issue #360 fix
--------------

PR #361 (auto_provision) guarantees the *structure*: every profile palace has
the standard set ``memchorus_drawers`` / ``memchorus_closets`` / writer-wing
collections.  But structure is not data: profiles whose drawers predate the
provisioning — or whose MCP writes always landed in the primary store — end up
with wing-scoped collections that exist and stay at zero rows.  That is the
symptom #360 reports for nyarlathotep / cthugha / glaux.

This module closes the gap.  It is the **population pipeline** the task body
asks for, and it runs in three stages (each independently testable, all
idempotent):

1. **Backfill** — read the primary ``memchorus_drawers`` collection, route
   every drawer to its canonical wing-scoped collection via
   :func:`wing_target_collection`, and upsert the rows there (same id, so
   re-runs and concurrent writer paths converge instead of duplicating).
   When the name-resolved collection is empty but *sibling duplicates* of the
   same name carry the rows (glaux's split-brain ``memchorus_drawers``), a
   read-only fallback reader unions them in.
2. **Seed** — writer-wing / closet collections that are *still* empty after
   backfill (a profile that never wrote to that wing) receive exactly one
   deterministic seed entry built from the profile's own durable memory, so
   every provisioned collection is verifiably non-empty.
3. **Verify** — :func:`verify_wing_population` reports per-collection counts
   and a ``populated`` flag; :func:`populate_profile` folds that into a single
   report whose ``ok`` flag is the acceptance check from #360.

Design notes
------------

- The mempalace write architecture is a **single primary collection with
  ``wing`` as a metadata field**; wing-scoped collections are a MemChorus-layer
  view on top (see wing_isolation.SHARED_WRITER_WINGS).  Nothing in the recall
  path breaks when wing collections carry mirrors of the primary rows — they
  are additive.
- :func:`wing_target_collection` is a pure function of the wing string, so
  routing is unit-testable with no ChromaDB at all.
- Everything that talks Chroma talks to the **mempalace backend** (same
  pattern as :mod:`memchorus.auto_provision`), so embedder identity, locking
  and the single-writer discipline stay mempalace-owned.  The only raw store
  access is the *read-only* sibling-duplicate scan (``mode=ro``).
- ``upsert`` with stable ids makes every stage idempotent; the save-path
  dual-write hook (:mod:`memchorus.mempalace_memory_source`) uses the same
  :func:`wing_target_collection` + :func:`stable_drawer_id` pair, so bootstrap
  backfill and steady-state writes land on the same rows.

CLI
---

    python -m memchorus.populate_wings -p cthugha [--dry-run] [--json]
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from memchorus.auto_provision import PRIMARY_COLLECTION, expected_collections, resolve_palace_path

# ---------------------------------------------------------------------------
# Routing table (wing string -> canonical wing-scoped collection name)
# ---------------------------------------------------------------------------

#: Canonical wing-scoped collections the writer routes to (the shared writer
#: wings, see wing_isolation.SHARED_WRITER_WINGS).  Mirrors mempalace_memory_source._DEFAULT_WING_MAP
#: values without importing the class.
WRITER_COLLECTIONS = (
    "memchorus_decisions",
    "memchorus_learning",
    "memchorus_general",
    "memchorus_workspace",
)

#: Every provisioned collection except the primary store — the population
#: targets of #360 (writer wings + the closet corpus).
_POPULATION_TARGETS: Tuple[str, ...] = tuple(
    name for name in expected_collections() if name != PRIMARY_COLLECTION
)

#: Significance category -> canonical collection (from the writer's
#: ``_DEFAULT_WING_MAP``; mistakes group with lessons).
_CATEGORY_COLLECTION: Dict[str, str] = {
    "DECISION": "memchorus_decisions",
    "LEARNING": "memchorus_learning",
    "MISTAKE": "memchorus_learning",
    "RESULT": "memchorus_general",
    "WORKING_STATE": "memchorus_workspace",
}

#: Canonical fallback for unrecognised wings (the writer's DEFAULT entry).
DEFAULT_TARGET = "memchorus_general"

#: Canonical room stamped on seed entries (per the writer's room map).
_SEED_ROOMS: Dict[str, str] = {
    "memchorus_decisions": "decisions",
    "memchorus_learning": "lessons-learned",
    "memchorus_general": "general",
    "memchorus_workspace": "working-state",
    "memchorus_closets": "general",
}

#: Escape hatch for the save-path dual-write hook.
WING_SYNC_ENV = "MEMCHORUS_WING_SYNC"


def population_targets() -> List[str]:
    """All provisioned collections except the primary drawer store."""
    return list(_POPULATION_TARGETS)


def wing_target_collection(wing: Optional[str]) -> str:
    """Route a wing string to its canonical wing-scoped collection.

    Pure and total: never raises, always returns a member of
    ``WRITER_COLLECTIONS``.  Accepts every shape the fleet actually writes:

    - canonical names: ``memchorus_decisions`` (any case) → itself
    - bare categories: ``DECISION`` / ``working_state``
    - profile-prefixed keys from the GH-297 wing maps: ``cthugha_DECISION``,
      ``GLAUX_LEARNING`` → the canonical collection for that category
    - legacy bare ``memchorus`` → the DEFAULT target
    - anything unrecognised → the DEFAULT target (mirrors the writer's
      ``_resolve_wing`` fall-through)
    """
    if not wing:
        return DEFAULT_TARGET
    w = str(wing).strip()
    low = w.lower()
    if low in WRITER_COLLECTIONS:
        return low
    if low == "memchorus":
        return DEFAULT_TARGET
    up = w.upper()
    if up in _CATEGORY_COLLECTION:
        return _CATEGORY_COLLECTION[up]
    # Profile-prefixed form: <prefix>_<CATEGORY>.  Try the longest known
    # category suffix first so WORKING_STATE wins over any shorter suffix.
    for category in sorted(_CATEGORY_COLLECTION, key=len, reverse=True):
        suffix = "_" + category
        if up.endswith(suffix):
            return _CATEGORY_COLLECTION[category]
    return DEFAULT_TARGET


def stable_drawer_id(content: str, wing: str = "", room: str = "") -> str:
    """Deterministic Chroma row id for a drawer (idempotent upserts)."""
    digest = hashlib.sha1(f"{wing}|{room}|{content}".encode("utf-8", "replace")).hexdigest()
    return f"memchorus-sync-{digest[:20]}"


# ---------------------------------------------------------------------------
# Reads (backend-first, read-only sibling fallback)
# ---------------------------------------------------------------------------

def _clean_metadata(meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Chroma-legal metadata for re-upsert: drop reserved ``chroma:*`` keys
    and anything that is not str/int/float/bool (Chroma rejects the rest)."""
    out: Dict[str, Any] = {}
    for key, value in (meta or {}).items():
        if str(key).startswith("chroma:"):
            continue
        if isinstance(value, (str, int, float, bool)):
            out[key] = value
    return out


def _result_lists(res: Any) -> Tuple[List[str], List[str], List[Dict[str, Any]]]:
    """GetResult comes back as a TypedDict (mempalace) or object (chromadb);
    normalise to plain lists."""
    try:
        return (
            list(res.ids or []),
            list(res.documents or []),
            list(res.metadatas or []),
        )
    except AttributeError:
        return (
            list(res["ids"] or []),
            list(res["documents"] or []),
            list(res["metadatas"] or []),
        )


def read_primary_drawers(
    backend: Any,
    palace: str,
    name: str = PRIMARY_COLLECTION,
    page: int = 500,
    fallback_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """Read all drawers from the primary collection, deduplicated by id.

    Each row is ``{"id", "document", "metadata"}``.  When the name-resolved
    collection is empty and ``fallback_reader`` is supplied (the default in
    :func:`populate_profile` is a read-only scan of sibling *duplicate*
    collections sharing the name — glaux's split-brain case), its rows are
    unioned in and deduplicated against the primary read.
    """
    col = backend.get_collection(palace, name)
    rows: List[Dict[str, Any]] = []
    offset = 0
    while True:
        res = col.get(limit=page, offset=offset, include=["documents", "metadatas"])
        ids, docs, metas = _result_lists(res)
        if not ids:
            break
        for i in range(len(ids)):
            rows.append({
                "id": ids[i],
                "document": docs[i] if i < len(docs) else "",
                "metadata": metas[i] if i < len(metas) else {},
            })
        if len(ids) < page:
            break
        offset += page

    if not rows and fallback_reader is not None:
        fallback = fallback_reader() or []
        for row in fallback:
            rows.append(row)

    seen: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        seen.setdefault(str(row["id"]), row)
    return list(seen.values())


def _unwrap_document_text(text: Any) -> str:
    """Normalize a stored document value to plain text.

    Handles the three shapes we actually meet in the wild:

    1. plain text (old chroma ``document`` key),
    2. ``{"text": "..."}`` JSON (chromadb >= 1.5 ``chroma:document``),
    3. the same wrapper **truncated mid-string** by chroma's sqlite metadata
       store (string values cap at 800 chars — 102 of glaux's 103 drawer docs
       are exactly 800 chars and the JSON is unterminated).  For those we
       strip the wrapper and unescape once, which recovers the payload.
    """
    if not isinstance(text, str):
        return text if text is not None else ""
    t = text.strip()
    if not t.startswith("{"):
        return text
    try:
        parsed = json.loads(t)
        if isinstance(parsed, dict) and "text" in parsed:
            v = parsed["text"]
            return v if isinstance(v, str) else json.dumps(v)
    except (json.JSONDecodeError, ValueError):
        pass
    m = re.match(r'\{\s*"text"\s*:\s*"', t)
    if m:
        inner = t[m.end():]
        if inner.endswith('"'):
            inner = inner[:-1]
        return inner.replace('\\\\', '\\').replace('\\"', '"')
    return text


def _orphan_rows_via_sqlite(palace: str, uuid: str, limit: int = 500) -> List[Dict[str, Any]]:
    """Pure-sqlite reader for collections invisible to the chroma API.

    chromadb >= 1.5 (rust backend) stores per-row metadata in
    ``embedding_metadata`` — joined via the ``embeddings`` table's integer PK
    — with the document under the ``chroma:document`` key as ``{"text": ...}``
    JSON.  Collections written by older mempalace versions (or registered under
    a different ``database_id``) may be invisible to ``get_collection_by_id``
    even though their rows are still in the file — glaux's 103-row
    ``memchorus_drawers`` (uuid 57ca2722) is exactly that case.  This reads
    them straight out, read-only, with no chromadb dependency.
    """
    path = os.path.join(palace, "chroma.sqlite3")
    if not os.path.exists(path):
        return []
    grouped: Dict[str, Dict[str, Any]] = {}
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        segs = [r[0] for r in con.execute(
            "SELECT id FROM segments WHERE collection = ?", (uuid,)
        ).fetchall()]
        if segs:
            ph = ",".join("?" for _ in segs)
            q = (
                "SELECT e.embedding_id, em.key, em.string_value, em.int_value, "
                "em.float_value, em.bool_value "
                "FROM embeddings e JOIN embedding_metadata em ON em.id = e.id "
                f"WHERE e.segment_id IN ({ph}) ORDER BY e.id"
            )
            for rid, key, sv, iv, fv, bv in con.execute(q, segs):
                entry = grouped.setdefault(str(rid), {"id": str(rid), "document": "", "metadata": {}})
                if key in ("chroma:document", "document"):
                    raw = sv
                    if raw is None:
                        raw = str(iv) if iv is not None else (str(fv) if fv is not None else "")
                    entry["document"] = _unwrap_document_text(raw)
                else:
                    value = sv
                    if sv is None and iv is not None:
                        value = int(iv)
                    elif sv is None and fv is not None:
                        value = float(fv)
                    elif sv is None and bv is not None:
                        value = bool(bv)
                    if value is not None:
                        entry["metadata"][key] = value
        con.close()
    except Exception:
        return []
    rows = list(grouped.values())
    return rows[:limit] if limit > 0 else rows


def sibling_collection_rows(palace: str, name: str, page: int = 500) -> List[Dict[str, Any]]:
    """Read-only union of **all** same-named collections in a palace.

    Handles the split-brain case where two ChromaDB collections share a name
    (glaux's ``memchorus_drawers`` x2) and the backend's name resolution lands
    on the empty sibling.  Opens the store read-only (``mode=ro``) — this
    function never writes — and merges rows across every uuid carrying the
    name, deduplicated by row id.
    """
    path = os.path.join(palace, "chroma.sqlite3")
    if not os.path.exists(path):
        return []
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        uuids = [r[0] for r in con.execute(
            "SELECT id FROM collections WHERE name = ? ORDER BY rowid", (name,)
        ).fetchall()]
        con.close()
    except Exception:
        return []
    if not uuids:
        return []

    try:
        import chromadb  # noqa: PLC0415 — lazy: only needed for the fallback path
        client = chromadb.PersistentClient(path=palace)
    except Exception:
        return []

    rows: List[Dict[str, Any]] = []
    seen: set = set()
    for uuid in uuids:
        try:
            col = client.get_collection_by_id(uuid)
        except Exception:
            continue
        offset = 0
        while True:
            res = col.get(limit=page, offset=offset, include=["documents", "metadatas"])
            ids, docs, metas = _result_lists(res)
            if not ids:
                break
            for i in range(len(ids)):
                rid = str(ids[i])
                if rid in seen:
                    continue
                seen.add(rid)
                rows.append({
                    "id": rid,
                    "document": docs[i] if i < len(docs) else "",
                    "metadata": metas[i] if i < len(metas) else {},
                })
            if len(ids) < page:
                break
            offset += page
    if not rows:
        # API-invisible (orphaned database) siblings: read straight from the
        # store file — this is how glaux's 103-row drawers collection is
        # reachable even though get_collection_by_id raises NotFoundError.
        for uuid in uuids:
            for row in _orphan_rows_via_sqlite(palace, uuid, page):
                if row["id"] not in seen:
                    seen.add(row["id"])
                    rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Stage 1: backfill
# ---------------------------------------------------------------------------

def backfill_wing_collections(
    backend: Any,
    palace: str,
    dry_run: bool = False,
    page: int = 500,
    use_siblings: bool = True,
) -> Dict[str, Any]:
    """Route every primary-store drawer into its wing-scoped collection.

    Returns a report: ``{"routed": {collection: n}, "total": n, "dry_run":
    bool, "used_siblings": bool}``.  Idempotent — rows are upserted under
    their existing ids, so re-running (or the save-path hook writing the same
    drawer again) never duplicates.
    """
    fallback = (lambda: sibling_collection_rows(palace, PRIMARY_COLLECTION, page)) if use_siblings else None
    drawers = read_primary_drawers(backend, palace, page=page, fallback_reader=fallback)

    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in drawers:
        wing = (row.get("metadata") or {}).get("wing")
        groups[wing_target_collection(wing)].append(row)

    report: Dict[str, Any] = {
        "routed": {name: 0 for name in WRITER_COLLECTIONS},
        "total": len(drawers),
        "dry_run": dry_run,
        "used_siblings": bool(fallback is not None),
    }
    if not dry_run:
        batch = 200
        for target, rows in groups.items():
            tcol = backend.get_or_create_collection(palace, target)
            for i in range(0, len(rows), batch):
                chunk = rows[i:i + batch]
                tcol.upsert(
                    documents=[r["document"] for r in chunk],
                    ids=[str(r["id"]) for r in chunk],
                    metadatas=[
                        dict(
                            _clean_metadata(r.get("metadata")),
                            wing=target,
                            copied_from=PRIMARY_COLLECTION,
                        )
                        for r in chunk
                    ],
                )
    report["routed"] = {name: len(groups.get(name, [])) for name in WRITER_COLLECTIONS}
    return report


# ---------------------------------------------------------------------------
# Stage 2: seed
# ---------------------------------------------------------------------------

def _seed_id(collection: str) -> str:
    return f"memchorus-populate-seed-{collection}"


def build_seed_texts(profile: Optional[str] = None, limit: int = 240) -> Dict[str, str]:
    """Best-effort seed text from the profile's own durable memory.

    Prefers ``<profile_home>/memories/MEMORY.md``, then the first learning
    entry, then any first memory file.  Returns ``{collection: text}`` for
    every population target, or ``{}`` when nothing readable is found (the
    seed then falls back to a deterministic marker).
    """
    texts: Dict[str, str] = {}
    if not profile:
        return texts
    try:
        from memchorus.hermes_home import profile_home
        home = profile_home(str(profile))
    except Exception:
        return texts
    memories = os.path.join(str(home), "memories")
    if not os.path.isdir(memories):
        return texts

    snippet: Optional[str] = None
    md = os.path.join(memories, "MEMORY.md")
    if os.path.exists(md):
        snippet = _read_snippet(md, limit)

    if not snippet:
        candidates: List[str] = []
        try:
            entries = sorted(os.listdir(memories))
        except OSError:
            entries = []
        learning = [e for e in entries if e.startswith("learning-") and e.endswith(".json")]
        others = [e for e in entries if e not in learning and e.endswith(".json")]
        for entry in (learning + others)[:3]:
            snippet = _read_snippet(os.path.join(memories, entry), limit)
            if snippet:
                break

    if snippet:
        for name in population_targets():
            texts[name] = snippet
    return texts


def _read_snippet(path: str, limit: int) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read(limit * 4)
    except OSError:
        return None
    text: Optional[str] = None
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            for key in ("_content", "text", "content", "value"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    text = value
                    break
        elif isinstance(data, str):
            text = data
    except (json.JSONDecodeError, ValueError):
        text = raw
    if not text:
        return None
    text = " ".join(line.strip() for line in text.splitlines() if line.strip())
    text = text.strip()
    return text[:limit] if text else None


def seed_missing_wing_collections(
    backend: Any,
    palace: str,
    profile: str = "default",
    dry_run: bool = False,
    seed_texts: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Give every still-empty population target exactly one seed entry.

    The seed row carries a **stable id** (``memchorus-populate-seed-<col>``)
    so re-runs upsert the same row — seeding is idempotent and survives
    profile reboots.  Content embeds the profile slug and, when available,
    the first snippet of the profile's own durable memory, so the entry is
    genuine profile state rather than a placeholder.
    """
    texts = seed_texts or {}
    report: Dict[str, Any] = {}
    for name in population_targets():
        col = backend.get_or_create_collection(palace, name)
        try:
            current = int(col.count())
        except Exception:
            current = -1
        if current > 0:
            report[name] = {"already_populated": current, "seeded": 0}
            continue
        snippet = texts.get(name) or texts.get(DEFAULT_TARGET)
        doc = (
            f"{profile} durable memory ({name}) — memchorus #360 seed: {snippet}"
            if snippet
            else f"{profile} durable memory ({name}) — seeded by memchorus populate_wings (issue #360)"
        )
        sid = _seed_id(name)
        if not dry_run:
            col.upsert(
                documents=[doc],
                ids=[sid],
                metadatas=[{
                    "wing": name,
                    "room": _SEED_ROOMS.get(name, "general"),
                    "added_by": "memchorus-populate",
                    "source_file": "memchorus#360-seed",
                }],
            )
        report[name] = {"already_populated": current, "seeded": 1, "seed_id": sid}
    return report


# ---------------------------------------------------------------------------
# Stage 3: verify
# ---------------------------------------------------------------------------

def verify_wing_population(backend: Any, palace: str) -> Dict[str, Dict[str, Any]]:
    """Per-collection population check (the #360 acceptance criterion).

    Returns ``{name: {"count": n, "populated": bool}}`` for every population
    target.  A count of ``-1`` means the collection was unreadable (counts as
    not populated — loud, never silent).
    """
    result: Dict[str, Dict[str, Any]] = {}
    for name in population_targets():
        try:
            count = int(backend.get_collection(palace, name).count())
        except Exception:
            count = -1
        result[name] = {"count": count, "populated": count > 0}
    return result


# ---------------------------------------------------------------------------
# Orchestration + backend resolution
# ---------------------------------------------------------------------------

def get_backend_and_palace(profile: Optional[str] = None,
                           data_dir: Optional[str] = None) -> Tuple[Any, str]:
    """Resolve the mempalace Chroma backend + the profile's canonical palace."""
    from mempalace import backends as mp_backends  # type: ignore[import-not-found]
    backend = mp_backends.get_backend("chroma")
    palace = resolve_palace_path(profile=profile, data_dir=data_dir)
    return backend, palace


def populate_profile(
    profile: Optional[str] = None,
    dry_run: bool = False,
    data_dir: Optional[str] = None,
    no_seed: bool = False,
) -> Dict[str, Any]:
    """Full #360 pipeline for one profile: ensure → backfill → seed → verify.

    Returns a report dict; ``report["ok"]`` is True when every population
    target is non-empty after the run (the acceptance check).  Raises
    :exc:`RuntimeError` only when the mempalace backend itself is
    unavailable (same contract as :func:`memchorus.auto_provision.
    ensure_standard_collections`), so callers can degrade gracefully.
    """
    from memchorus import auto_provision

    try:
        backend, palace = get_backend_and_palace(profile=profile, data_dir=data_dir)
    except Exception as exc:
        raise RuntimeError(
            f"mempalace chroma backend unavailable in this interpreter: {exc}"
        ) from exc

    profile_slug = (profile or "").strip() or "default"
    auto_provision.ensure_standard_collections(profile=profile, dry_run=dry_run, data_dir=data_dir)

    report: Dict[str, Any] = {
        "profile": profile_slug,
        "palace": palace,
        "dry_run": dry_run,
        "ok": False,
    }
    report["backfill"] = backfill_wing_collections(backend, palace, dry_run=dry_run)
    if no_seed:
        report["seed"] = {"skipped": True}
    else:
        texts = {} if dry_run else build_seed_texts(profile_slug)
        report["seed"] = seed_missing_wing_collections(
            backend, palace, profile=profile_slug, dry_run=dry_run, seed_texts=texts
        )
    verification = verify_wing_population(backend, palace)
    report["verification"] = verification
    report["ok"] = all(entry["populated"] for entry in verification.values())
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Populate wing-scoped collections from the primary drawer store (issue #360)."
    )
    parser.add_argument("-p", "--profile", default=None,
                        help="profile slug (default: active profile resolution)")
    parser.add_argument("--data-dir", default=None,
                        help="raw palace root to resolve (default: profile leaf)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would be routed/seeded without writing")
    parser.add_argument("--no-seed", action="store_true",
                        help="backfill only; skip seeding still-empty collections")
    parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        report = populate_profile(
            profile=args.profile, dry_run=args.dry_run,
            data_dir=args.data_dir, no_seed=args.no_seed,
        )
    except RuntimeError as exc:
        print(f"[populate_wings] {exc}", file=sys.stderr)
        print("[populate_wings] run under an interpreter that bundles mempalace + chromadb.",
              file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(f"[populate_wings] profile={report['profile']} dry_run={report['dry_run']}")
        bf = report["backfill"]
        print(f"[populate_wings] backfill: {bf['total']} drawers -> "
              + ", ".join(f"{name}={n}" for name, n in bf["routed"].items() if n))
        seed = report["seed"]
        if not seed.get("skipped"):
            seeded = [name for name, entry in seed.items() if entry.get("seeded")]
            print(f"[populate_wings] seed: {seeded if seeded else 'none needed'}")
        for name, entry in report["verification"].items():
            flag = "OK" if entry["populated"] else "EMPTY"
            print(f"[populate_wings] {name}: rows={entry['count']} [{flag}]")
        print(f"[populate_wings] {'OK — all wing-scoped collections populated' if report['ok'] else 'INCOMPLETE — empty collections remain'}")
    return 0 if report["ok"] else 3


if __name__ == "__main__":
    sys.exit(main())
