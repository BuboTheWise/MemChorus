"""memchorus-heal-palace — repair a profile's ChromaDB store.

Repairs the three init-robustness failure modes covered by issues #358,
#364 and #369:

* ``fake-sqlite`` placeholder instead of a real DB.
* ``chroma.sqlite3`` created as a DIRECTORY shadowing the file (real DB nested
  inside) — promoted to the canonical leaf, data preserved.
* missing / never-initialised palace — standard collections provisioned.

Exit codes: 0 = healthy after repair, 1 = repair attempted but still not
healthy, 2 = profile/store could not be classified.
"""
from __future__ import annotations

import argparse
import sys
from typing import Optional, Sequence


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="memchorus-heal-palace",
        description="Repair a profile's ChromaDB store (issues #358/#364/#369).",
    )
    parser.add_argument(
        "-p", "--profile", default="default",
        help="Profile slug to repair (default: default).",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Classify and print the planned action without writing.",
    )
    args = parser.parse_args(argv)

    from memchorus import palace_store

    try:
        before = palace_store.classify(profile=args.profile)
    except Exception as exc:
        print(f"[error] could not classify store for {args.profile!r}: {exc}")
        return 2

    print(f"profile={before.profile!r} state={before.state.value} "
          f"leaf={before.leaf}")
    if before.collections:
        print(f"  collections: {before.collections}")

    if before.state is palace_store.StoreState.HEALTHY:
        print("[ok] store already healthy — no-op")
        return 0

    if args.dry_run:
        report = palace_store.heal(profile=args.profile, dry_run=True)
        for action in report.actions:
            print(f"  {action}")
        return 0

    report = palace_store.heal(profile=args.profile)
    for action in report.actions:
        print(f"[heal] {action}")

    if report.ok:
        after = palace_store.verify(profile=args.profile)
        print(f"[ok] repaired: {after.detail}")
        return 0

    print(f"[fail] still not healthy after heal: "
          f"{report.after.value} — {report.actions[-1] if report.actions else ''}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
