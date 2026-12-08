"""ChromaDB store integrity check (issues #358 / #364 / #369).

Wraps :mod:`memchorus.palace_store` to classify every known profile store and
FAIL the doctor check if any is not a valid, openable ChromaDB:

* ``fake_sqlite`` — an 11-byte ``fake-sqlite`` placeholder instead of a DB.
* ``dir_as_db``   — a directory shadowing the ``chroma.sqlite3`` filename,
                    with the real DB nested inside it.
* ``corrupt``     — a file that is not a readable SQLite database.
* ``absent``      — the canonical store path does not exist at all.

A healthy store is a real SQLite file that opens and exposes Chroma's
``collections`` table.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - annotation only
    from memchorus.install_doctor import CheckResult


def check_chroma_db_integrity() -> "CheckResult":
    """Return a :class:`CheckResult` describing fleet-wide store health."""
    from memchorus.install_doctor import CheckResult, PASS, WARN, FAIL
    from memchorus import palace_store

    try:
        profiles = palace_store.all_profiles()
    except Exception as exc:  # pragma: no cover - resolver failure
        return CheckResult(
            name="chroma_db_integrity",
            status=WARN,
            message=f"profile enumeration failed: {exc}",
        )

    bad: list[tuple[str, str, str]] = []
    for prof in profiles:
        try:
            report = palace_store.classify(profile=prof)
        except Exception as exc:  # pragma: no cover - defensive
            bad.append((prof, "error", str(exc)))
            continue
        if report.state is not palace_store.StoreState.HEALTHY:
            bad.append((prof, report.state.value, report.detail))

    if bad:
        hint_lines = [f"  - {p}: {state} — {detail}" for p, state, detail in bad]
        return CheckResult(
            name="chroma_db_integrity",
            status=FAIL,
            message=(f"ChromaDB store unhealthy in {len(bad)} profile(s) "
                     f"({'; '.join(sorted(set(b[1] for b in bad)))})"),
            hint=("\n".join(hint_lines) +
                  "\nRepair with 'memchorus-heal-palace -p <profile>'."),
        )

    return CheckResult(
        name="chroma_db_integrity",
        status=PASS,
        message="all profile ChromaDB stores are valid, openable ChromaDBs",
    )
