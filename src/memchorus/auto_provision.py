"""Auto-provision the standard MemChorus collection set for a profile.

Issue #356 fix
--------------

A freshly-initialized profile previously received only the collections it had
*already written to*: ChromaDB collections are created lazily on write, via
mempalace's ``get_or_create_collection``.  Closet + writer-wing collections
that were never written to were therefore absent.  Concretely, glaux's palace
was missing ``memchorus_closets`` and ``memchorus_decisions``.

This module ensures the **full standard set** exists up front for every
profile:

    memchorus_drawers      primary drawer store
    memchorus_closets      ranking-boost corpus
    memchorus_decisions    writer wing
    memchorus_learning     writer wing
    memchorus_general      writer wing
    memchorus_workspace    writer wing / working state

The set is derived from :data:`memchorus.wing_isolation.SHARED_WRITER_WINGS`
plus the two mempalace-level collections (drawers + closets), so it stays in
lock-step with the writer's source of truth and cannot drift.

Provisioning is idempotent (get-or-create) and degrades gracefully: it raises
:exc:`RuntimeError` (never a bare crash) when the mempalace Chroma backend is
unavailable, so :mod:`memchorus.auto_init` can wrap it best-effort and still
complete init for a profile whose backend is not importable in the current
interpreter.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

# The two mempalace-level collections every MemChorus profile needs.  Named
# ``memchorus_*`` (not ``mempalace_*``) to match the deployed per-fleet
# namespace the writer/reader already use; see wing_isolation.SHARED_WRITER_WINGS.
PRIMARY_COLLECTION = "memchorus_drawers"
CLOSETS_COLLECTION = "memchorus_closets"


def expected_collections() -> List[str]:
    """Return the ordered standard collection set for a MemChorus profile.

    Primary + closets + the shared writer wings (sorted for a stable order).
    This is the set :func:`ensure_standard_collections` guarantees exists.
    """
    from memchorus.wing_isolation import SHARED_WRITER_WINGS  # lazy: keep import light
    wings = sorted(SHARED_WRITER_WINGS)
    return [PRIMARY_COLLECTION, CLOSETS_COLLECTION, *wings]


def resolve_palace_path(profile: Optional[str] = None,
                        data_dir: Optional[str] = None) -> str:
    """Resolve the profile's canonical palace leaf dir.

    Mirrors :func:`memchorus.auto_init.generate_config`'s resolution exactly
    (``profile_home/<name>/.mempalace/palace`` funnelled through the shared
    :func:`memchorus.palace_path.palace_data_dir` resolver) so the provision
    step and the writer/reader agree on the palace by construction.
    """
    from memchorus import palace_path
    from memchorus.hermes_home import profile_home

    profile = (profile or "").strip() or "default"
    root = data_dir or str(profile_home(profile) / ".mempalace" / "palace")
    return str(palace_path.palace_data_dir(root))


def ensure_standard_collections(profile: Optional[str] = None,
                                dry_run: bool = False,
                                data_dir: Optional[str] = None
                                ) -> Tuple[List[str], Dict[str, int], str]:
    """Ensure the standard collection set exists for ``profile``'s palace.

    Parameters
    ----------
    profile :
        Agent/human slug; defaults to the active profile resolution rules.
    dry_run :
        If true, only resolve and report the expected set (no writes).
    data_dir :
        Optional raw palace root; resolved to the canonical leaf if given.

    Returns
    -------
    (ensured_names, row_counts, backend)
        ``ensured_names`` is the standard set; ``row_counts`` maps each name to
        its current document count (``-1`` when unreadable); ``backend`` is the
        backend name used (or ``"dry-run"``).

    Raises
    ------
    RuntimeError
        If the mempalace Chroma backend is unavailable in this interpreter
        (e.g. the current venv does not bundle mempalace).
    """
    names = expected_collections()
    if dry_run:
        return names, {}, "dry-run"

    palace = resolve_palace_path(profile=profile, data_dir=data_dir)
    try:
        from mempalace import backends as mp_backends  # type: ignore[import-not-found]
        backend = mp_backends.get_backend("chroma")
    except Exception as exc:  # ImportError / BackendUnavailableError
        raise RuntimeError(
            f"mempalace chroma backend unavailable in this interpreter: {exc}"
        ) from exc

    ensured: List[str] = []
    counts: Dict[str, int] = {}
    for name in names:
        col = backend.get_or_create_collection(palace, name)
        ensured.append(name)
        try:
            counts[name] = int(col.count())
        except Exception:
            counts[name] = -1
    return ensured, counts, "chroma"


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Ensure the standard MemChorus collection set for a profile (issue #356)."
    )
    parser.add_argument("-p", "--profile", default=None,
                        help="profile slug (default: active profile resolution)")
    parser.add_argument("--data-dir", default=None,
                        help="raw palace root to resolve (default: profile leaf)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report the expected set without writing")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        ensured, counts, backend = ensure_standard_collections(
            profile=args.profile, dry_run=args.dry_run, data_dir=args.data_dir
        )
    except RuntimeError as exc:
        print(f"[auto_provision] {exc}")
        print(f"[auto_provision] expected set: {expected_collections()}")
        print("[auto_provision] run under the mempalace MCP venv, e.g.:")
        print("  ~/.hermes/tools/mempalace-mcp-venv/bin/memchorus-provision -p <profile>")
        return 2

    if args.dry_run:
        print(f"[auto_provision] dry-run; would ensure: {ensured}")
        return 0

    for name in ensured:
        print(f"[auto_provision] ensured {name} (rows={counts.get(name)})")
    print(f"[auto_provision] OK: {len(ensured)} standard collections present (backend={backend})")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
