"""Auto-generate MemChorus routing configuration for new agents / humans.

This module removes the manual YAML-editing step so a fresh install needs
nothing more than ``pip install memchorus[mcp]`` to become fully operational.

Usage
-----
CLI (wired via setup.py entry_points): ::

    memchorus-init --profile my_agent

Python API: ::

    from memchorus.auto_init import generate_config, enable_plugin
    yaml_text = generate_config(profile="my_agent")
"""

from __future__ import annotations

import os
import re
import sys
import textwrap
from collections.abc import Mapping
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from memchorus import palace_path
from memchorus.hermes_home import (
    active_profile_name,
    hermes_home,
    profile_home,
    profile_config_path,
)

# ---------------------------------------------------------------------------
# PyYAML guard — it is in core install_requires so this should never fire,
# but keep the message in case someone does a bare ``pip install memchorus``.
# ---------------------------------------------------------------------------

try:
    import yaml  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - install_requires guarantees pyyaml
    raise RuntimeError(
        "PyYAML is required for config generation.\n"
        "Install via: pip install 'memchorus>=2.0.0'"
    ) from None

# ---------------------------------------------------------------------------
# Constants — sensible defaults that work for 95 % of agents out of the box.
# ---------------------------------------------------------------------------

# Issue #283 item 2: fresh installs default state to live *inside the profile
# home* rather than a sibling ~/.mempalace tree. The wing_isolation convention
# (commit 86995b5) established ``.mempalace/palace`` as the per-profile leaf;
# all profiles use this layout for data isolation.
DEFAULT_DATA_DIR = str(Path(hermes_home()) / ".mempalace" / "palace")

_WING_MAP_TEMPLATE: dict[str, list[str]] = {
    "DECISION": ["project", "design", "architecture"],
    "LEARNING": ["session_meta", "patterns", "workflows"],
    "MISTAKE": ["error_patterns", "debugging", "lessons"],
    "RESULT": ["outcomes", "deliverables"],
}

#: Standard significance categories every profile ``wing_map`` MUST route.
#: MISTAKE and RESULT are the two added by issue #355 — before the fix, a
#: profile whose config ``wing_map`` omitted them routed errors and results to
#: the ``DEFAULT`` catch-all wing instead of the correct ``memchorus_learning``
#: / ``memchorus_general`` wings, so drawer/room-scoped reads never found them.
STANDARD_CATEGORIES: Tuple[str, ...] = ("DECISION", "LEARNING", "MISTAKE", "RESULT")


# ---------------------------------------------------------------------------
# Profile resolution (issue #352)
# ---------------------------------------------------------------------------

def _effective_profile(explicit: Optional[str]) -> str:
    """Resolve the profile the installer acts on (issue #352).

    Precedence:

    1. An explicit ``-p <name>`` / ``profile=`` argument — always wins.
    2. ``$HERMES_KANBAN_PROFILE`` — the Kanban dispatcher's binding.
    3. The active profile derived from ``$HERMES_HOME`` (falling back to
       ``$HERMES_PROFILE``) via :func:`active_profile_name` — the
       ``hermes -p <name>`` / agent-terminal case, where ``$HERMES_HOME`` is
       already scoped to ``.../profiles/<name>`` and ``$HERMES_PROFILE`` is
       usually not set.
    4. ``"default"`` (handled inside :func:`active_profile_name`).

    Before issue #352 this fell straight through to ``"default"`` in the
    agent-terminal case: the config *file* correctly landed in the profile's
    own home (``hermes_home()`` honours ``$HERMES_HOME``), but its ``data_dir``
    resolved to the default profile's shared global palace
    (``<base>/.mempalace/palace``) — so a bare ``memchorus-init`` inside a
    profile-scoped shell gave that profile a cross-profile, shared palace.
    """
    if explicit:
        return explicit
    env = os.environ.get("HERMES_KANBAN_PROFILE", "").strip()
    if env:
        return env
    return active_profile_name()


# ---------------------------------------------------------------------------
# Core generators
# ---------------------------------------------------------------------------

def _build_wing_map(profile_name: str) -> dict[str, list[str]]:
    """Build a namespaced wing map so profiles don't collide.

    The ``default`` profile keeps the canonical un-prefixed wing keys for
    backward-compatibility; every other profile gets ``<slug>_PREFIXED`` keys.

    Reader-side contract (GH-297): ``MemPalaceMemorySource._resolve_wing()``
    resolves the prefixed keys when constructed with the matching
    ``profile_name`` config (injected by ``auto_bootstrap``).  Values are room
    *lists* — the reader normalises them to the canonical shared writer wings
    (``memchorus_decisions`` / ``memchorus_learning`` / ``memchorus_general``)
    before the MCP save call, so drawers land in the shared ``memchorus_*``
    namespace that ``wing_isolation`` audits.
    """
    wmap: dict[str, list[str]] = {}
    prefix = "" if profile_name == "default" else f"{profile_name}_"
    for base_wing, rooms in _WING_MAP_TEMPLATE.items():
        wmap[f"{prefix}{base_wing}"] = list(rooms)  # defensive copy
    return wmap


# ---------------------------------------------------------------------------
# Issue #355 — wing_map completeness guard, audit, and config heal
#
# The four templates and every profile config on this box already carry
# MISTAKE + RESULT, so the "missing wings" state the issue reports is
# historical (those configs were regenerated after the issue was filed).  The
# remaining deliverable is the *guarantee* that no profile's wing_map can be
# incomplete again: a completeness audit (which profiles are incomplete), a
# completeness guard (a wing_map is only complete if it contains the standard
# categories), and a config heal / migration tool that adds the missing wings
# to an existing config in place.  These are pure + one I/O helper, so they are
# unit-testable without touching a live profile config.
# ---------------------------------------------------------------------------

def wing_map_missing_standard(wing_map, profile_name: str = "default") -> List[str]:
    """Standard categories absent from *wing_map* (bare or ``<profile>_<cat>``).

    Accepts a raw ``wing_map`` mapping (the value under
    ``mempalace_config.mempalace_routing.wing_map``).  A category counts as
    present if ANY key equals it or ends with ``_<CATEGORY>`` — the
    profile-prefixed form written by :func:`_build_wing_map` for non-default
    profiles.  Returns ``[]`` when the map is complete, otherwise the missing
    categories in :data:`STANDARD_CATEGORIES` order.

    This is the programmatic "identify incomplete wing_maps" step of issue
    #355 — point it at every profile config and the union of non-empty results
    is the set of profiles that need healing.
    """
    keys = set()
    if isinstance(wing_map, Mapping):
        keys = {str(k).upper() for k in wing_map.keys()}
    return [
        cat
        for cat in STANDARD_CATEGORIES
        if not any(k == cat or k.endswith("_" + cat) for k in keys)
    ]


def ensure_complete_wing_map(wing_map, profile_name: str = "default") -> dict:
    """Return a wing_map guaranteed to contain every standard category.

    Starts from the complete template (``_build_wing_map(profile)``) and overlays
    the caller's existing entries on top — so custom wings are preserved (existing
    wins on a key conflict) while the standard wings DECISION / LEARNING / MISTAKE
    / RESULT are always present.  Idempotent: re-running on an already-complete
    map returns an equivalent map.

    This is the completeness guard: the reader-side fallback in
    ``MemPalaceMemorySource._resolve_wing`` (GH-297) treats a *partial* config
    wing_map as authoritative and falls through to ``DEFAULT`` for any category
    it lacks — exactly the misrouting issue #355 describes.  Passing a config's
    wing_map through this guard closes that gap at the source.
    """
    complete = _build_wing_map(profile_name)
    if isinstance(wing_map, Mapping):
        for key, value in wing_map.items():
            complete[key] = value
    return complete


def heal_profile_wing_map(cfg_path, profile_name: Optional[str] = None) -> dict:
    """Add missing standard wings to an existing config's ``wing_map`` in place.

    Reads the ``memchorus.yaml`` at *cfg_path*, inspects
    ``mempalace_config.mempalace_routing.wing_map``, and — when any standard
    category (DECISION / LEARNING / MISTAKE / RESULT) is absent — merges in the
    missing template entries (preserving every existing custom wing) and writes
    the healed config back atomically.  When the map is already complete this is
    a no-op and the file is left untouched.

    This is the "bootstrap fix / config migration tool" recommended by issue
    #355: run it across every profile config to guarantee no profile is missing
    the MISTAKE / RESULT wings, and again after any config is regenerated.

    Returns a report dict::

        {"profile": str, "missing": list[str], "changed": bool, "path": str}

    ``profile`` is the slug used for key prefixing (``"default"`` for un-prefixed
    maps), ``missing`` the standard categories that were absent (empty when the
    config was already complete), and ``changed`` whether the file was rewritten.
    """
    path = Path(cfg_path)
    if not path.exists():
        raise FileNotFoundError(f"config not found: {path}")

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    data: dict = raw if isinstance(raw, dict) else {}
    mc_raw = data.get("mempalace_config")
    mc: dict = mc_raw if isinstance(mc_raw, dict) else {}
    data["mempalace_config"] = mc
    routing_raw = mc.get("mempalace_routing")
    routing: dict = routing_raw if isinstance(routing_raw, dict) else {}
    mc["mempalace_routing"] = routing

    wm_raw = routing.get("wing_map")
    wing_map: dict = wm_raw if isinstance(wm_raw, dict) else {}

    # Determine the profile slug used for key prefixing.  An explicit argument
    # wins; otherwise infer from the config: a map with bare (un-prefixed)
    # standard keys is the default profile, otherwise the profile directory name
    # (e.g. ``.../profiles/cthugha/memchorus.yaml`` -> ``"cthugha"``).
    if profile_name:
        slug = profile_name
    else:
        parent = path.parent.name
        if parent in ("profiles", "memchorus", ".hermes", "hermes", ""):
            slug = "default"
        else:
            slug = parent

    missing = wing_map_missing_standard(wing_map, slug)
    changed = bool(missing)
    if changed:
        routing["wing_map"] = ensure_complete_wing_map(wing_map, slug)
        new_text = yaml.safe_dump(data, sort_keys=False, default_flow_style=False)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(new_text)
        os.replace(tmp, path)

    return {"profile": slug, "missing": missing, "changed": changed, "path": str(path)}


def generate_config(profile: Optional[str] = None,
                    data_dir: Optional[str] = None) -> str:
    """Return a complete ``memchorus.yaml`` as a YAML string.

    Parameters
    ----------
    profile :
        Agent/human slug (e.g. ``"my_agent"``).  Resolution follows
        :func:`_effective_profile`: explicit argument, then
        ``$HERMES_KANBAN_PROFILE``, then the active profile derived from
        ``$HERMES_HOME`` (issue #352), then ``"default"``.
    data_dir :
        Absolute path on disk where MemPalace stores its durable files.
        Defaults to ``~/.mempalace/<profile>``.

    Writer/reader agreement, by construction:

    The ``data_dir`` recorded below is computed by calling the single shared
    resolver :func:`memchorus.palace_path.palace_data_dir` on the configured
    root — the exact same function the MCP reader
    (:func:`mempalace_memory_source._normalize_palace_args`) delegates to when
    it opens ``chroma.sqlite3``. Both call sites therefore funnel through one
    code path for the parent-vs-leaf decision, so writer and reader agree
    structurally rather than by two independent constants coinciding.

    Returns
    -------
    str
        YAML ready for ``Path.write_text()`` or CLI stdout emission.
    """
    profile = _effective_profile(profile)

    # Issue #283 item 2 + wing_isolation convention: scope state per profile
    # inside that profile's home at ``.mempalace/palace`` (the per-profile
    # leaf established by commit 86995b5). The default profile lands at the
    # same dir as the DEFAULT_DATA_DIR constant above; named profiles are
    # isolated under their own ``profiles/<name>/.mempalace/palace`` tree.
    data_dir = (data_dir or str(profile_home(profile) / ".mempalace" / "palace"))
    data_dir = str(os.path.expanduser(data_dir)) if "~" in str(data_dir) else str(data_dir)
    # Single decision point: resolve parent-vs-leaf through the shared
    # resolver so the recorded config and the reader's own resolution can
    # never disagree (see palace_path.palace_data_dir for the rules).
    resolved_ddir = str(palace_path.palace_data_dir(data_dir))

    mp_cfg: dict[str, object] = {
        "python_bin": "{hermes_venv}/bin/python3",
        "mcp_timeout": 15,
        "skip_mcp": False,
    }

    config_dict: dict[str, object] = {}
    if profile != "default":
        config_dict["profile_name"] = profile

    # --- mempalace_config section ------------------------------------------
    # GH-325: ``routing.source`` is the required marker that makes the
    # ``mempalace_routing`` section *active*.  Without it the section is
    # treated as a silent no-op fallback — wing-scoped writes succeed but
    # are unresolvable by drawer/room queries.  Always inject it.
    config_dict["mempalace_config"] = {
        "data_dir": resolved_ddir,
        "mempalace_routing": {
            "routing.source": "chroma",
            "wing_map": _build_wing_map(profile),
        },
        "runtime": {"mempalace_home": resolved_ddir},
    }

    # --- hermes_default_config section -------------------------------------
    config_dict["hermes_default_config"] = mp_cfg.copy()

    # --- balance section (#209 working-state surface (b)): corpus-imbalance
    #      diagnostic.  OFF by default — enabling it makes on_pre_llm_call
    #      inject a single one-line note INSIDE the [MemChorus Memory Recall]
    #      block whenever the corpus is classified "all-lessons, no-current-work".
    #      Keys (spec §8, mirrored in corpus_balancer defaults):
    #        enabled             gate (OFF by default — opt-in)
    #        mode                "archive" suppresses the diagnostic for a
    #                            deliberately lessons-only profile
    #        project_min_ratio   M1 floor (fraction of corpus that must be
    #                            active-project working-state)
    #        settled_threshold   M2 ceiling (fraction that is settled
    #                            knowledge before the "past-dominant" flag)
    #        settled_wings       whitelist of "settled" wings
    #        settled_rooms       whitelist of "settled" rooms
    config_dict["balance"] = {
        "enabled": False,
        "mode": "",
        "project_min_ratio": 0.05,
        "settled_threshold": 0.50,
        "settled_wings": [
            "memchorus_learning",
            "memchorus_decisions",
            "memchorus_general",
            "self-improvement",
        ],
        "settled_rooms": [
            "lessons-learned",
            "corrections",
            "diary",
            "evolution-reports",
            "research-archival",
            "pattern-recognition",
        ],
    }

    return yaml.dump(config_dict, default_flow_style=False, sort_keys=False)


# ---------------------------------------------------------------------------
# Filesystem writers — idempotent, profile-aware
# ---------------------------------------------------------------------------

def _resolve_config_path(profile: str) -> Path:
    """Return the target config path for *profile*."""
    if profile == "default":
        return hermes_home() / "memchorus.yaml"
    dst = profile_home(profile) / "memchorus.yaml"
    return dst


def _legacy_global_palace_roots() -> List[Path]:
    """The two *legacy shared-global* palace roots, which pre-date
    per-profile isolation and are shared across *every* profile:

        ~/.config/mempalace/palace
        ~/.mempalace/palace

    Exposed as a function (not a module-level constant) so tests can point
    these at a per-test home without relying on ``Path.home()`` — on Windows
    that reads ``%USERPROFILE%`` rather than ``$HOME``, so the roots must be
    resolvable independently of whichever env var the host honours.
    """
    return [
        Path.home() / ".config" / "mempalace" / "palace",
        Path.home() / ".mempalace" / "palace",
    ]


def write_config(profile: Optional[str] = None,
                 data_dir: Optional[str] = None) -> Path:
    """Generate *and* write a config file. Returns the destination path.

    Prints an ``[ok]`` or ``[warn]`` message to stdout/stderr so callers
    (CLI hooks, scripts) can inspect exit code alone for success/failure.
    """
    profile = _effective_profile(profile)

    # Issue #352 — validate the per-profile palace contract: a *named*
    # profile whose data_dir lands on the default profile's canonical
    # leaf writes into the shared global palace, i.e. a cross-profile
    # collision.  The default path itself is now per-profile (see
    # :func:`_effective_profile`), so this only fires for a deliberate
    # ``data_dir=`` override — warn rather than block, since a shared
    # data root is sometimes intentional (documented ``--data-dir`` use).
    effective_data_dir = data_dir or str(profile_home(profile) / ".mempalace" / "palace")
    effective_data_dir = (str(os.path.expanduser(effective_data_dir))
                          if "~" in str(effective_data_dir)
                          else str(effective_data_dir))
    default_leaf = str(profile_home("default") / ".mempalace" / "palace")
    if (profile != "default"
            and Path(effective_data_dir).resolve() == Path(default_leaf).resolve()):
        print(
            f"[warn] profile '{profile}' data_dir {effective_data_dir} is the "
            f"default profile's shared global palace — cross-profile "
            f"collision (issue #352). Pass a per-profile --data-dir to "
            f"opt in deliberately.",
            file=sys.stderr,
        )

    # Issue #359 — the legacy shared-global roots, which predate per-profile
    # isolation and are shared across *every* profile:
    #   ~/.config/mempalace/palace   and   ~/.mempalace/palace
    # The #352 check above only catches the default profile's canonical leaf;
    # these two older roots are a second shared location that check misses.
    # A profile whose data_dir resolves to either (or anywhere under it) is
    # writing into a cross-profile store — exactly the regression issue #359
    # caught on the nyarlathotep profile (runtime.mempalace_home).  Warn
    # rather than block: a deliberately shared store is a documented
    # --data-dir opt-in, but it must be deliberate, not accidental.  Fires
    # for *any* profile (including "default"), because these roots are not
    # per-profile paths by construction — the acceptance criterion is "no
    # global/shared references" for every profile.
    global_roots = _legacy_global_palace_roots()
    effective_path = Path(effective_data_dir).resolve()
    for root in global_roots:
        if effective_path == root or effective_path.is_relative_to(root):
            print(
                f"[warn] profile '{profile}' data_dir {effective_data_dir} "
                f"is the legacy shared global palace {root} — not a "
                f"per-profile path (issue #359). Pass a per-profile "
                f"--data-dir (e.g. "
                f"{profile_home(profile) / '.mempalace' / 'palace'}) to "
                f"isolate this profile, or re-run with the default to "
                f"opt in deliberately.",
                file=sys.stderr,
            )
            break

    dst = _resolve_config_path(profile)
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)

    existing = dst.read_text() if dst.exists() else ""
    desired = generate_config(profile=profile, data_dir=data_dir)

    if existing and existing.strip() == desired.strip():
        print(f"[skip] {dst} already up-to-date")
        return dst

    # Atomic write — temp file then rename prevents partial corruption on crash.
    tmp = dst.with_suffix(".tmp")
    try:
        tmp.write_text(desired)
        os.replace(tmp, dst)
    except OSError as exc:
        print(f"[error] failed to write {dst}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    print(f"[ok] routing config written to {dst}")
    return dst


# ---------------------------------------------------------------------------
# Plugin enablement helper (edits ~/.hermes/config.yaml safely)
# ---------------------------------------------------------------------------

#: A plugin name is an identifier: starts with a letter, then letters, digits,
#: ``.``, ``_`` or ``-`` (e.g. ``memchorus``, ``mempalace-mcp``).  This is a
#: secondary guard — the primary rejection of YAML booleans/numbers/None is a
#: *type* check, because ``true`` would otherwise match this pattern as a string.
_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*$")

#: Strings that are almost certainly a YAML 1.1 boolean-coercion artifact
#: (``true``/``false`` in any case), not a real plugin name.  A plugin literally
#: called "true" is indistinguishable from the config bug this guard exists to
#: catch (``import true``), so reject them case-insensitively (GH-#335).
_BOOL_LIKE_STRINGS = {"true", "false"}


def validate_enabled_entries(entries) -> Tuple[List[str], List[object]]:
    """Split a raw ``plugins.enabled`` list into valid plugin names and the
    entries that are not.

    A valid entry is a non-empty string that matches :data:`_PLUGIN_NAME_RE`
    and is not a boolean-like word (``true``/``false``, any case).  Everything
    else — bare YAML booleans, numbers, ``None``, nested collections, and empty
    / whitespace-only strings — is invalid.  These are YAML *type* errors, not
    plugin names, and loading one as a module (``import true``) is what raised
    the runtime error in GH-#335.

    Returns ``(valid, invalid)`` where ``valid`` is a list of clean plugin-name
    strings and ``invalid`` preserves the offending raw values (in order) for
    reporting.
    """
    valid: List[str] = []
    invalid: List[object] = []
    for entry in (entries or []):
        # bool must be tested before the ``str`` branch: it is a distinct YAML
        # type that must never be treated as a name, even though ``True``
        # stringifies to ``"true"`` which would pass the pattern above.
        if isinstance(entry, bool):
            invalid.append(entry)
        elif not isinstance(entry, str):
            invalid.append(entry)
        else:
            stripped = entry.strip()
            if (
                stripped
                and stripped.lower() not in _BOOL_LIKE_STRINGS
                and _PLUGIN_NAME_RE.fullmatch(stripped)
            ):
                valid.append(stripped)
            else:
                invalid.append(entry)
    return valid, invalid


def _coerce_enabled_list(raw) -> List[object]:
    """Normalise a raw ``plugins.enabled`` value to a list of entries.

    Handles the three shapes the config may take: a proper list, a bare scalar
    (``enabled: true`` / ``enabled: false`` / ``enabled: memchorus``), or an
    absent / null value.
    """
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return [raw]


def _resolve_hermes_config(profile: str) -> Path:
    if profile == "default":
        return hermes_home() / "config.yaml"
    return profile_config_path(profile)


def enable_plugin(profile: Optional[str] = None) -> bool:
    """Ensure ``memchorus`` appears in the ``plugins.enabled`` list.

    The existing ``enabled`` list is validated before anything is written
    (GH-#335): bare YAML booleans, numbers, ``None``, and empty strings are
    rejected and dropped — only clean plugin-name strings are kept.  A bare
    boolean such as ``enabled: true`` is normalised to a proper list instead
    of being treated as a single (unresolvable) entry.

    Returns ``True`` if the file was modified, ``False`` if the plugin is
    already correctly enabled (idempotent, file left untouched).
    """
    profile = _effective_profile(profile)

    cfg_path = _resolve_hermes_config(profile)
    if not cfg_path.exists():
        print(f"[info] skipping plugin enable — {cfg_path} not found",
              file=sys.stderr)
        return False

    text = cfg_path.read_text()
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        print(f"[error] {cfg_path} is not valid YAML: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if not isinstance(data, dict):
        data = {}

    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}

    raw_enabled = plugins.get("enabled")
    entries = _coerce_enabled_list(raw_enabled)
    valid, invalid = validate_enabled_entries(entries)

    for bad in invalid:
        print(f"[warn] plugins.enabled: rejecting {bad!r} — not a valid "
              f"plugin name (GH-#335)", file=sys.stderr)

    already = "memchorus" in valid
    if not already:
        valid.append("memchorus")

    if already and not invalid:
        print(f"[skip] memchorus already enabled in {cfg_path}")
        return False

    plugins["enabled"] = valid
    data["plugins"] = plugins
    new_text = yaml.safe_dump(data, sort_keys=False, default_flow_style=False)

    tmp = cfg_path.with_suffix(".tmp")
    try:
        tmp.write_text(new_text)
        os.replace(tmp, cfg_path)
    except OSError as exc:
        print(f"[error] failed to update {cfg_path}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    print(f"[ok] memchorus enabled in plugins.enabled in {cfg_path}")
    return True


# ---------------------------------------------------------------------------
# CLI entry-point (wired in setup.py)
# ---------------------------------------------------------------------------

def _self_repair_launchers() -> None:
    """Best-effort self-repair of console-script shebangs (GH #306).

    On some boxes, ``pip install`` leaves the console scripts
    (``memchorus-init``, ``memchorus-doctor``, ``memchorus-recall``, ...)
    with a launch line naming a nonexistent doubled interpreter path
    (``.../venv/bin/.../venv/bin/python``), so they fail with
    ``No such file or directory``.  ``memchorus-init`` is the first of
    those scripts to be run after install, so it is the natural moment to
    self-heal — and it is running, which makes its own ``sys.executable``
    the correct interpreter to write into every launcher in that venv.

    Best-effort by contract: any failure here is printed (stderr) and
    swallowed — the config-generation flow must never be blocked by it.
    """
    try:
        from memchorus.shebang_repair import repair_entrypoints
    except Exception as exc:  # noqa: BLE001 — self-repair must never block init
        print(f"[init] launcher self-repair skipped: {exc}", file=sys.stderr)
        return
    try:
        results = repair_entrypoints()
        for r in results:
            if r.action == "repaired":
                print(
                    f"[init] repaired launcher shebang: {r.name}: "
                    f"{r.found_interpreter} -> {r.set_interpreter}"
                )
    except Exception as exc:  # noqa: BLE001 — self-repair must never block init
        print(f"[init] launcher self-repair skipped: {exc}", file=sys.stderr)


def _ensure_standard_collections(profile: str, dry_run: bool, data_dir: Optional[str]) -> None:
    """#356 — ensure the full standard collection set exists for this profile.

    A freshly-initialized profile previously only got the collections it had
    already written to (created lazily on write).  Closet + unwritten writer
    wings were absent (glaux was missing ``memchorus_closets`` /
    ``memchorus_decisions``).  This provisions the standard set up front.

    Best-effort: never blocks init.  If the mempalace Chroma backend is not
    importable in the current interpreter (e.g. a venv that bundles memchorus
    but not mempalace), we print a note + the expected set and exit cleanly so
    the profile can be (re)provisioned under the mempalace MCP venv.
    """
    try:
        from memchorus import auto_provision
    except Exception as exc:  # pragma: no cover - import guard
        print(f"[warn] auto_provision unavailable: {exc}", file=sys.stderr)
        return

    if dry_run:
        print(f"[dry-run] would ensure standard collections: {auto_provision.expected_collections()}")
        return

    try:
        ensured, counts, backend = auto_provision.ensure_standard_collections(
            profile=profile, dry_run=False, data_dir=data_dir
        )
    except Exception as exc:
        print(f"[warn] standard-collection provisioning skipped: {exc}", file=sys.stderr)
        try:
            print(f"[info] expected set: {auto_provision.expected_collections()}", file=sys.stderr)
            print("[info] re-provision under the mempalace MCP venv: "
                  "~/.hermes/tools/mempalace-mcp-venv/bin/memchorus-provision -p "
                  f"{profile}", file=sys.stderr)
        except Exception:
            pass
        return

    for name in ensured:
        print(f"[ok] ensured collection {name} (rows={counts.get(name)})")
    print(f"[ok] standard collection set present ({len(ensured)} collections, backend={backend})")


def _populate_wing_collections(profile: str, dry_run: bool, data_dir: Optional[str]) -> None:
    """: #360 — actually put data into the wing-scoped collections.

    Provisioning (above) guarantees the collections *exist*; this step
    backfills them from the primary drawer store, seeds any still-empty
    collection with a deterministic profile entry, and verifies every
    population target is non-empty.  Best-effort: never blocks init — a
    missing backend or store only costs a note, and the standalone CLI
    (``python -m memchorus.populate_wings -p <profile>``) can re-run the
    step where the full stack is importable.
    """
    try:
        from memchorus import populate_wings
    except Exception as exc:  # pragma: no cover - import guard
        print(f"[warn] populate_wings unavailable: {exc}", file=sys.stderr)
        return

    if dry_run:
        print(f"[dry-run] would populate wing collections for {profile} "
              f"(backfill from {populate_wings.PRIMARY_COLLECTION} + seed empty targets)")
        return

    try:
        report = populate_wings.populate_profile(profile=profile, dry_run=False, data_dir=data_dir)
    except Exception as exc:
        print(f"[warn] wing-collection population skipped: {exc}", file=sys.stderr)
        print(f"[info] re-run standalone: python -m memchorus.populate_wings -p {profile}",
              file=sys.stderr)
        return

    for name, entry in report["verification"].items():
        flag = "ok" if entry["populated"] else "EMPTY"
        print(f"[{'ok' if entry['populated'] else 'warn'}] {name}: rows={entry['count']} [{flag}]")
    if report["ok"]:
        print(f"[ok] wing-scoped collections populated ({report['profile']})")
    else:
        print(f"[warn] wing-scoped population incomplete ({report['profile']}) — "
              f"re-run: python -m memchorus.populate_wings -p {profile}")


def _ensure_collection_isolation(profile: str, dry_run: bool) -> None:
    """Issue #340 — provisioning-time collection-id isolation.

    A profile created by cloning an existing one inherits the source's
    ChromaDB collection/segment UUIDs verbatim, so two profiles can end up
    sharing a collection id (a data-isolation failure). At provisioning we
    therefore check this profile's store against the rest of the fleet and
    reassign any colliding ids to fresh UUIDs, so the profile is never
    brought up sharing an id with an established one.

    Best-effort by contract (like the shebang self-repair): a failure here
    must never block the config-generation flow, and a missing/empty store
    is a no-op.
    """
    try:
        from memchorus.collection_isolation import ensure_profile_unique
    except Exception as exc:  # noqa: BLE001 — isolation must never block init
        print(f"[init] collection isolation skipped: {exc}", file=sys.stderr)
        return
    try:
        result = ensure_profile_unique(profile, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] collection isolation skipped: {exc}", file=sys.stderr)
        return
    if result.error:
        print(f"[warn] collection isolation: {result.error}", file=sys.stderr)
        return
    if not result.actions:
        print("[init] collection isolation OK — "
              f"{profile} holds unique collection ids")
        return
    prefix = "[dry-run] would " if dry_run else "[ok] "
    print(
        f"[init] collection isolation: {profile} shared "
        f"{len(result.actions)} collection id(s) with the fleet — "
        f"{prefix}reassigned {len(result.actions)} to fresh UUID(s)"
    )


def cli_main() -> int:
    """Entry point for the ``memchorus-init`` command."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="memchorus-init",
        description="Bootstrap MemChorus routing configuration.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            examples:
              %(prog)s -p my_agent               # generate + write config
              %(prog)s -p my_agent --dry-run       # print YAML to stdout only
              %(prog)s --data-dir /opt/data       # custom data root
        """),
    )
    parser.add_argument("-p", "--profile", default=None,
                        help="Agent/human profile slug (default from $HERMES_KANBAN_PROFILE, then the active profile from $HERMES_HOME, then 'default')")  # noqa: E501
    parser.add_argument("-d", "--data-dir", default=None,
                        help=f"Absolute data directory (default: {{DEFAULT_DATA_DIR}}/<profile>)")  # noqa: E501
    parser.add_argument("--dry-run", action="store_true",
                        help="Print generated YAML to stdout instead of writing a file")
    parser.add_argument("--disable-plugin", action="store_true", default=False,
                        help="Do NOT add memchorus to plugins.enabled (default: add it)")
    parser.add_argument("--migrate", metavar="ROOT", default=None,
                        help="Re-point this profile's reader config: rewrite --palace ROOT → "
                             "the canonical leaf (pair with -p <profile>; --dry-run to preview)")  # noqa: E501

    args = parser.parse_args()
    profile = _effective_profile(args.profile)

    # GH #306 — best-effort self-repair of console-script launchers whose
    # launch line names a nonexistent (doubled) interpreter path.  This runs
    # under whatever interpreter owns the venv we're installing into, so it
    # repairs exactly the scripts in that venv's bin dir.  Best-effort by
    # contract: a broken launcher must never block config generation, and a
    # repair failure must never fail an otherwise successful init.
    if not args.dry_run:
        _self_repair_launchers()

    if args.migrate is not None:
        # --migrate ROOT  →  re-point this profile's reader config at the
        # canonical leaf.  Delegates to :func:`palace_path.migrate` — the
        # same module the doctor and reader share — so the "single
        # canonical answer" guarantee is preserved (see palace_path for
        # the full contract).
        #
        # The ``--palace`` token may live in the profile's ``memchorus.yaml``
        # (auto_init writer config) OR in the hermes ``config.yaml`` mcp_servers
        # args (where the reader is actually booted).  Re-point both candidate
        # files and report whichever matched.
        root = Path(args.migrate)
        candidates = [
            _resolve_config_path(profile),            # profile memchorus.yaml
            _resolve_hermes_config(profile),          # mcp_servers config.yaml
        ]
        rewrote_any = False
        for path in candidates:
            if not path.exists():
                continue
            result = palace_path.migrate(
                root,
                config_path=path,
                dry_run=args.dry_run,
            )
            if not result.needs_repoint:
                print(f"[skip] {root} is already canonical — nothing to re-point")
                break
            if result.repointed_configs:
                prefix = "[dry-run] would " if args.dry_run else "[ok] "
                for repointed in result.repointed_configs:
                    print(f"{prefix}re-pointed {root} → {result.canonical} in {repointed}")
                rewrote_any = True
        else:
            # exhausted the for-loop without a single [skip]
            if not rewrote_any:
                canonical = palace_path.palace_data_dir(root)
                if canonical != root:
                    print(
                        f"[info] no '--palace {root}' token in this profile's "
                        f"config — point at the canonical leaf directly: "
                        f"--palace {canonical}"
                    )
                else:
                    print(f"[skip] {root} is already canonical — nothing to re-point")
        return 0

    # ── Issue #283 item 2: one-time move of legacy out-of-home state ──────
    # Runs before write_config so the canonical dir is populated first,
    # then the new config is written pointing at the same dir.
    from memchorus.state_migrate import migrate_profile_state
    try:
        migration = migrate_profile_state(profile=profile, dry_run=args.dry_run)
        if migration.already_migrated:
            print("[info] state already migrated — nothing to move")
        if migration.moved:
            for src, dst in migration.moved:
                prefix = "[dry-run] would move " if args.dry_run else "[ok] moved "
                print(f"{prefix}{src} → {dst}")
        if migration.config_rewritten:
            for cfg in migration.config_rewritten:
                print(f"[ok] legacy config re-pointed: {cfg}")
        if migration.preserved:
            for item in migration.preserved:
                print(f"[warn] preserved (not moved): {item}")
    except Exception as exc:
        # Migration is best-effort on first run — never block config write.
        print(f"[warn] state migration skipped: {exc}", file=sys.stderr)

    if not args.dry_run:
        write_config(profile=profile, data_dir=args.data_dir)
        if not args.disable_plugin:
            enable_plugin(profile=profile)
    else:
        print(generate_config(profile=profile, data_dir=args.data_dir))

    # Issue #356 — ensure the full standard collection set exists (drawers,
    # closets, writer wings).  A fresh profile otherwise only gets the
    # collections it has already written to (lazy creation on write), leaving
    # closet / unwritten wings absent (glaux was missing memchorus_closets and
    # memchorus_decisions).  Best-effort: never blocks init, and degrades to a
    # note when the mempalace backend is not importable in this interpreter.
    _ensure_standard_collections(profile, args.dry_run, args.data_dir)

    # Issue #360 — provisioned collections must be *populated*, not just
    # present: backfill wing-scoped collections from the primary drawer
    # store, seed any still-empty target, and verify non-zero population.
    # Best-effort: never blocks init.
    _populate_wing_collections(profile, args.dry_run, args.data_dir)

    # Issue #340 — ensure this profile's ChromaDB collection ids are unique
    # against the rest of the fleet. A profile created by cloning inherits
    # its source's collection/segment UUIDs verbatim, so without this it can
    # come up sharing a collection id with an established profile
    # (data-isolation failure). Best-effort: never blocks init.
    _ensure_collection_isolation(profile, args.dry_run)

    # ── post-init store verification (issues #358 / #364 / #369) ────────────
    # Everything above is best-effort; now verify the canonical store
    # actually materialised as a valid, openable ChromaDB. If the leaf is a
    # placeholder (``fake-sqlite``), a directory shadowing the file
    # (``dir_as_db``), or absent, heal it once and re-verify. On a real run,
    # if it is still not healthy we fail loudly so a profile is never marked
    # "ready" without a working DB — issue #369: "fail loudly — never leave a
    # directory shadowing the DB filename".
    from memchorus import palace_store as _ps
    _leaf = (Path(args.data_dir) if args.data_dir
             else _ps.canonical_leaf(profile)) / "chroma.sqlite3"
    _rep = _ps.verify(profile=profile, leaf=_leaf)
    if _rep.state is _ps.StoreState.HEALTHY:
        if not args.dry_run:
            print(f"[ok] store verified: {_rep.detail}")
    else:
        _plan = _ps.heal(profile=profile, leaf=_leaf, dry_run=args.dry_run)
        for _a in _plan.actions:
            verb = "would" if args.dry_run else "heal"
            print(f"[{verb}] store {verb} action: {_a}")
        if not args.dry_run:
            _final = _ps.verify(profile=profile, leaf=_leaf)
            if _final.state is not _ps.StoreState.HEALTHY:
                raise RuntimeError(
                    f"profile {profile!r}: store is {_final.state.value} after "
                    f"init ({_final.detail}). Run "
                    f"'memchorus-heal-palace -p {profile}' to repair."
                )
            print(f"[ok] store healed: {_final.detail}")

    return 0


if __name__ == "__main__":
    sys.exit(cli_main())
