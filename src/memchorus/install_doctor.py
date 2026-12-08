"""Install doctor -- health diagnostic for a MemChorus installation.

Run this after install or upgrade to verify the environment is sound::

    python -m memchorus.install_doctor

Focused dependency-coherence check (OpenTelemetry family / core integrity; the
check that guards against a split OTel stack, see #169)::

    python -m memchorus.install_doctor --deps-check
    python -m memchorus.install_doctor --deps-check --json

Or via the console script (wired through setup.py entry_points)::

    memchorus-doctor
    memchorus-doctor --deps-check

Provenance audit — scans the MemPalace local cache and reports how many stored
entries carry a non-empty ``source_file`` provenance field (IMPL #166)::

    memchorus-doctor --provenance-report
    memchorus-doctor --provenance-report --json

Exit code: 0 = all entries have provenance, 1 = some missing (pre-#166 data),
2 = no accessible cache / unexpected error.

Exit code 0 if all relevant checks pass, 1 if any check fails.
"""

from __future__ import annotations

import importlib.metadata as imp_meta
import importlib.util
import json
import os
import dataclasses
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

from memchorus.hermes_home import (
    hermes_home,
    active_profile_name,
    profile_home,
    _base_home,  # package-private: used for base-home bin probing (GH-#298)
)
from memchorus import palace_path as palace_path_mod
from memchorus.palace_path import classify as palace_path_classify
from memchorus import wing_isolation as _wing_isolation


# ---------------------------------------------------------------------------
# Status constants
# ---------------------------------------------------------------------------

PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"


@dataclass
class CheckResult:
    """Outcome of a single diagnostic check."""

    name: str
    status: str  # PASS / WARN / FAIL
    message: str
    hint: str = ""


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def check_python_version() -> CheckResult:
    """Python runtime must be >= 3.11."""
    major, minor = sys.version_info[:2]
    if major < 3 or (major == 3 and minor < 11):
        return CheckResult(
            name="python_version",
            status=FAIL,
            message=f"Python {major}.{minor} is too old (need >= 3.11)",
            hint="Upgrade Python or use a 3.11+ virtualenv.",
        )
    return CheckResult(
        name="python_version",
        status=PASS,
        message=f"Python {major}.{minor} meets minimum requirement",
    )


def check_dependency_integrity() -> CheckResult:
    """Core dependencies pydantic and PyYAML are importable."""
    problems: List[str] = []

    # --- pydantic ---------------------------------------------------
    pydantic_ver = None
    try:
        import pydantic  # noqa: F401
    except ImportError as exc:
        # Issue #250: a bare ImportError used to be reported as "not installed",
        # conflating two very different failures. Distinguish them:
        #   * no pydantic distribution resolvable in importlib.metadata
        #       -> genuinely missing ("not installed")
        #   * a version IS resolvable but the module is unimportable
        #       -> cross-ABI pydantic_core mismatch / local-file shadow
        try:
            pydantic_ver = imp_meta.version("pydantic")
        except imp_meta.PackageNotFoundError:
            problems.append("pydantic not installed")
        else:
            problems.append(
                f"pydantic {pydantic_ver} is installed but unimportable "
                "(likely a cross-ABI pydantic_core mismatch or shadow); "
                f"import raised: {exc}"
            )
    else:
        pydantic_ver = imp_meta.version("pydantic")
        major_v = int(pydantic_ver.split(".")[0])
        if major_v < 2:
            problems.append(
                f"pydantic {pydantic_ver} is below v2 (need >= 2.0)"
            )

    # --- PyYAML -----------------------------------------------------
    pyyaml_ver = None
    try:
        _v = imp_meta.version("pyyaml")
        pyyaml_ver = _v
    except ImportError:
        problems.append("PyYAML not installed")

    if problems:
        return CheckResult(
            name="dependency_integrity",
            status=FAIL,
            message="; ".join(problems),
            hint="pip install --upgrade memchorus",
        )

    return CheckResult(
        name="dependency_integrity",
        status=PASS,
        message=f"pydantic={pydantic_ver}, PyYAML={pyyaml_ver}",
    )


# ---------------------------------------------------------------------------
# #252 — advertised bin-entrypoint probe
#
# A host toolchain re-provision drops the pip-installed packages and leaves
# the console-script symlinks under ``~/.hermes/bin/`` dangling, so
# ``memchorus-doctor`` / ``mempalace-mcp`` (and every other advertised
# entrypoint) silently vanish for every profile. ``install_doctor`` used to
# surface nothing, which is exactly the #252 gap. This probe reuses the #251
# in-process child-interpreter pattern (``_import_ok`` below runs the target
# interpreter as a fresh ``python -c "import <pkg>"``), extended to first
# confirm the advertised bin link itself is intact (AC1a) before asking the
# owning interpreter whether the package it would import still exists (AC1b).
# ---------------------------------------------------------------------------

# The install "advertises" these bin entries. Four are MemChorus console
# scripts (owned by the memchorus distribution via [project.scripts]) and one
# is the MemPalace MCP server (owned by the mempalace distribution). The bin
# basename is what we check on disk; the owning *package* is what we must be
# able to ``import`` through the resolved interpreter.
_ADVERTISED_BIN_ENTRIES: Tuple[Tuple[str, str], ...] = (
    ("memchorus-doctor", "memchorus"),
    ("memchorus-init", "memchorus"),
    ("memchorus-recalibrate", "memchorus"),
    ("memchorus-recall", "memchorus"),
    ("mempalace-mcp", "mempalace"),
)


def _import_ok(interpreter: Path, package: str, timeout: int = 20) -> bool:
    """Return True only if ``interpreter`` can ``import package`` cleanly.

    Mirrors the #251 child-interpreter probe (``_probe_pydantic_import``): a
    fresh CPython process that must be able to resolve the package into its
    own site-packages. Any non-zero exit — a ``ModuleNotFoundError``, a
    broken interpreter, or a crash — counts as "missing". ``PYTHONNOUSERSITE``
    shields the probe from an unrelated ``~/.local`` copy so the result
    reflects the target venv specifically.
    """
    env = dict(os.environ)
    env["PYTHONNOUSERSITE"] = "1"
    try:
        proc = subprocess.run(
            [str(interpreter), "-c", f"import {package}"],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _interpreter_runs(interpreter: Path, timeout: int = 20) -> bool:
    """True if ``interpreter`` exists, is executable, and actually starts.

    GH #323: the broken-entrypoint probe used to lump "interpreter cannot
    start at all" together with "interpreter runs but lacks the package"
    (``_import_ok`` returns False for both). They are different defects: a
    dead interpreter is a *dangling* entrypoint, an importable-but-partial
    venv is an *unimportable* one. Verify the interpreter first.
    """
    try:
        if not interpreter.exists() or not os.access(interpreter, os.X_OK):
            return False
        proc = subprocess.run(
            [str(interpreter), "-c", "pass"],
            capture_output=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _is_current_interpreter(p: Path) -> bool:
    """True if ``p`` is the interpreter the doctor itself runs under.

    Either ``p`` is ``sys.executable`` directly, or it is a one-hop symlink
    onto it (the shape of the test fixtures: a temp ``venv/bin/python``
    symlinked at ``sys.executable``, see ``test_install_doctor_306.py``).
    A one-hop (immediate-target) comparison on purpose: it distinguishes
    "this very interpreter" from a different venv python that happens to
    resolve onto the same base CPython binary.
    """
    cur = os.path.normpath(os.path.abspath(sys.executable))
    if os.path.normpath(os.path.abspath(str(p))) == cur:
        return True
    try:
        if p.is_symlink():
            target = os.path.normpath(
                os.path.abspath(str((p.parent / os.readlink(p)).expanduser()))
            )
            if target == cur:
                return True
    except OSError:
        pass
    return False


def _package_importable_here(package: str) -> bool:
    """True if ``package`` is importable in the doctor's own process."""
    try:
        return importlib.util.find_spec(package) is not None
    except Exception:  # ValueError on odd module names, broken submodule
        return False


_NATIVE_SUFFIXES = (".so", ".dylib", ".dll")


def _interpreter_of(target: Path) -> Optional[Path]:
    """Return the interpreter an entrypoint file would launch.

    ``target`` is the immediate, *existing* link target of an advertised bin
    entry. In the real install that target is the pip **console-script file**
    (``<venv>/bin/memchorus-doctor``), whose shebang names the interpreter; in
    a test fixture it can instead be the interpreter directly. We must run the
    *venv-level* interpreter (e.g. ``<venv>/bin/python``), NOT the bare CPython
    it symlinks onto — a venv is only "active" while that venv-level binary is
    the one executing (it finds ``pyvenv.cfg`` one level up), so probing the
    transitive base interpreter would wrongly report an installable venv as
    broken.
    """
    name = target.name
    if name.endswith(_NATIVE_SUFFIXES):
        return None  # a native library, not a launcher we can run
    if name == "python" or name.startswith("python"):
        # python / python3 / python3.13 / python3.13-something — the immediate
        # target is itself (a) a python interpreter.
        return target

    # Otherwise it is a console-script (or other) executable: read shebang.
    try:
        with open(target, "rb") as fh:
            first = fh.readline(256)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    shebang = first[2:].decode(errors="replace").strip()
    parts = shebang.split()
    if not parts:
        return None
    interp = Path(parts[0]).expanduser()
    if not interp.exists():
        return None
    if interp.name.endswith(_NATIVE_SUFFIXES):
        return None
    return interp


def _entry_interpreter(link: Path) -> Optional[Path]:
    """Resolve an advertised bin entry to the interpreter it would launch.

    Returns ``None`` only when the advertised link is broken (dangling, or a
    non-symlink we cannot reason about) — that is the AC1a "target exists"
    failure. Otherwise the single immediate link hop gives us the entrypoint's
    script, and its interpreter is recovered from the shebang (see
    :func:`_interpreter_of`).
    """
    if not link.is_symlink():
        # A non-link entrypoint is outside the "advertsed symlink target
        # exists" scope of AC1a; the link-target check does not apply.
        return None
    try:
        raw = os.readlink(link)
    except OSError:
        return None
    target = (link.parent / raw).expanduser()
    if not target.exists():
        return None  # dangling symlink — AC1a "the symlink target exists"
    return _interpreter_of(target)


def _entry_exec_token(launcher: Path) -> Optional[str]:
    """Raw interpreter token of a launcher file, without existence check.

    For a ``#!/bin/sh`` wrapper (uv/pip relocatable launcher) the real
    interpreter is the token on the ``exec`` line — the doubled absolute
    path of GH #306.  Returns that token (outer quotes stripped), else the
    line-1 shebang interpreter, else ``None`` when the file is unreadable.
    """
    try:
        text = launcher.read_text(errors="replace")
    except OSError:
        return None
    lines = text.splitlines()
    for line in lines[:5]:
        m = re.search(
            r"""exec['"]?\s+(.+?)\s+["']\$0["']\s+["']\$@["']""", line
        )
        if m:
            return m.group(1).strip("\"'")
    if lines and lines[0].startswith("#!"):
        parts = lines[0][2:].split()
        if parts:
            return parts[0]
    return None


def _bin_search_dirs() -> List[Path]:
    """Ordered, de-duplicated bin dirs to probe for advertised entrypoints.

    The canonical install location is the **base** home's ``bin``
    (``~/.hermes/bin``) — that is where console-script symlinks live even when
    doctor runs under a *named* profile (``hermes -p <name>`` / the Kanban
    dispatcher), because ``hermes_home()`` is already profile-scoped in that
    case. Probing only ``hermes_home() / "bin"`` meant a named-profile run
    looked in ``~/.hermes/profiles/<name>/bin`` (absent), producing a permanent
    false warning and hiding genuinely dangling links in the base ``bin``
    (GH-#298).

    So we probe the base-home bin first, then also the profile-scoped bin as a
    fallback (a no-op for the default profile, where the two are the same
    directory). Checking both keeps an install that places links under a
    profile bin from being missed, and keeps dangling links in the base bin
    detectable. Order matters: the first directory in which an entry exists
    wins, and the base bin is preferred.
    """
    dirs: List[Path] = []
    for candidate in (_base_home() / "bin", hermes_home() / "bin"):
        if candidate not in dirs:
            dirs.append(candidate)
    return dirs


def check_bin_entrypoints(strict: bool = False) -> CheckResult:
    """Verify the advertised bin entrypoints are actually usable (#252).

    For each advertised link — probed under the **base** Hermes home's ``bin``
    first, then the profile-scoped ``bin`` as a fallback (``_bin_search_dirs``;
    under a named profile ``hermes_home()`` is already the profile dir, so the
    symlinks that live in ``~/.hermes/bin`` would otherwise be invisible,
    GH-#298):
      (a) the symlink target still exists — it survives even after the venv
          it pointed into was re-provisioned, which is precisely the silent
          dangling state #252 describes; and
      (b) resolving through it to the owning interpreter, that interpreter
          can ``import`` the entrypoint's package (``memchorus`` for the
          memchorus scripts, ``mempalace`` for ``mempalace-mcp``).

    GH #323 refines the ordering: the interpreter is verified to *run*
    (exists, executable, starts) before the import probe. An interpreter
    that cannot start is reported as a dangling symlink; one that runs but
    cannot import the package is flagged broken — except when the entry
    points at this very interpreter (``sys.executable``, directly or one
    symlink hop) and the doctor's own process can import the package: that
    is a test-context entry (temp test-venv python without a ``pyvenv.cfg``),
    not a real break.

    Status:
      * any broken/dangling entrypoint -> ``FAIL`` under ``--strict`` (so a
        gate blocks), otherwise ``WARN`` — the normal report still names every
        broken link (AC2, and per-entrypoint so the #252 case is not hidden).
      * no advertised bin entry in any probed dir -> ``WARN`` (informational:
        nothing to verify on this machine).
      * every advertised entrypoint intact and importable -> ``PASS``.
    """
    bin_dirs: List[Path] = _bin_search_dirs()

    dangling: List[str] = []
    unimportable: List[str] = []
    checked: List[str] = []

    for name, package in _ADVERTISED_BIN_ENTRIES:
        # The first dir (in probe order) that actually contains this entry is
        # the one we verify. Normally the base bin (GH-#298); a profile bin is
        # only consulted for an install that places links there.
        link: Optional[Path] = None
        for d in bin_dirs:
            candidate = d / name
            if candidate.is_symlink() or candidate.exists():
                link = candidate
                break
        if link is None:
            continue  # not advertised on this machine -> not checked
        checked.append(name)

        interpreter = _entry_interpreter(link)
        if interpreter is None or interpreter.name in ("sh", "bash", "dash"):
            # A ``#!/bin/sh`` wrapper names the shell on line 1; the real
            # interpreter is the exec-line token (GH #306 doubled paths).
            launcher = link
            if link.is_symlink():
                try:
                    launcher = (link.parent / os.readlink(link)).expanduser()
                except OSError:
                    launcher = link
            token = _entry_exec_token(launcher)
            resolved = None
            if token:
                from memchorus import shebang_repair

                resolved = shebang_repair.resolve_token(token, launcher)
            if token and (resolved is None or not resolved.exists()):
                dangling.append(
                    f"{name} -> GH #306: interpreter {token!r} does not exist "
                    f"(malformed/doubled shebang)"
                )
                continue
            if token and resolved is not None:
                interpreter = resolved

        if interpreter is None:
            dangling.append(f"{name} -> target missing")
            continue

        if not _interpreter_runs(interpreter):
            # GH #323: the interpreter cannot start at all — the entry is
            # dangling in effect, not merely "cannot import". Report it as a
            # dangling symlink so the fix hint matches the defect.
            dangling.append(
                f"{name} -> dangling symlink: interpreter {interpreter} "
                f"cannot start (missing, not executable, or fails to run)"
            )
            continue

        if not _import_ok(interpreter, package):
            if _is_current_interpreter(interpreter) and _package_importable_here(
                package
            ):
                # GH #323 — test context, not a real break: the entry points
                # at this very interpreter (the one running the doctor), and
                # the doctor's own process imports the package, so the entry
                # is healthy here. A temp test-venv python does not activate
                # site-packages (no pyvenv.cfg above it), so a child probe
                # would falsely report the package as missing.
                continue
            unimportable.append(
                f"{name} -> {interpreter} cannot import {package}"
            )

    if not checked:
        dirs_txt = ", ".join(str(d) for d in bin_dirs)
        return CheckResult(
            name="bin_entrypoints",
            status=WARN,
            message=(
                f"no advertised bin entrypoints found under {dirs_txt} — "
                f"nothing to verify (fresh/non-installed machine?)"
            ),
            hint="nothing to fix; the advertised bin entries are not present here",
        )

    if dangling or unimportable:
        status = FAIL if strict else WARN
        broken = dangling + unimportable
        problem_txt = "; ".join(broken)
        if any("GH #306" in b for b in broken):
            return CheckResult(
                name="bin_entrypoints",
                status=status,
                message=(
                    f"broken advertised bin entrypoint(s): {problem_txt}"
                ),
                hint=(
                    "a GH #306 launcher has a doubled interpreter path — "
                    "repair it in place with "
                    "`memchorus-doctor --repair <venv>/bin` (no reinstall "
                    "needed), then re-run `memchorus-doctor` to confirm"
                ),
            )
        reinstall = (
            "pip install -e . "
            "(re-adds the memchorus console scripts to the active venv) and "
            "pip install mempalace "
            "(re-adds mempalace-mcp)"
        )
        return CheckResult(
            name="bin_entrypoints",
            status=status,
            message=f"broken/dangling advertised bin entrypoint(s): {problem_txt}",
            hint=(
                f"re-provisioning dropped the owning venv — {reinstall}, then "
                f"re-run `memchorus-doctor` to confirm the links resolve"
            ),
        )

    healthy = ", ".join(checked)
    return CheckResult(
        name="bin_entrypoints",
        status=PASS,
        message=f"all advertised bin entrypoints intact and importable: {healthy}",
    )


def check_memory_source_registration() -> CheckResult:
    """MemorySource base class is importable and at least one concrete
    source subclass is registered.

    Registration in MemChorus is *explicit*, not a class-level table: the
    orchestrator (``MemChorusOrchestrator._initialize_default_sources``)
    instantiates the concrete sources directly — ``HermesDefaultMemorySource``
    always, ``MemPalaceMemorySource`` and ``SessionSearchMemorySource`` on a
    best-effort basis — and exposes ``register_source()`` for custom ones.
    The ``MemorySource`` ABC carries no ``_registry`` attribute (the probe in
    v2.0.80 checked for one and warned on every healthy install — GH-#299).

    The meaningful probe is therefore the standard Python subclass registry,
    ``MemorySource.__subclasses__()``, populated once the concrete source
    modules are imported. We import the known concrete modules first, then
    assert at least one concrete source is importable. Best-effort sources
    that fail to import (e.g. ``mcp`` missing) are tolerated, mirroring the
    orchestrator's degraded-but-operational behavior — the orchestrator's
    resilient core (``hermes_default``) only depends on the local filesystem,
    so a healthy install always yields a non-empty registry.
    """
    try:
        from memchorus.memory_source import MemorySource  # noqa: F401
    except ImportError as exc:
        return CheckResult(
            name="memory_source_registration",
            status=FAIL,
            message=f"Cannot import MemorySource: {exc}",
            hint="pip install --force-reinstall memchorus",
        )

    # Import the concrete source modules so their subclasses register in the
    # standard registry. Tolerate failures of optional/best-effort sources —
    # the orchestrator tolerates the same failures at init time.
    for module_name in (
        "memchorus.hermes_memory_source",
        "memchorus.mempalace_memory_source",
        "memchorus.session_search_memory_source",
    ):
        try:
            importlib.import_module(module_name)
        except Exception:
            pass

    subclasses = MemorySource.__subclasses__()
    if not subclasses:
        return CheckResult(
            name="memory_source_registration",
            status=WARN,
            message="MemorySource base class present, but no concrete "
            "source subclass is importable",
            hint="The orchestrator would have no sources to register. "
            "Reinstall: pip install --force-reinstall memchorus",
        )

    names = ", ".join(cls.__name__ for cls in subclasses)
    return CheckResult(
        name="memory_source_registration",
        status=PASS,
        message=f"Memory source base class present; {len(subclasses)} "
        f"concrete source(s) registered ({names})",
    )


def check_plugin_hooks() -> CheckResult:
    """Hook module imports and exposes expected lifecycle methods."""
    try:
        from memchorus.hooks import MemChorusHooks  # noqa: F401

        hooks = [
            a
            for a in dir(MemChorusHooks)
            if not a.startswith("_") and callable(getattr(MemChorusHooks, a, None))
        ]
    except (ImportError, AttributeError) as exc:
        return CheckResult(
            name="plugin_hook_state",
            status=FAIL,
            message=f"Cannot import hooks module: {exc}",
            hint="Install memchorus with entry points intact.",
        )

    if not hooks:
        return CheckResult(
            name="plugin_hook_state",
            status=WARN,
            message="MemChorusHooks has no public methods",
            hint="Check setup.py entry_points.",
        )

    return CheckResult(
        name="plugin_hook_state",
        status=PASS,
        message=f"Plugin hooks OK ({len(hooks)} public members)",
    )


def check_config_validation() -> CheckResult:
    """A valid config.yaml can be loaded, and its ``plugins.enabled`` list is
    free of YAML type errors (bare booleans / numbers / ``None``) that would
    otherwise pass this check yet raise ``import true`` at plugin-load time
    (GH-#335)."""
    candidates = [
        hermes_home() / "config.yaml",
        Path(".hermes/config.yaml").resolve(),
    ]
    cfg = next((c for c in candidates if c.is_file()), None)
    if cfg is None:
        return CheckResult(
            name="config_validation",
            status=WARN,
            message="No config.yaml at standard locations",
            hint="Run 'memchorus-init --profile <name>' to create one.",
        )

    try:
        with open(cfg) as fh:
            data = yaml.safe_load(fh)
    except yaml.YAMLError as exc:
        return CheckResult(
            name="config_validation",
            status=FAIL,
            message=f"YAML error in {cfg}: {exc}",
            hint="Run 'memchorus-init --profile <name>' to regenerate.",
        )

    if not isinstance(data, dict):
        return CheckResult(
            name="config_validation",
            status=WARN,
            message=(
                f"Config at {cfg} valid YAML but type "
                f"{type(data).__name__}, expected mapping"
            ),
            hint="Start config.yaml with key: value pairs.",
        )

    # GH-#335: validate the plugins.enabled list so a bare YAML boolean
    # (e.g. `enabled: true`) is flagged here instead of silently passing and
    # later raising `import true` when the plugin is loaded.
    plugins = data.get("plugins")
    if isinstance(plugins, dict) and "enabled" in plugins:
        from memchorus.auto_init import (
            _coerce_enabled_list,
            validate_enabled_entries,
        )
        entries = _coerce_enabled_list(plugins.get("enabled"))
        _valid, invalid = validate_enabled_entries(entries)
        if invalid:
            shown = ", ".join(repr(v) for v in invalid[:5])
            return CheckResult(
                name="config_validation",
                status=WARN,
                message=(
                    f"plugins.enabled in {cfg} contains non-name "
                    f"entry/entries: {shown}"
                ),
                hint=(
                    "Remove bare booleans/numbers from plugins.enabled "
                    "(GH-#335), or re-run 'memchorus-init --profile "
                    "<name>' to normalise the list."
                ),
            )

    return CheckResult(
        name="config_validation",
        status=PASS,
        message=f"Config valid at {cfg}",
    )


def check_auto_tune_pipeline() -> CheckResult:
    """Auto-tuning classes are importable."""
    components = [
        ("memchorus.hit_rate_tracker", "HitRateTracker"),
        ("memchorus.mistake_detector", "MistakeDetector"),
        ("memchorus.calibration_engine", "CalibrationEngine"),
        ("memchorus.adaptive_threshold", "AdaptiveThreshold"),
    ]
    missing: List[str] = []

    for mod_name, cls_name in components:
        spec = importlib.util.find_spec(mod_name)
        if spec is None:
            missing.append(cls_name)
            continue
        mod = importlib.import_module(mod_name)
        if not hasattr(mod, cls_name):
            missing.append(f"{cls_name} (module exists but class missing)")

    if missing:
        return CheckResult(
            name="auto_tune_pipeline",
            status=FAIL,
            message=f"Missing: {', '.join(missing)}",
            hint="pip install --upgrade memchorus",
        )

    return CheckResult(
        name="auto_tune_pipeline",
        status=PASS,
        message="All 4 auto-tuning components present and importable",
    )


def check_data_directory() -> CheckResult:
    """Data directory (as resolved by ``palace_data_dir``) is readable/writable.

    The doctor must inspect the *same* directory the reader and writer use, so
    this check reuses the module's own root-resolution (:func:`_palace_layout_root`)
    and then funnels it through the single-source resolver
    :func:`memchorus.palace_path.palace_data_dir`.  Precedence is the resolver's:

        explicit ``--palace-root``  >  ``$PALACE_ROOT`` / ``$MEMPALACE_PALACE_PATH``
        >  ``~/.mempalace`` (global default — unchanged for non-profile installs).

    Because ``palace_data_dir`` also honours the Aug-20 split (data present at
    ``<root>/palace``), a profile whose real store sits under a profile-scoped
    root is reported correctly instead of false-FAILing against a stray global
    shell.  This closes the #172 gap where this one check bypassed the resolver.
    """
    root = _palace_layout_root(None)
    try:
        data_dir = Path(palace_path_mod.palace_data_dir(root))
    except Exception:
        data_dir = root  # fallback: fresh install / resolver unavailable

    if not data_dir.exists():
        return CheckResult(
            name="data_directory",
            status=FAIL,
            message=f"{data_dir} does not exist",
            hint=f"mkdir -p {data_dir}",
        )
    if not data_dir.is_dir():
        return CheckResult(
            name="data_directory",
            status=FAIL,
            message=f"{data_dir} is a file, not directory",
            hint=f"Fix permissions at {data_dir}",
        )
    if not os.access(str(data_dir), os.R_OK):
        return CheckResult(
            name="data_directory",
            status=FAIL,
            message=f"{data_dir} unreadable",
            hint=f"chmod u+rw {data_dir}",
        )
    if not os.access(str(data_dir), os.W_OK):
        return CheckResult(
            name="data_directory",
            status=FAIL,
            message=f"{data_dir} unwritable",
            hint=f"chmod u+rw {data_dir}",
        )

    return CheckResult(
        name="data_directory",
        status=PASS,
        message=f"{data_dir} readable and writable",
    )


# ---------------------------------------------------------------------------
# Wing-namespace isolation (issue #286)
# ---------------------------------------------------------------------------

def _known_profile_names() -> set:
    """Return the set of Hermes profile names that exist on this host.

    Reads ``<base_home>/profiles/`` for named profiles and always includes
    ``"default"``.  Used to distinguish a cross-profile misroute from an
    out-of-namespace wing in :func:`check_wing_isolation`.
    """
    import memchorus.hermes_home as _hh
    base = _hh._base_home()
    profiles_dir = base / "profiles"
    names = {"default"}
    if profiles_dir.is_dir():
        for child in sorted(profiles_dir.iterdir()):
            if child.is_dir() and child.name != "default":
                names.add(child.name)
    return names


def _list_palace_wings(data_dir: Path) -> Optional[List[str]]:
    """Return distinct ``wing`` values stored in the palace at *data_dir*.

    Opens ``chroma.sqlite3`` read-only and queries ``embedding_metadata`` for
    distinct ``string_value`` rows where ``key='wing'``.  Returns ``None`` when
    the palace file is missing or unreadable (fresh install / no data yet).
    """
    import sqlite3
    chroma = data_dir / "chroma.sqlite3"
    if not chroma.exists():
        # Legacy-leaf split: real data may be one level down
        chroma = data_dir / "palace" / "chroma.sqlite3"
    if not chroma.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{chroma}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT DISTINCT string_value FROM embedding_metadata WHERE key='wing'"
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return None
    return sorted(r[0] for r in rows if r[0])


def _active_palace_dir() -> Path:
    """Resolve the active profile's palace data directory.

    **Profile-aware (issue #305).**  A named profile's store lives under
    ``profile_home(name)/.mempalace`` — that is the tree the reader/writer
    actually use (``config.yaml`` ``--palace``), not the global
    ``~/.mempalace`` shell.  The wing audit must inspect the *same* store the
    data lands in, so for a named profile we resolve the profile-scoped root.
    The global default (``~/.mempalace``) still applies for the ``default``
    profile and whenever ``PALACE_ROOT`` / ``MEMPALACE_PALACE_PATH`` are
    explicitly set (explicit user config wins over the profile convention).
    """
    profile = active_profile_name()
    env = os.environ.get("PALACE_ROOT") or os.environ.get("MEMPALACE_PALACE_PATH")
    if env:
        root = Path(env)
    elif profile and profile != "default":
        root = profile_home(profile) / ".mempalace"
    else:
        root = Path.home() / ".mempalace"
    try:
        return Path(palace_path_mod.palace_data_dir(root))
    except Exception:
        return root


def check_wing_isolation(strict: bool = False) -> CheckResult:
    """Audit the active profile's palace for foreign (misrouted) wings.

    Delegates to :func:`memchorus.wing_isolation.audit_palace_wings` (the pure
    classifier) and translates the result into a :class:`CheckResult`:

    * **default** profile (shared) → PASS (no scoping — expected).
    * Named profile, **no foreign wings** → PASS.
    * Named profile, **foreign wings present** → WARN (human review).
      Under ``--strict``, cross-profile misroutes are promoted to FAIL.
      Out-of-namespace wings (bare slugs / other-tool wings) stay WARN even
      under ``--strict`` because they cannot be distinguished from legitimate
      shared wings by string shape alone (issue #286 locked scope).

    The check is **detection / observability only** — it never moves or deletes
    data.  It runs by default in :func:`run_checks` and is also available as a
    focused single-check via ``--wing-isolation``.
    """
    profile = active_profile_name()
    data_dir = _active_palace_dir()
    wings = _list_palace_wings(data_dir)

    if wings is None:
        return CheckResult(
            name="wing_isolation",
            status=PASS,
            message=f"{data_dir}: no palace data found (fresh install — nothing to audit)",
        )

    known = _known_profile_names()
    audit = _wing_isolation.audit_palace_wings(
        wings,
        active_profile=profile,
        known_profiles=known,
    )

    if not audit.scoped:
        return CheckResult(
            name="wing_isolation",
            status=PASS,
            message=f"{profile}: shared profile — {audit.total_wings} wing(s) observed, "
                    f"all expected (no scoping applied)",
        )

    if audit.is_clean:
        return CheckResult(
            name="wing_isolation",
            status=PASS,
            message=f"{profile}: all {audit.total_wings} wing(s) are in-namespace — no foreign wings",
        )

    # Foreign wings present.  Decide WARN vs FAIL based on severity + strict.
    has_cross_profile = audit.cross_profile_count > 0
    has_out_of_ns = audit.out_of_namespace_count > 0

    # Under --strict, cross-profile misroutes are unambiguous (we know which
    # profile owns the wing) and are promoted to FAIL.  Out-of-namespace wings
    # stay WARN — they may be legitimate shared wings owned by another tool.
    if strict and has_cross_profile:
        status = FAIL
    else:
        status = WARN

    foreign_list = "; ".join(
        f"'{i.wing}' ({i.kind}" + (f", owned by {i.owner}" if i.owner else "") + ")"
        for i in audit.issues
    )
    message = (
        f"{profile}: {len(audit.issues)} foreign wing(s) detected — {foreign_list}"
    )
    hint = audit.suggested_fix or ""
    if strict and has_cross_profile:
        hint = (hint or "") + " Under --strict, cross-profile misroutes are treated as failures."

    return CheckResult(
        name="wing_isolation",
        status=status,
        message=message,
        hint=hint,
    )


def _list_palace_wing_row_counts(data_dir: Path) -> Optional[Dict[str, int]]:
    """Row-weighted wing census for the palace at *data_dir*.

    Maps each stored ``wing`` value to its embedding-row count via
    ``GROUP BY`` over ``embedding_metadata`` (issue #305 — a row-weighted
    census, unlike the set-based :func:`_list_palace_wings`).  ``None``
    wing values are reported under the ``""`` key so the classifier sees
    them as empty.  Returns ``None`` when the store is missing/unreadable
    or has no wing rows at all.
    """
    import sqlite3
    chroma = data_dir / "chroma.sqlite3"
    if not chroma.exists():
        chroma = data_dir / "palace" / "chroma.sqlite3"
    if not chroma.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{chroma}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT COALESCE(string_value, ''), COUNT(*) "
                "FROM embedding_metadata WHERE key='wing' "
                "GROUP BY COALESCE(string_value, '')"
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return None
    return {w: n for w, n in rows} if rows else None


def check_wing_orphans(strict: bool = False) -> CheckResult:
    """Row-weighted wing-orphan census (issue #305).

    Unlike :func:`check_wing_isolation` (which inspects the *set* of distinct
    wings and catches a few stray misroutes), this check counts *rows* per
    wing and reports what fraction of the profile's embedding rows are
    stranded in wings that wing-scoped recall will never query —
    timestamps, empty/``None`` wings, case-variants, unrecognized slugs.
    Those rows are silently invisible: written but never retrievable.

    Status decision (gated by the ``wing_isolation.warn_on_orphaned`` config
    flag, default on):

    * No palace data / no orphans → PASS.
    * Orphans present → WARN, with orphan count + percentage + top wings in
      the message and a ``--wing-migrate`` hint.
    * Orphans present + ``--strict`` → FAIL.
    * Orphans present + ``warn_on_orphaned: false`` → PASS (stats only).

    Detection / observability only — never moves data (use
    ``memchorus-wing-migrate`` for that).
    """
    import memchorus.wing_orphans as _orphans

    profile = active_profile_name()
    data_dir = _active_palace_dir()
    counts = _list_palace_wing_row_counts(data_dir)

    if counts is None:
        return CheckResult(
            name="wing_orphans",
            status=PASS,
            message=f"{data_dir}: no palace wing data to census (fresh install)",
        )

    report = _orphans.orphan_report(profile, counts)
    if report.is_clean:
        return CheckResult(
            name="wing_orphans",
            status=PASS,
            message=f"{profile}: all {report.total_rows} embedding rows "
                    f"in-namespace — 0 orphaned",
        )

    warn = _orphans.warn_on_orphaned_enabled(profile)
    if not warn:
        return CheckResult(
            name="wing_orphans",
            status=PASS,
            message=f"{profile}: {report.orphan_rows} of {report.total_rows} "
                    f"rows ({report.orphan_pct:.0f}%) orphaned "
                    f"(warn_on_orphaned=false — stats only)",
            hint="Reassign with 'memchorus-wing-migrate --apply'.",
        )

    status = FAIL if strict else WARN
    hint = "Reassign with 'memchorus-wing-migrate --apply' (dry-run first)."
    if strict:
        hint += " Under --strict, orphaned rows are treated as a failure."
    return CheckResult(
        name="wing_orphans",
        status=status,
        message=report.summary() + (
            " — these rows are invisible to wing-scoped recall (issue #305)"
        ),
        hint=hint,
    )


def check_collections(strict: bool = False) -> CheckResult:
    """Validate all ChromaDB collections use the canonical memchorus_ prefix.

    Scans every profile store discovered by :func:`memchorus.collection_isolation
    .discover_stores`, reads the collections table via sqlite3, and reports
    any collection that starts with a legacy prefix (mempalace_, mem_chorus_,
    palace_, mem_) but is not the exempt ``metadatas`` system collection.

    Status decision:
      * No palace data / all collections prefixed correctly → PASS.
      * Legacy prefix detected → FAIL (data must be migrated first).
      * ``--strict`` (default for this check) → always FAIL on legacy.

    Uses the same logic as the fix_collections migration script
    (issue #349) for consistent detection.

    Detection / observability only — never moves data.
    """
    import sqlite3

    # Legacy prefixes that should map to memchorus_ (mirrors fix_collections)
    LEGACY_PREFIXES = ("mempalace_", "mem_chorus_", "palace_", "mem_")
    EXEMPT_NAMES = frozenset(["metadatas"])

    def _is_legacy(name: str) -> bool:
        if name in EXEMPT_NAMES:
            return False
        return any(name.startswith(p) for p in LEGACY_PREFIXES)

    try:
        from memchorus.collection_isolation import (
            discover_stores,
            legacy_global_stores,
        )
    except ImportError:
        return CheckResult(
            name="collections",
            status=WARN,
            message="collection_isolation module not importable — cannot scan",
            hint="Update memchorus: pip install --upgrade memchorus",
        )

    stores = discover_stores()
    # Legacy global stores are not profile stores, but they are where the
    # legacy mempalace_* collection names live (issue #349).  Use a distinct
    # key per store root — several can coexist (e.g. ~/.config/mempalace/palace
    # and ~/.mempalace/palace) and a shared key would shadow all but one.
    seen = {str(p) for p in stores.values() if p is not None}
    home = Path.home()
    for g in legacy_global_stores():
        if str(g) in seen:
            continue
        try:
            label = f"legacy-global (~/{g.relative_to(home)})"
        except ValueError:
            label = f"legacy-global ({g})"
        stores[label] = g
    profile_violations: List[Tuple[str, List[str]]] = []
    unreadable_stores = 0

    for profile_name, store_path in sorted(stores.items()):
        if store_path is None:
            continue
        # Resolve paths that may be dirs with chroma.sqlite3 inside
        if os.path.isdir(store_path):
            inner = os.path.join(store_path, "chroma.sqlite3")
            if os.path.isfile(inner):
                store_path = inner
        elif not os.path.isfile(store_path):
            continue

        try:
            conn = sqlite3.connect(store_path)
            cursor = conn.execute(
                "SELECT name FROM collections WHERE name != 'metadatas' ORDER BY name"
            )
            collection_names = [row[0] for row in cursor.fetchall()]
            conn.close()
        except Exception:
            # Not a valid Chroma DB (placeholder sqlite file — issue #358
            # territory).  No collections exist to validate; store-integrity
            # checks cover these.  Naming check skips them.
            unreadable_stores += 1
            continue

        legacy = [n for n in collection_names if _is_legacy(n)]
        if legacy:
            profile_violations.append((profile_name, legacy))

    if not profile_violations:
        msg = "all collections use memchorus_ prefix — no legacy names"
        if unreadable_stores:
            msg += f" ({unreadable_stores} non-Chroma sqlite file(s) skipped — see store-integrity checks)"
        return CheckResult(
            name="collections",
            status=PASS,
            message=msg,
        )

    # Collect details for the message
    details: List[str] = []
    for pname, legacy_list in profile_violations:
        details.append(f"'{pname}': {', '.join(legacy_list)}")

    return CheckResult(
        name="collections",
        status=FAIL,
        message=f"{len(profile_violations)} store(s) with legacy collection names:",
        hint=(
            "Run 'memchorus-fix-collections --dry-run' to preview, then "
            "apply with 'memchorus-fix-collections' (no --dry-run). "
            "Alternatively use 'memchorus-doctor --wing-migrate' for "
            "wing-related reassignment.\n\n"
            + "; ".join(details)
        ),
    )


def check_embedding_collection_count() -> CheckResult:
    """#338: every profile palace must hold *real* embedding data — and no
    stranded (orphaned) rows invisible to search.

    Complements ``check_collections`` (which only looks at collection *names*)
    by counting *embedding rows* per store, separating live rows from orphaned
    rows, and flagging stores that are provisioned but hold only a seed row
    (the "1 embedding per collection" symptom of #338).

    - FAIL  — any store has orphaned rows, or stores exist but hold 0 rows.
    - WARN  — no orphans but at least one store is seed-only.
    - PASS  — no orphans and every provisioned store holds real data.
    """
    from memchorus import embedding_integrity as ei

    try:
        from memchorus.collection_isolation import discover_stores
    except ImportError as e:
        return CheckResult(
            name="embedding_count",
            status=FAIL,
            message=f"collection_isolation import failed: {e}",
        )

    try:
        stores = discover_stores()
    except Exception as e:
        return CheckResult(
            name="embedding_count",
            status=FAIL,
            message=f"store discovery failed: {e}",
        )

    census = ei.collection_census(stores)
    status, problems = ei.fleet_verdict(census)

    if status == "skip":
        return CheckResult(
            name="embedding_count",
            status=WARN,
            message="No profile palaces with collections found",
            hint="Run `memchorus-doctor --wing-doctor` to confirm provisioning.",
        )
    if status == "fail":
        return CheckResult(
            name="embedding_count",
            status=FAIL,
            message="CRITICAL memory data loss (#338): " + "; ".join(problems),
            hint="Repair with `memchorus-embedding-integrity --apply`, then re-run this check.",
        )
    if status == "warn":
        return CheckResult(
            name="embedding_count",
            status=WARN,
            message="Data not flowing to all profiles (#338): " + "; ".join(problems),
            hint="Verify each profile's MCP server is live "
                 "(see `memchorus-doctor --memory-source`).",
        )
    total = sum(sum(c.report.live_row_counts.values()) for c in census.values())
    provisioned = [p for p, c in census.items() if c.has_store]
    return CheckResult(
        name="embedding_count",
        status=PASS,
        message=f"All {len(provisioned)} profile palace(s) hold real data "
                f"({total} rows); no orphans.",
    )


def _pointer_key_store_dirs() -> Tuple[List[Path], List[Path]]:
    """The store roots the fixed retrieve path (GH-330) consults.

    Returns ``(cache_dirs, memory_dirs)``: the base ``mempalace_cache`` plus
    every on-disk profile leaf's ``mempalace_cache`` and ``memories`` flat
    store.  These are exactly the leaves ``memchorus-recall retrieve`` probes
    (base → ambient → default → on-disk), so resolving against them validates
    the same invariant the CLI enforces.
    """
    base = _base_home()
    cache_dirs: List[Path] = [base / "mempalace_cache"]
    memory_dirs: List[Path] = []
    names: List[str] = []
    try:
        from memchorus.recall_cli import _on_disk_profile_names

        names = _on_disk_profile_names()
    except Exception:  # noqa: BLE001 — best-effort; fall back to active only
        names = []
    active = active_profile_name()
    if active and active not in names:
        names.append(active)
    for name in names:
        ph = profile_home(name)
        cache_dirs.append(ph / "mempalace_cache")
        memory_dirs.append(ph / "memories")
    return cache_dirs, memory_dirs


def run_pointer_key_probe(
    strict: bool = False,
    extra_keys: Optional[Sequence[str]] = None,
) -> Tuple[int, "CheckResult", "memchorus.pointer_key_diag.PointerKeyReport"]:
    """Pointer-key vs drawer_id mismatch probe (issue #331).

    Scans the key store (base + every profile leaf's cache / memories dirs)
    for pointer keys (``learning-*`` / ``decision-*`` / …), resolves each
    through the GH-330 flat/drawer cross-form path, and reports the ones that
    do not resolve to a local body.  ``extra_keys`` lets the operator feed in
    keys from a recall block that may have *no* backing file (the dangling
    pointers a key-store-only scan cannot see).

    Returns ``(exit_code, check, report)``:
      exit 0 — clean (no unresolved; includes the no-data case)
      exit 1 — one or more pointer keys do not resolve (mismatches present)
    Status: PASS when clean / no-data; WARN when unresolved and not ``strict``;
    FAIL when unresolved and ``strict``.  Read-only, local-only, fast.
    """
    import memchorus.pointer_key_diag as _diag

    cache_dirs, memory_dirs = _pointer_key_store_dirs()
    report = _diag.pointer_key_report(
        cache_dirs, memory_dirs, extra_keys=extra_keys
    )
    profile = active_profile_name()

    if report.no_data:
        check = CheckResult(
            name="pointer_keys",
            status=PASS,
            message=f"{profile}: no pointer keys in the key store (fresh install)",
        )
        return 0, check, report

    if report.ok:
        check = CheckResult(
            name="pointer_keys",
            status=PASS,
            message=(
                f"{profile}: {report.total_keys} pointer keys, all resolve "
                f"locally ({report.cross_form_hits} resolved across "
                f"flat/drawer forms — GH-330 fix verified, issue #331)"
            ),
        )
        return 0, check, report

    status = FAIL if strict else WARN
    examples = ", ".join(report.unresolved_keys[:5])
    if report.unresolved > 5:
        examples += f" (+{report.unresolved - 5} more)"
    hint = (
        "Each unresolved key is a dangling pointer — re-fetch the live source "
        "or check the writer's profile leaf (see GH-330)."
    )
    if strict:
        hint += " Under --strict, unresolved pointer keys are a failure."
    check = CheckResult(
        name="pointer_keys",
        status=status,
        message=(
            f"{profile}: {report.unresolved} of {report.total_keys} pointer "
            f"keys do NOT resolve to a local body — e.g. {examples} (issue #331)"
        ),
        hint=hint,
    )
    return 1, check, report


def _collect_pointer_keys(args: List[str]) -> List[str]:
    """Gather extra pointer keys from ``--keys KEY...`` and ``--keys-file``.

    ``--keys`` consumes the following tokens until the next ``--`` flag;
    ``--keys-file`` reads one key per line (``#`` comments / blanks ignored).
    Keys may name bodies that have *no* backing file — the dangling pointers a
    key-store-only scan cannot see.
    """
    keys: List[str] = []
    if "--keys" in args:
        idx = args.index("--keys")
        i = idx + 1
        while i < len(args) and not args[i].startswith("--"):
            keys.append(args[i])
            i += 1
    if "--keys-file" in args:
        idx = args.index("--keys-file")
        if idx + 1 < len(args):
            path = Path(args[idx + 1]).expanduser()
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        keys.append(line)
            except OSError:  # noqa: BLE001 — unreadable file → skip
                pass
    return keys


def check_test_suite() -> CheckResult:
    """pytest can discover the test suite."""
    try:
        from memchorus import __version__

        spec = importlib.util.find_spec("tests")
        if spec is None:
            return CheckResult(
                name="test_suite",
                status=WARN,
                message="tests/ not in sys.path (expected for pip install)",
                hint="Run 'pytest tests/' from repo root.",
            )
        test_mod = importlib.import_module("tests")
        del test_mod
        return CheckResult(
            name="test_suite",
            status=PASS,
            message=f"Test suite discoverable (v{__version__})",
        )
    except ImportError:
        return CheckResult(
            name="test_suite",
            status=WARN,
            message="Cannot import tests or memchorus directly",
            hint="OK for pip-installed package; run pytest from repo root.",
        )


def check_version_alignment(
    installed_version: Optional[str] = None,
) -> CheckResult:
    """#222 -- installed (disk / pip show) version vs in-process version.

    A long-lived host process (the daemon that injects the recall block, a
    running ``memchorus-recall`` worker, an old ``pytest`` subprocess) keeps
    the OLD in-memory copy of ``memchorus`` until it restarts, even after a
    ``pip install --force-reinstall git+…@SHA`` has dropped the new code onto
    disk. Every other doctor check reads *installed-package* properties only,
    so they all pass even while the running host is still executing the stale
    copy. This check is the restart-coupling bridge: it compares the two
    version strings and flags the discrepancy.

    - When the two strings differ -> ``FAIL`` + an explicit "restart host"
      message (the running host is using the old copy and needs a restart).
    - When the installed version cannot be determined (e.g. a standalone
      developer tree with no pip record, or a live host without a
      comparable version on disk) -> ``WARN`` saying so explicitly rather
      than silently passing.
    - When the two strings are identical -> ``PASS``.
    """
    # --- in-process version (what *this* interpreter is running) ---------
    try:
        import memchorus
        in_proc_version = getattr(memchorus, "__version__", None)
    except Exception:  # noqa: BLE001 -- doctor reports, does not crash
        in_proc_version = None

    # --- installed version (disk / pip show) ------------------------------
    if installed_version is None:
        try:
            installed_version = imp_meta.version("memchorus")
        except Exception:  # noqa: BLE001
            installed_version = None

    if installed_version is None:
        return CheckResult(
            name="version_alignment",
            status=WARN,
            message=(
                "Installed (pip show) version not determinable — "
                "standalone developer tree or no pip record for memchorus. "
                "This check was skipped rather than silently passing."
            ),
            hint=(
                "Run 'pip install --force-reinstall git+https://github.com/"
                "BuboTheWise/MemChorus.git@main' to get a pip-tracked "
                "version, then re-run the doctor."
            ),
        )

    if in_proc_version is None:
        return CheckResult(
            name="version_alignment",
            status=WARN,
            message=(
                f"Installed version={installed_version} but the in-process "
                "memchorus.__version__ could not be queried. A live host "
                "without a comparable version on disk cannot be verified "
                "against the installed copy."
            ),
            hint=(
                "Restart the host process (daemon / worker / pytest) so it "
                "re-imports memchorus, then re-run the doctor."
            ),
        )

    if in_proc_version != installed_version:
        return CheckResult(
            name="version_alignment",
            status=FAIL,
            message=(
                f"MISMATCH: installed version={installed_version} but "
                f"in-process version={in_proc_version}. The long-lived host "
                "process is still running the old copy of memchorus; every "
                "other check in this report reads only the disk / installed "
                "state, so they can all be green even while the host is "
                "stale. This is the restart-coupling blind spot."
            ),
            hint=(
                "RESTART THE HOST PROCESS — the daemon that injects the "
                "recall block, any running memchorus-recall worker, or the "
                "long-lived pytest/interpreter session — so it re-imports "
                "memchorus from the new wheel. After the restart, "
                f"memchorus.__version__ should read {installed_version!r}."
            ),
        )

    return CheckResult(
        name="version_alignment",
        status=PASS,
        message=(
            f"Installed version={installed_version} matches in-process "
            f"version={in_proc_version}; the host process is running the "
            "current copy of memchorus."
        ),
    )

# ---------------------------------------------------------------------------
# OpenTelemetry dependency coherence  (--deps-check)
#
# Background (#169): the mempalace/mcp integration imports the OTel runtime at
# module load. A reinstall-from-GitHub of memchorus into a shared venv lets pip
# re-resolve the OTel family independently and split it (observed: opentelemetry-
# api 1.39.1 vs sdk 1.44.0), which bricked `import memchorus` / `import
# mempalace`. This check inspects the *installed* metadata of the OTel family
# and fails if the family is internally inconsistent, regardless of whether
# memchorus itself declared the pins.
#
# The coherence rule mirrors what `pip check` reports for the OTel family but
# is scoped to OTel so the rest of a busy shared venv does not drown the signal:
#   * every opentelemetry-* distribution's requirements ON opentelemetry-*
#     must be satisfiable by the versions actually present, AND
#   * the "line" must be a single coherent one: api / sdk / proto-common /
#     semantic-conventions must not be on three different minor lines at once
#     (the classic split).
# ---------------------------------------------------------------------------

# Packages that must all sit on the same release line for a coherent stack.
_OTEL_LINE_PACKAGES = (
    "opentelemetry-api",
    "opentelemetry-sdk",
    "opentelemetry-semantic-conventions",
    "opentelemetry-exporter-otlp-proto-common",
)

# Requirement fragments we treat as "a constraint on another OTel package".
_OTEL_PREFIXES = ("opentelemetry",)


# ---------------------------------------------------------------------------
# Recall Location Standard  (IMPL #163.4, spec §4.7 / §3.3)
#
# Two surfaces:
#
#   1. A default install-health check (``check_project_record_resolution``)
#      that confirms the resolver pipeline is importable, the orchestrator
#      exposes the API, and the base-class no-op degrade returns the
#      documented (None, None) contract (spec §4.5) — the graceful path a
#      fresh orchestrator (or a source that doesn't back the project
#      namespace) relies on.
#
#   2. A focused ``--project <name>`` diagnostic that resolves a single
#      project's keyed record and renders the §3.3 contract
#      (``location`` / ``standard`` / ``reconciled``) in distinct labeled
#      blocks — the same shape the live agent injects, so what an operator
#      reads in a doctor is the same shape the agent would surface.
# ---------------------------------------------------------------------------

def _project_record_report(project_name: str) -> Dict[str, Any]:
    """Resolve the keyed record for *project_name* (spec §4.7).

    Returns a report dict with ``status`` (
    ``ok`` | ``no_orchestrator`` | ``no_data`` | ``error``
    ), the raw ``record`` when one resolved, and a human-readable
    ``reason`` otherwise. Never raises for expected failure modes —
    mirrors the ``_recall_query`` diagnostic style.
    """
    from memchorus import get_orchestrator

    orchestrator = get_orchestrator()
    if orchestrator is None:
        return {
            "project": project_name,
            "status": "no_orchestrator",
            "reason": (
                "No MemoryOrchestrator is registered in this process. "
                "A keyed project-record resolution requires a source that "
                "backs the project:<name> namespace; a fresh interpreter "
                "has not auto-bootstrapped one yet."
            ),
            "record": None,
        }

    resolver = getattr(orchestrator, "resolve_project_record", None)
    if not callable(resolver):
        return {
            "project": project_name,
            "status": "no_orchestrator",
            "reason": (
                "This orchestrator build lacks resolve_project_record — "
                "upgrade memchorus to the #163.2 release or newer."
            ),
            "record": None,
        }

    try:
        record = resolver(project_name)
    except Exception as exc:  # noqa: BLE001 — doctor must report, not crash
        return {
            "project": project_name,
            "status": "error",
            "reason": (
                f"resolve_project_record({project_name!r}) raised "
                f"{type(exc).__name__}: {exc}"
            ),
            "record": None,
        }

    if record is None:
        return {
            "project": project_name,
            "status": "no_data",
            "reason": (
                "resolve_project_record returned None — the base-class "
                "no-op degrade (spec §4.5). This typically means no source "
                "in this process backs the project:<name> namespace."
            ),
            "record": None,
        }

    return {
        "project": project_name,
        "status": "ok",
        "reason": None,
        "record": record,
    }


def _render_project_report_human(report: Dict[str, Any]) -> None:
    """Human render for ``--project <name>`` (spec §4.7 / §3.3)."""
    name = report.get("project", "?")
    status = report.get("status", "?")

    print(f"project record: {name}  [{status}]")
    if report.get("reason"):
        print()
        print(report["reason"])

    record = report.get("record")
    if not isinstance(record, dict):
        return

    loc = record.get("location") or {}
    std = record.get("standard") or {}
    rec = record.get("reconciled") or []

    if loc:
        print()
        print(
            "location: {root} (source: {src}, verified_at: {v})".format(
                root=loc.get("canonical_root", "?"),
                src=loc.get("source", "?"),
                v=loc.get("verified_at") or "<derived: unverified>",
            )
        )
    if std:
        topics = std.get("topics") or []
        topics_str = ", ".join(topics) if topics else "<none>"
        print(
            "standard: skill={skill} doc={doc} gist={gist} topics=[{tr}]".format(
                skill=std.get("skill", "?"),
                doc=std.get("doc_path", "?"),
                gist=std.get("gist", ""),
                tr=topics_str,
            )
        )
    if rec:
        print(f"reconciled: {len(rec)} scratch path(s):")
        for e in rec:
            print(
                "  role={role} path={path} ({relation})".format(
                    role=e.get("role", "scratch"),
                    path=e.get("path", "?"),
                    relation=e.get("relation", ""),
                )
            )
    else:
        print("reconciled: <none>")


def _render_project_report_json(report: Dict[str, Any]) -> None:
    """JSON render — stable schema, ``sort_keys`` + ``default=str``."""
    out: Dict[str, Any] = {
        "project": report.get("project", ""),
        "status": report.get("status", ""),
    }
    if report.get("reason"):
        out["reason"] = report["reason"]
    if isinstance(report.get("record"), dict):
        out["record"] = report["record"]
    print(json.dumps(out, indent=2, sort_keys=True, default=str))


def _project_exit_code(report: Dict[str, Any]) -> int:
    """``ok`` -> 0.  ``no_data`` / ``no_orchestrator`` / ``error`` -> 1.

    A diagnostic that ran but found no data is not a crash; operators
    still want a non-zero exit to script-gate on it (e.g. CI check that
    a given project name resolves in *this* environment).
    """
    return 0 if report.get("status") == "ok" else 1


def check_project_record_resolution() -> CheckResult:
    """The keyed project-record pipeline is importable and degrades cleanly.

    IMPL #163.4 (spec §4.7): the install-health surface confirms

      * ``MemoryOrchestrator.resolve_project_record`` exists (spec §3.1);
      * ``MemorySource.resolve_project_record`` base hook exists (the
        no-op degrade path, spec §4.5);
      * ``memchorus.project_record`` module is importable (schema —
        #163.1); and
      * the base-class no-op returns the documented
        ``(None, None)`` contract rather than raising — the graceful
        path a fresh orchestrator with no project backing relies on.
    """
    try:
        from memchorus.orchestrator import MemoryOrchestrator as _Orch
        from memchorus.memory_source import MemorySource as _Src
        import memchorus.project_record  # noqa: F401
    except ImportError as exc:
        return CheckResult(
            name="project_record_resolution",
            status=FAIL,
            message=f"Cannot import project-record pipeline: {exc}",
            hint="pip install --upgrade memchorus",
        )

    orch_ok = hasattr(_Orch, "resolve_project_record")
    src_ok = hasattr(_Src, "resolve_project_record")

    if not orch_ok:
        return CheckResult(
            name="project_record_resolution",
            status=FAIL,
            message="MemoryOrchestrator lacks resolve_project_record (spec §3.1)",
            hint="pip install --upgrade memchorus (need the #163.2 release)",
        )

    # Verify the base-class no-op degrades to an explicit opt-out signal,
    # not an unraised exception (spec §4.5).  MemorySource is an ABC, so use
    # the same minimal concrete stub the #163.1 test suite uses.
    no_op_ok = True
    no_op_err = ""
    if src_ok:
        class _StubSource(_Src):
            SUPPORTED_METHODS = ['save', 'retrieve', 'search', 'get_source_info']

            def __init__(self, name="doctor_stub", config=None):
                self.name = name
                self.config = config or {}

            @property
            def is_available(self):
                return True

            def save(self, key, value):
                return True

            def retrieve(self, key):
                return None

            def search(self, query, limit=10):
                return []

            def get_source_info(self):
                return {"name": self.name}

            def proactive_check(self, context=None):
                return {}

            def proactive_save(self, key, value, context=None):
                return True

            def delete(self, key):
                return False

        inst = _StubSource()
        try:
            res = inst.resolve_project_record("project:sample")
        except Exception as exc:  # noqa: BLE001
            no_op_ok = False
            no_op_err = f"{type(exc).__name__}: {exc}"
        else:
            # §4.5 contract: either None or the (None, None) tuple — both
            # channels opted out, no crash.
            if not (res is None or (isinstance(res, tuple) and res == (None, None))):
                no_op_ok = False
                no_op_err = f"expected None / (None, None), got {type(res).__name__}"
    else:
        no_op_ok = False
        no_op_err = "base-class hook missing"

    if not no_op_ok:
        return CheckResult(
            name="project_record_resolution",
            status=WARN,
            message=f"Base-class no-op contract not met: {no_op_err}",
            hint="Verify MemorySource.resolve_project_record returns (None, None).",
        )

    return CheckResult(
        name="project_record_resolution",
        status=PASS,
        message=(
            "resolve_project_record present on MemoryOrchestrator; "
            "base-class no-op degrades to (None, None)"
        ),
    )


def _otel_packages_present() -> Dict[str, str]:
    """Return {distribution_name: version} for installed opentelemetry-* dists.

    Uses importlib.metadata (PEP 503-normalised lower-hyphen names). Duplicates
    are impossible by name; we record the first (pip only has one per name).
    """
    found: Dict[str, str] = {}
    for dist in imp_meta.distributions():
        name = getattr(dist, "name", None)
        if not name:
            continue
        norm = name.lower()
        if any(norm == p or norm.startswith(p + "-") for p in _OTEL_PREFIXES):
            try:
                ver = dist.version
            except Exception:
                ver = "unknown"
            found.setdefault(norm, ver)
    return found


def _parse_major_minor(version: str) -> Optional[str]:
    """'1.44.0' -> '1.44'; '0.60b1' -> '0.60'; best-effort, None if unparsable."""
    if not version:
        return None
    m = re.match(r"^(\d+)\.(\d+)", version.strip())
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    m = re.match(r"^(\d+)", version.strip())
    if m:
        return m.group(1)
    return None


def check_otel_consistency() -> CheckResult:
    """Verify the installed OpenTelemetry family is a single coherent stack.

    PASS  -> api + sdk (at minimum) present and every inter-OTel requirement is
            satisfied by the installed set (no ``pip check``-style conflict).
    WARN  -> OTel not installed at all (memchorus core still works; the mempalace
            MCP path is what needs it) or only a partial set that self-satisfies.
    FAIL  -> OTel present but split/skewed (a requirement on another OTel package
            is unsatisfied by the installed version, or the release lines diverge).
    """
    try:
        from packaging.requirements import Requirement
        from packaging.specifiers import SpecifierSet
        from packaging.version import Version
    except ImportError:
        # packaging is a core dependency now; if it is somehow absent we cannot
        # evaluate specifiers, so surface that instead of masking a real skew.
        return CheckResult(
            name="otel_consistency",
            status=FAIL,
            message="Unable to evaluate OTel requirements: 'packaging' is missing",
            hint="pip install packaging (a memchorus core dependency)",
        )

    installed = _otel_packages_present()
    api = installed.get("opentelemetry-api")
    sdk = installed.get("opentelemetry-sdk")

    # Nothing OTel anywhere -> core is fine, the MCP path is just uninstalled.
    if not (api or sdk):
        return CheckResult(
            name="otel_consistency",
            status=WARN,
            message="OpenTelemetry not installed (mempalace/mcp OTel path not present)",
            hint="Install the mempalace/mcp extra if you use the MemPalace MCP recall path.",
        )

    def _parse_req(entry: Any):
        """Normalise a requires entry (PkgInfo str OR Requirement) to (name, SpecifierSet).

        ``Distribution.requires`` is not guaranteed to be a list of
        ``packaging.requirements.Requirement`` — on some metadata backends (and
        here, CPython 3.11 with the pip-installed dists) it yields plain strings
        like ``"opentelemetry-api==1.44.0"``. Parse both shapes. Conditional
        ``extra ==`` deps are returned with an empty specifier so the caller can
        skip them (they are not active in this environment).
        """
        if entry is None:
            return None
        name = getattr(entry, "name", None)
        if name is not None:
            # Requirement/object form.
            spec = SpecifierSet(str(getattr(entry, "specifier", "") or ""))
            marker = getattr(entry, "marker", None)
            return (str(name), spec, marker)
        if isinstance(entry, str):
            try:
                req = Requirement(entry)
            except Exception:
                return None
            return (req.name, SpecifierSet(str(req.specifier)), req.marker)
        return None

    skews: List[str] = []

    # 1) Inter-OTel requirement satisfiability (the precise pip-check signal).
    for dist in imp_meta.distributions():
        dist_name = (getattr(dist, "name", "") or "").lower()
        if not any(dist_name == p or dist_name.startswith(p + "-") for p in _OTEL_PREFIXES):
            continue
        for entry in dist.requires or []:
            parsed = _parse_req(entry)
            if parsed is None:
                continue
            req_name, spec, marker = parsed
            low = req_name.lower()
            if not any(low == p or low.startswith(p + "-") for p in _OTEL_PREFIXES):
                continue
            if low not in installed:
                continue  # not in the installed set -> pip will resolve, not a skew here
            if not spec:
                continue
            # Skip conditional (extra ==) deps that are not active here.
            if marker is not None and "extra" in str(marker):
                continue
            try:
                have = Version(installed[low])
            except Exception:
                continue
            if have not in spec:
                skews.append(
                    f"{dist_name} requires {low}{spec} but installed is {installed[low]}"
                )

    # 2) Release-line divergence among the line-locked packages.
    lines: Dict[str, str] = {}
    for pkg in _OTEL_LINE_PACKAGES:
        if pkg in installed:
            mm = _parse_major_minor(installed[pkg])
            if mm is not None:
                lines[pkg] = mm
    # Only flag when >=2 distinct minor lines exist among the line packages AND
    # at least one of them is a major==1 runtime package (api/sdk/proto-common).
    # semantic-conventions carries a 0.x line, so exclude the 0.x line from the
    # "major" comparison to avoid a false positive on its own 0.5x track.
    major1_lines = {v for k, v in lines.items() if v.split(".")[0] == "1"}
    if len(major1_lines) > 1:
        skews.append(
            "OpenTelemetry 1.x line split: "
            + ", ".join(f"{k}={v}" for k, v in sorted(lines.items()) if v in major1_lines)
        )

    if skews:
        hint = (
            "Reinstall a coherent stack, e.g. "
            "`pip install --upgrade 'opentelemetry-api' 'opentelemetry-sdk' "
            "'opentelemetry-exporter-otlp-proto-grpc' "
            "'opentelemetry-exporter-otlp-proto-common'` "
            "then `pip check`."
        )
        summary = f"OpenTelemetry stack is SPLIT (api={api}, sdk={sdk})"
        if len(skews) <= 3:
            summary += "; " + "; ".join(skews)
        else:
            summary += f"; {len(skews)} constraints unsatisfied (first 3: " + "; ".join(skews[:3]) + ")"
        return CheckResult(
            name="otel_consistency",
            status=FAIL,
            message=summary,
            hint=hint,
        )

    shown = ", ".join(f"{k}={v}" for k, v in sorted(installed.items()))
    return CheckResult(
        name="otel_consistency",
        status=PASS,
        message=f"OpenTelemetry stack coherent ({shown})",
    )


def deps_check_report() -> List[CheckResult]:
    """Focused dependency-coherence report for ``--deps-check``.

    Runs the dependency-integrity check (core packages importable) and the OTel
    coherence check. These two are the install-time invariants #169 guards.
    """
    return [check_dependency_integrity(), check_otel_consistency()]


# ---------------------------------------------------------------------------
# Recall explainability  (--recall "<query>")
#
# Runs the *real* recall pipeline for a query and explains, item by item, exactly
# why each memory scored what it did and whether it would be injected, suppressed
# (GH-141 cross-turn window), or dropped by the char budget — so an operator can
# answer "why did / didn't the agent see X?" without reading a stack trace.
#
# Design constraints (from #173):
#   * It reuses the SAME scorer instance the live agent uses (``orchestrator._scorer``
#     via ``orchestrator.search``), never a fresh default — so the explanation is
#     the explanation, not a re-approximation of it.
#   * Render is read-only: ``hooks.simulate_recall_render`` runs the shared
#     ``_build_context_entries`` core but does NOT mutate the suppression window,
#     so running this diagnostic can never collapse a later live render.
#   * Every number surfaced is a direct output of the production path; the only
#     transformation the doctor applies is JSON/human formatting.
# ---------------------------------------------------------------------------

def _status_report() -> Dict[str, Any]:
    """(#209 / #206) Assemble the active-project closet + corpus diagnostic.

    Composes the two read-only signals:
      * ``memchorus.orientation._resolve_project`` — the active project slug
        (the *same* resolver the E2 write path uses, so read and write agree)
      * ``memchorus.mempalace_memory_source.MemPalaceMemorySource.status_report``
        — local cache wing/drawer census + closet counters (from the
        relevance engine)

    Never raises.  Returns a report dict with ``status`` + ``reason`` so the
    renderer can degrade gracefully outside an agent session.
    """
    base: Dict[str, Any] = {
        "status": "partial",
        "reason": "",
    }

    # 1) Active project — reuse the canonical resolver.
    active_project: Optional[str] = None
    try:
        from memchorus import orientation as _orient
        raw = _orient._resolve_project(
            os.environ.get("HERMES_KANBAN_TASK", "").strip() or None
        )
        if raw:
            active_project = str(raw).strip().lower() or None
    except Exception:
        pass  # silent — no cloak applied
    base["active_project"] = active_project

    # 2) Corpus census + closet counters.
    try:
        from memchorus import get_orchestrator
        orch = get_orchestrator()  # type: ignore[assignment]
        if orch is not None:
            source = None
            for name, src in (getattr(orch, "sources", {}) or {}).items():  # type: ignore
                if getattr(src, "_name", None) == "mempalace" or isinstance(
                    type(src).__name__, str
                ) and "MemPalace" in type(src).__name__:
                    source = src
                    break
            if source is not None and hasattr(source, "status_report"):
                base.update(source.status_report(active_project=active_project))
                if base.get("status") != "ok":
                    base["reason"] = base.get("reason") or "no data available"
        else:
            base["reason"] = (
                "No MemoryOrchestrator is registered in this process — "
                "a fresh interpreter has not auto-bootstrapped yet. "
                "Run --status inside an active Hermes agent session for a "
                "full census."
            )
    except Exception as exc:  # pragma: no cover - defensive
        base["reason"] = f"status_report failed: {exc}"
        base["status"] = "partial"

    return base


def _render_status_human(report: Dict[str, Any]) -> None:
    print("MemChorus — active-project recall status (#209 / #206)")
    print("=" * 56)
    ap = report.get("active_project")
    if ap:
        print(f"Active project: {ap}")
    else:
        print("Active project: (none — no project context resolved)")
    closet = report.get("closet", {}) or {}
    qs = closet.get("queries_seen", 0)
    qp = closet.get("queries_with_active_project", 0)
    br = closet.get("bound_results_surfaced", 0)
    print(f"Closet — queries seen: {qs}, with active project: {qp}, "
          f"bound results surfaced: {br}")
    top = report.get("top_wings") or []
    if top:
        print("Top wings by drawer count:")
        for w in top:
            print(f"  - {w.get('wing')}: {w.get('drawers')} drawers")
        total = report.get("total_drawers", 0)
        top_total = sum(w.get("drawers", 0) for w in top)
        if total and top_total:
            pct = 100.0 * top_total / total
            print(f"  (top {len(top)} wings = {top_total}/{total} "
                  f"drawers ≈ {pct:.1f}% of corpus)")
    else:
        print("Wing census: (no local cache data available)")
    if report.get("status") != "ok":
        reason = (report.get("reason") or "n/a").strip()
        if reason:
            print(f"note: {reason}")


def _render_status_json(report: Dict[str, Any]) -> None:
    import json as _json
    print(_json.dumps(report, indent=2, sort_keys=True, default=str))


def _recall_query(query: str, limit: int) -> Dict[str, Any]:
    """Execute the live recall path for *query* and assemble the explanation.

    Returns a fully-populated report dict.  Never raises for the "expected"
    failure modes (orchestrator not registered, empty result set) — those are
    reported with ``status`` + ``reason`` so the caller can decide exit code.
    """
    # Lazy imports — pulls in the full hook pipeline only when --recall is asked
    # for, keeping the plain install-doctor path lightweight (mirrors the
    # existing lazy-import pattern in check_plugin_hooks above).
    from memchorus import get_orchestrator
    from memchorus.hooks import simulate_recall_render, suppression_state

    orchestrator = get_orchestrator()  # type: ignore[assignment]
    if orchestrator is None:
        return {
            "query": query,
            "limit": limit,
            "status": "no_orchestrator",
            "reason": (
                "No MemoryOrchestrator is registered in this process. "
                "--recall evaluates the *live* auto-bootstrap pipeline, which is "
                "only present inside a running Hermes agent session; a fresh "
                "python interpreter has not auto-bootstrapped yet."
            ),
            "results": [],
            "render": None,
            "suppression": None,
        }

    # 1) Production search — same scorer, same dedup, same sort as the agent.
    results: List[Dict[str, Any]]
    search_error = None
    try:
        results = orchestrator.search(query, limit=limit)
    except Exception as exc:  # noqa: BLE001 — doctor must report, not crash
        result = {
            "query": query,
            "limit": limit,
            "status": "search_error",
            "reason": f"orchestrator.search({query!r}) raised {type(exc).__name__}: {exc}",
            "results": [],
            "render": None,
            "suppression": None,
        }
        search_error = str(exc)
        return result

    # 2) Read-only render simulation — what WOULD be injected right now.
    render_report = simulate_recall_render(list(results))

    # 3) Live suppression-window snapshot.
    window = suppression_state()

    # 4) Per-result explainability payload.  ``score_breakdown`` is present on
    #    every result dict because the production path (score_and_rank) attaches
    #    it to RankedResult.meta and orchestrator.search spreads **r.meta in.
    explained: List[Dict[str, Any]] = []
    injected_keys = {i["key"] for i in render_report.get("injected", []) if i.get("key")}
    dropped_keys = {d["key"] for d in render_report.get("dropped", []) if d.get("key")}
    for r in results:
        content_raw = r.get("content")
        # Real orchestrator rows (both healthy and the degraded fallback) carry
        # ``content`` as a dict with the readable text under ``text`` (the
        # orchestrator treats dict content as its primary shape — see
        # orchestrator.py "PATH 1: dict-typed content").  Earlier releases used
        # only string-content fixtures, so a blind string slice on the dict
        # raised ``unhashable type: 'slice'``.  Normalise to a string first.
        if isinstance(content_raw, dict):
            content_text = (
                content_raw.get("text")
                or content_raw.get("content")
                or content_raw.get("value")
                or ""
            )
        else:
            content_text = content_raw or ""
        explained.append({
            "key": r.get("key"),
            "source": r.get("source"),
            "score": r.get("score"),
            "score_breakdown": r.get("score_breakdown"),
            "disposition": (
                "injected" if r.get("key") in injected_keys
                else "dropped_by_budget" if r.get("key") in dropped_keys
                else "suppressed_shown_earlier"
            ),
            "content_preview": str(content_text)[:200],
        })

    return {
        "query": query,
        "limit": limit,
        "status": "ok",
        "reason": None,
        "results": explained,
        "render": render_report,
        "suppression": window,
    }


def _render_recall_human(report: Dict[str, Any]) -> None:
    """Human-readable explanation of a --recall report."""
    q = report["query"]
    limit = report["limit"]
    results = report.get("results") or []
    render = report.get("render")
    window = report.get("suppression")

    print()
    print(f"MemChorus Recall Explainability — {q!r} (limit {limit})".center(72, "="))
    print()

    if report["status"] == "no_orchestrator":
        print(report["reason"])
        print()
        return

    if report["status"] == "search_error":
        print(f"Search failed: {report['reason']}")
        print()
        return

    if not results:
        print("No results returned by the live recall path for this query.")
        print("This can mean: source(s) disabled, no stored match, or the query")
        print("fell below the relevance threshold. See 'score_breakdown' on any")
        print("returned item to see per-dimension scoring when results DO exist.")
        print()
        return

    for r in results:
        disp = r.get("disposition")
        score = r.get("score")
        print(f"  {r.get('key')}  [{r.get('source')}]  score={score}  disposition={disp}")
        bd = r.get("score_breakdown")
        if isinstance(bd, dict):
            # score_breakdown schema — keys defined in RelevanceScorer.score_breakdown:
            # quality, recency, source_prior, weights{...},
            # contributions{quality,recency,source_type,total},
            # calibration_boost, auto_provenance_penalty,
            # penalty{factor, matches:[[label, factor], ...]}, raw, final.
            contribs = (bd.get("contributions") or {})
            parts = [
                f"{dim}={val:.3f}"
                for dim, val in contribs.items()
                if isinstance(val, (int, float))
            ]
            if parts:
                print(f"      contributions: {' '.join(parts)}")
            boost = bd.get("calibration_boost")
            auto_pen = bd.get("auto_provenance_penalty")
            pen = (bd.get("penalty") or {}) if isinstance(bd.get("penalty"), dict) else {}
            boost_s = f"{boost:.3f}" if isinstance(boost, (int, float)) else "n/a"
            auto_s = f"{auto_pen:.3f}" if isinstance(auto_pen, (int, float)) else "1.0"
            pen_s = f"{pen.get('factor'):.3f}" if isinstance(pen.get("factor"), (int, float)) else "1.0"
            final_v = bd.get("final")
            final_s = f"{final_v:.4f}" if isinstance(final_v, (int, float)) else "n/a"
            print(f"      boost={boost_s}  auto_prov_x={auto_s}  penalty_x={pen_s}  -> final={final_s}")
            pm = pen.get("matches") or []
            if pm:
                names = ", ".join(f"{label}[{factor}]" for label, factor in pm)
                print(f"      penalties matched: {names}")
        preview = (r.get("content_preview") or "").strip().replace("\n", " ")
        if preview:
            print(f"      preview: {preview[:120]}")
        print()

    if render is not None:
        inj = render.get("injected") or []
        dropped = render.get("dropped") or []
        mode_split = render.get("mode_split") or {"inline": 0, "locator_preview": 0, "suppressed": 0}
        print(
            f"Render (read-only simulation): {len(inj)} would be injected, {len(dropped)} dropped by budget."
        )
        # (#207) Explicit hot-injection mode split so the reader sees at a
        # glance how many entries collapsed to the compact locator+preview
        # form vs how many inlined the full body (plus the suppressed-marker
        # bucket) — the card's AC4 "Render (read-only simulation): N of M
        # entries injected {inline | locator+preview}" requirement.
        inline_n = int(mode_split.get("inline", 0))
        preview_n = int(mode_split.get("locator_preview", 0))
        suppressed_n = int(mode_split.get("suppressed", 0))
        print(
            f"  hot-injection split: {inline_n} inline · {preview_n} locator+preview · {suppressed_n} suppressed-marker"
        )
        # (#184) Surface the degradation state as an explicit banner so the
        # operator can see at a glance that at least one hit was served from
        # the local fallback cache rather than the live MemPalace graph.
        if render.get("degraded"):
            print("  ⚠ DEGRADED READ: part of this recall was served from the")
            print("    local fallback cache because the MemPalace MCP backend was")
            print("    unreachable at recall time. Those entries may be stale.")
        for i in inj:
            if i.get("suppressed"):
                tag = " suppressed-mark"
            elif i.get("mode") == "locator_preview":
                tag = " locator+preview"
            else:
                tag = " inline"
            print(f"    + {i.get('key')} score={i.get('score')}{tag}")
        for d in dropped:
            print(f"    - {d.get('key')} score={d.get('score')} reason={d.get('reason')}")
    else:
        print("Render: (not computed — see search_error above)")

    if window is not None:
        print()
        print(
            f"Suppression window: profile={window.get('profile')} "
            f"window_size={window.get('window_size')} ttl={window.get('ttl_seconds')}s "
            f"configured={window.get('configured')} entries={window.get('entries_total')}"
        )
        iw = window.get("in_window") or {}
        for k, v in list(iw.items())[:10]:
            print(f"    in-window: {k} age={v.get('age_seconds')}s ttl_left={v.get('remaining_ttl_seconds')}s")
    print()


def _render_recall_json(report: Dict[str, Any]) -> None:
    """Machine-readable --recall report."""
    payload = {
        "query": report.get("query"),
        "limit": report.get("limit"),
        "status": report.get("status"),
        "reason": report.get("reason"),
        "results": report.get("results"),
        "render": report.get("render"),
        "suppression": report.get("suppression"),
    }
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _recall_exit_code(report: Dict[str, Any]) -> int:
    """--recall exit code: 0 when the path ran, 1 on pipeline failure.

    Acceptance rule (IMPL #173):
      * ``status == "ok"``                -> 0 (even if the result set is empty)
      * ``status == "search_error"``      -> 1 (the live recall path raised)
      * ``status == "no_orchestrator"``   -> 1 (no live orchestrator is
                                              registered in this process, so the
                                              pipeline could not run at all)
    """
    return 0 if report.get("status") == "ok" else 1

# ---------------------------------------------------------------------------
# Palace layout diagnostic (--palace-layout)
# ---------------------------------------------------------------------------

def _palace_layout_root(explicit: Optional[str]) -> Path:
    """Resolve the root the layout diagnostic should classify.

    Precedence: explicit ``--palace-root`` > ``$PALACE_ROOT`` /
    ``$MEMPALACE_PALACE_PATH`` env > ``~/.mempalace`` (MemPalace's own
    ``config_dir`` default).  This is the *root / parent* — the same value
    the writer is pointed at — and :func:`memchorus.palace_path.palace_data_dir`
    decides whether its real data is here or one level down under ``palace/``.
    """
    if explicit:
        return Path(explicit)
    env = os.environ.get("PALACE_ROOT") or os.environ.get("MEMPALACE_PALACE_PATH")
    if env:
        return Path(env)
    # ``Path.home()`` (not ``os.path.expanduser("~")``) is this codebase's
    # canonical global-home call — the pre-resolver ``check_data_directory``
    # body was literally ``Path.home() / ".mempalace"``.  Using the same call
    # here keeps the default inspectable/patchable by tests that stub
    # ``Path.home`` (e.g. tests/test_install_doctor.py's data-dir class) and
    # means a global install is reported against the home of the running
    # user, not a raw env-var expansion.
    return Path.home() / ".mempalace"


def palace_layout_report(strict: bool = False,
                         explicit_root: Optional[str] = None) -> List[CheckResult]:
    """Focused MemPalace layout diagnostic for ``--palace-layout``.

    Reports, through the **same resolver the reader uses**
    (:func:`memchorus.palace_path.classify`), whether the configured palace
    root points at the directory that actually holds ``chroma.sqlite3``:

    - **canonical**   -> PASS.  Root is already the leaf that holds the data.
    - **legacy-leaf** -> the real data is at ``<root>/palace`` while the
      reader is pointed at ``<root>`` (the Aug 20 split).  ``--strict``
      drives this to **FAIL** (so a CI/gate can block on the fallback);
      otherwise **WARN** with the exact ``--palace`` repoint and
      ``memchorus-init --migrate`` to apply durably.
    - **fresh**       -> PASS (first run; nothing yet to split).

    ``--strict`` is what makes ``memchorus-doctor`` fail fast when the reader
    would silently report 0 rows against an empty shell.
    """
    root = _palace_layout_root(explicit_root)
    layout = palace_path_classify(root)

    if layout.branch == palace_path_mod.BRANCH_LEGACY_LEAF:
        canonical = layout.resolved_dir
        status = FAIL if strict else WARN
        message = (
            f"palace data is at {layout.configured_dir / 'palace'} but the "
            f"configured root is {layout.configured_dir} — the reader would "
            f"open an empty shell and report 0 rows."
        )
        hint = (
            f"Point at the leaf directly (--palace {canonical}) or run "
            f"memchorus-init --migrate {layout.configured_dir} on the "
            f"affected profile's config to re-point it durably."
        )
    elif layout.branch == palace_path_mod.BRANCH_CANONICAL:
        rows = layout.row_count
        row_txt = f"{rows} row(s)" if rows is not None else "data present"
        return [CheckResult(
            name="palace_layout",
            status=PASS,
            message=(
                f"{layout.configured_dir} is the canonical leaf; "
                f"{row_txt} in {layout.resolved_data_file}."
            ),
        )]
    else:  # BRANCH_FRESH
        return [CheckResult(
            name="palace_layout",
            status=PASS,
            message=(
                f"{layout.configured_dir} is a fresh palace (no data yet); "
                f"it will be the canonical leaf on first write."
            ),
        )]

    return [CheckResult(
        name="palace_layout",
        status=status,
        message=message,
        hint=hint,
    )]
# Provenance report  (--provenance-report)
#
# Scans the MemPalace local cache (JSON files) and reports how many stored
# entries carry a non-empty ``source_file`` (provenance) field versus how
# many are missing it.  This gives an operator a quick health signal on
# whether IMPL #166's fix is actually landing drawers with provenance.
#
# Exit code: 0 when all cached entries have non-empty source_file,
#           1 when one or more entries are missing it,
#           2 when the cache directory cannot be found or read.
# ---------------------------------------------------------------------------

def _cache_dir_paths() -> List[Path]:
    """Candidate cache directories to scan (most-specific first)."""
    paths: List[Path] = []
    try:
        from memchorus.hermes_home import hermes_home
        paths.append(hermes_home() / "mempalace_cache")
    except Exception:
        pass
    paths.append(Path.home() / ".hermes" / "mempalace_cache")
    paths.append(Path.home() / ".mempalace")
    return paths


def _scan_cache_provenance(cache_dir: Path) -> Dict[str, Any]:
    """Scan a cache directory and return a provenance coverage report."""
    if not cache_dir.exists() or not cache_dir.is_dir():
        return {
            "cache_dir": str(cache_dir),
            "status": "not_found",
            "total": 0, "with_source_file": 0, "missing_source_file": 0,
            "sample_missing": [],
        }

    files = sorted(cache_dir.glob("*.json"))
    total = len(files)
    with_sf = 0
    missing_sf = 0
    sample_missing: List[str] = []

    for fp in files:
        try:
            with open(fp) as fh:
                data = json.load(fh)
            sf = data.get("source_file") if isinstance(data, dict) else None
            if sf and str(sf).strip():
                with_sf += 1
            else:
                missing_sf += 1
                if len(sample_missing) < 5:
                    sample_missing.append(fp.name)
        except Exception:
            missing_sf += 1
            if len(sample_missing) < 5:
                sample_missing.append(f"{fp.name} (unparseable)")

    pct = (with_sf / total * 100) if total > 0 else 0.0
    return {
        "cache_dir": str(cache_dir),
        "status": "ok",
        "total": total,
        "with_source_file": with_sf,
        "missing_source_file": missing_sf,
        "coverage_pct": round(pct, 1),
        "sample_missing": sample_missing,
    }


def _provenance_report() -> Dict[str, Any]:
    """Find the best cache dir and run a provenance scan on it."""
    candidates = _cache_dir_paths()
    for c in candidates:
        if c.exists() and c.is_dir():
            return _scan_cache_provenance(c)
    return {
        "cache_dir": str(candidates[0]) if candidates else "unknown",
        "status": "not_found",
        "total": 0, "with_source_file": 0, "missing_source_file": 0,
        "sample_missing": [],
    }


def _render_provenance_human(report: Dict[str, Any]) -> None:
    """Human-readable --provenance-report output."""
    print()
    print("MemChorus Provenance Report".center(72, "="))
    print()

    if report.get("status") == "not_found":
        print(f"Cache directory not found: {report.get('cache_dir')}")
        print("No cached MemPalace entries to audit. This is expected if MemChorus")
        print("has not yet auto-stored any memories, or if the cache directory")
        print("has been cleared.")
        print()
        return

    total = report.get("total", 0)
    with_sf = report.get("with_source_file", 0)
    missing = report.get("missing_source_file", 0)
    pct = report.get("coverage_pct", 0.0)

    print(f"Cache directory : {report.get('cache_dir')}")
    print(f"Total entries   : {total}")
    print(f"With provenance : {with_sf}  ({pct}%)")
    print(f"Missing prov  : {missing}")
    print()

    if missing > 0:
        print(f"Sample entries missing source_file (up to 5):")
        for name in report.get("sample_missing", []):
            print(f"  - {name}")
        print()
        if pct < 100:
            print(
                f"  => {missing} of {total} cached entries (i.e. {100 - pct:.1f}%) "
                "do not carry a source_file provenance field."
            )
            print(
                "     This typically means the entry was stored before the IMPL #166"
            )
            print(
                "     fix was applied (when capture_outcome did not set source_file"
            )
            print(
                "     in the payload).  New auto-stored entries should carry provenance."
            )
            print()
            print("  Proposed backfill policy for these pre-#166 entries (one-time migration):")
            print("    Option A) Leave source_file empty for this historical set — the original")
            print("               source cannot be recovered, so no locator is recorded.")
            print("    Option B) Mark these entries with an 'orphan' sentinel value to indicate")
            print("               a pre-#166 record with no source recovered.")
            print("    This is a one-time migration: once applied, the orphan set does not grow,")
            print("    because new auto-stored entries carry provenance automatically. The doctor")
            print("    does NOT apply any backfill itself — it remains read-only and diagnostic.")
        print()
    else:
        print("All cached entries carry a non-empty source_file provenance field.")
        print("IMPL #166 fix is active and provenance is being captured correctly.")
        print()


def _render_provenance_json(report: Dict[str, Any]) -> None:
    """Machine-readable --provenance-report output."""
    print(json.dumps(report, indent=2, sort_keys=True, default=str))


def _provenance_exit_code(report: Dict[str, Any]) -> int:
    """Exit code: 2=not found, 0=all have provenance, 1=some missing."""
    if report.get("status") == "not_found":
        return 2
    if report.get("missing_source_file", 0) > 0:
        return 1
    return 0


# ---------------------------------------------------------------------------
# --migration — read-only pre-flight for host migration (issue #283 item 6)
#
# Run on the *source* host BEFORE ``hermes backup``.  It is strictly
# read-only (it never moves, rewrites, or deletes anything) and reports the
# state a Hermes-native backup / profile export will and will not carry over:
#
#   * outside-home state that ``backup_paths()`` does NOT cover (data loss);
#   * paths outside ``$HOME`` (Hermes cannot preserve them);
#   * symlinked state / plugin directories (Hermes skips these on copy);
#   * a running MemPalace/MCP process holding ``*.sqlite3`` open (stop first);
#   * which state survives each of the item-5 mechanisms.
#
# It prints no secrets, supports ``--json``, and returns a non-zero exit code
# ONLY when there is a genuine data-loss finding (outside-$HOME state, or a
# symlinked dir in use).  A running sqlite holder is a data-loss *risk* and is
# also reported as non-zero, because copying an open VACUUM-ed WAL can
# truncate.  Pure information (the survival table, in-home state) is exit 0.
# ---------------------------------------------------------------------------


def _migration_sqlite_roots(profile: str, home: Path, hh: Optional[Path]) -> List[Path]:
    """Best-effort set of directories to scan for ``*.sqlite3`` files."""
    roots: List[Path] = []
    seen = set()

    def _add(p: Optional[Path]) -> None:
        if p is None:
            return
        try:
            rp = p.resolve()
        except (OSError, RuntimeError):
            rp = p
        if rp not in seen:
            seen.add(rp)
            roots.append(rp)

    from memchorus.hermes_home import profile_home

    _add(profile_home(profile))
    _add(hh)
    _add(home / ".mempalace")
    return roots


def _find_sqlite_files(roots: List[Path], limit: int = 200) -> List[Path]:
    """Recursively collect ``*.sqlite3`` / ``*.sqlite`` / ``*.db`` under roots."""
    out: List[Path] = []
    for root in roots:
        if not root.exists():
            continue
        try:
            for path in root.rglob("*"):
                try:
                    if not path.is_file():
                        continue
                    if path.suffix in (".sqlite3", ".sqlite", ".db"):
                        out.append(path)
                        if len(out) >= limit:
                            return out
                except OSError:
                    continue
        except (OSError, RuntimeError):
            continue
    return out


def _open_sqlite_holders(sqlite_files: List[Path]) -> List[Dict[str, Any]]:
    """Find processes with an open fd on any of the given sqlite files.

    Linux ``/proc`` scan; returns ``[]`` on non-Linux or any error. Never
    raises.
    """
    if not sqlite_files:
        return []
    try:
        targets = {str(f) for f in sqlite_files}
    except Exception:
        return []

    holders: List[Dict[str, Any]] = []
    seen_keys = set()
    try:
        entries = os.scandir("/proc")
    except OSError:
        return []
    with entries:
        for pid_dir in entries:
            if not pid_dir.name.isdigit():
                continue
            fd_dir = os.path.join("/proc", pid_dir.name, "fd")
            try:
                fds = os.listdir(fd_dir)
            except OSError:
                continue
            for fd in fds:
                try:
                    link = os.readlink(os.path.join(fd_dir, fd))
                except OSError:
                    continue
                if link not in targets:
                    continue
                key = (link, pid_dir.name)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                cmd = "?"
                try:
                    with open(os.path.join("/proc", pid_dir.name, "cmdline"), "rb") as fh:
                        cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
                except OSError:
                    pass
                holders.append({"file": link, "pid": int(pid_dir.name), "cmd": cmd})
    return holders


def _symlinked_state_dirs(profile: str, home: Path, hh: Optional[Path]) -> List[Dict[str, Any]]:
    """Report symlinked state / plugin directories that Hermes skips on copy.

    Scans the profile home and HERMES_HOME top-level (plus the ``plugins``
    subdir if present) for directories that are symlinks.
    """
    out: List[Dict[str, Any]] = []
    try:
        from memchorus.hermes_home import profile_home
        roots = [profile_home(profile)]
        if hh is not None:
            roots.append(hh)
    except Exception:
        roots = []

    for root in roots:
        if root is None or not root.exists():
            continue
        scan_dirs = [root]
        plugins = root / "plugins"
        if plugins.exists():
            scan_dirs.append(plugins)
        for sd in scan_dirs:
            try:
                items = os.listdir(sd)
            except OSError:
                continue
            for name in items:
                full = Path(sd) / name
                try:
                    if full.is_symlink() and full.is_dir():
                        out.append({"path": str(full), "name": name})
                except OSError:
                    continue
    # de-dupe by resolved path
    dedup = []
    seen = set()
    for entry in out:
        k = entry["path"]
        if k not in seen:
            seen.add(k)
            dedup.append(entry)
    return dedup


def _mechanism_survival(profile: str) -> Dict[str, Any]:
    """Classify each inventoried state entry by whether it survives each
    item-5 mechanism. Informational only (never a data-loss finding by itself).
    """
    try:
        from memchorus import state_inventory as inv
    except Exception:
        inv = None

    home: Optional[Path] = None
    hh: Optional[Path] = None
    p_home: Optional[Path] = None
    if inv is not None:
        try:
            home = inv._home()
            hh = inv._hermes_home()
            p_home = inv._profile_home(profile)
        except Exception:
            pass

    def _under(parent: Optional[Path], child: Path) -> bool:
        if parent is None:
            return False
        try:
            child.relative_to(parent)
            return True
        except (ValueError, TypeError):
            return False

    mechanisms = {
        "full_backup": {"survives": [], "dropped": []},
        "named_profile_export": {"survives": [], "dropped": []},
        "default_profile_export": {"survives": [], "dropped": []},
    }

    entries = []
    if inv is not None:
        try:
            entries = inv.inventory_for_profile(profile)
        except Exception:
            entries = []

    for e in entries:
        name = getattr(e, "name", "unknown")
        try:
            path = Path(getattr(e, "path"))
        except Exception:
            path = None
        # full backup: survives iff under $HOME
        if path is not None and _under(home, path):
            mechanisms["full_backup"]["survives"].append(name)
        else:
            mechanisms["full_backup"]["dropped"].append(name)
        # named-profile export: survives iff under the named profile home
        if path is not None and _under(p_home, path):
            mechanisms["named_profile_export"]["survives"].append(name)
        else:
            mechanisms["named_profile_export"]["dropped"].append(name)
        # default-profile export: Hermes allow-list drops memchorus.yaml, data/,
        # .mempalace/ — treat all MemChorus-owned state as lossy here.
        mechanisms["default_profile_export"]["dropped"].append(name)

    return mechanisms


def _migration_report() -> Dict[str, Any]:
    """Build the read-only --migration pre-flight report."""
    try:
        from memchorus import state_inventory as inv
        profile = inv._active_profile()
        home = inv._home()
        hh = inv._hermes_home()
    except Exception:
        profile = "default"
        home = Path.home()
        hh = None

    backup_paths: List[str] = []
    outside_home: List[Dict[str, Any]] = []
    uncovered: List[Dict[str, Any]] = []

    try:
        from memchorus import state_inventory as inv
        backup_paths = inv.backup_paths_for_profile(profile)
    except Exception:
        pass

    backup_set = {p for p in backup_paths}

    # outside-$HOME entries (data-loss if Hermes can't preserve them)
    try:
        from memchorus import state_inventory as inv
        for e in inv.outside_home_entries(profile):
            item = {
                "name": getattr(e, "name", "unknown"),
                "path": str(getattr(e, "path")),
                "category": str(getattr(e, "category", "")),
            }
            outside_home.append(item)
            # is it covered by backup_paths? (shouldn't be, since outside $HOME)
            if item["path"] not in backup_set and str(Path(item["path"]).resolve()) not in {
                str(Path(b).resolve()) for b in backup_paths
            }:
                uncovered.append(item)
    except Exception:
        pass

    # sqlite holders + symlinked dirs
    try:
        from memchorus.hermes_home import profile_home
        p_home = profile_home(profile)
    except Exception:
        p_home = None
    roots = _migration_sqlite_roots(profile, home, hh)
    sqlite_files = _find_sqlite_files(roots)
    open_holders = _open_sqlite_holders(sqlite_files)
    symlinked = _symlinked_state_dirs(profile, home, hh)

    mechanisms = _mechanism_survival(profile)

    # secret files present (informational — never a data-loss finding, but we
    # surface them so a reviewer can confirm they stay out of the archive).
    secrets: List[str] = []
    try:
        from memchorus import state_inventory as inv
        for e in inv.inventory_for_profile(profile):
            if getattr(e, "contains_secrets", False):
                secrets.append(getattr(e, "name", "unknown"))
    except Exception:
        pass

    # Data-loss findings: state outside $HOME, or symlinked dirs in use, or a
    # live sqlite holder (copy risk). WARN for anything else.
    data_loss = [
        {
            "severity": "data_loss",
            "message": f"state outside $HOME: {u['path']} ({u['name']}) — Hermes cannot "
                       "preserve it; move it under the profile home before backup.",
        }
        for u in uncovered
    ]
    data_loss += [
        {
            "severity": "data_loss",
            "message": f"symlinked state dir: {s['path']} — Hermes skips symlinked dirs "
                       "on copy; resolve the link before backup.",
        }
        for s in symlinked
    ]
    data_loss += [
        {
            "severity": "data_loss",
            "message": f"sqlite file open by pid {h['pid']} ({h['cmd']}): {h['file']} — "
                       "stop the MemPalace/MCP process before copying.",
        }
        for h in open_holders
    ]

    status = "data_loss" if data_loss else "clean"

    return {
        "profile": profile,
        "home": str(home),
        "hermes_home": str(hh) if hh else None,
        "status": status,
        "backup_paths": backup_paths,
        "outside_home": outside_home,
        "outside_home_uncovered": uncovered,
        "symlinked_dirs": symlinked,
        "open_sqlite": open_holders,
        "sqlite_files_scanned": len(sqlite_files),
        "mechanisms": mechanisms,
        "secrets_present": secrets,
        "findings": data_loss,
    }


def _render_migration_human(report: Dict[str, Any]) -> None:
    """Human-readable --migration output (no secrets)."""
    print()
    print("MemChorus Migration Pre-flight".center(72, "="))
    print()
    print(f"Profile       : {report.get('profile')}")
    print(f"Home          : {report.get('home')}")
    hh = report.get("hermes_home")
    print(f"HERMES_HOME   : {hh if hh else '(unset)'}")
    print()

    covered = report.get("backup_paths", [])
    print(f"backup_paths() covers {len(covered)} path(s):")
    for p in covered:
        print(f"  - {p}")
    print()

    unc = report.get("outside_home_uncovered", [])
    if unc:
        print(f"OUTSIDE-$HOME state NOT covered by backup_paths() ({len(unc)}):")
        for u in unc:
            print(f"  - {u['name']}: {u['path']}")
        print()
    else:
        print("All MemChorus state is under $HOME and covered by backup_paths().")
        print()

    syms = report.get("symlinked_dirs", [])
    if syms:
        print(f"Symlinked state directories (Hermes skips these) ({len(syms)}):")
        for s in syms:
            print(f"  - {s['path']}")
        print()

    holders = report.get("open_sqlite", [])
    if holders:
        print(f"Open *.sqlite3 handles ({len(holders)}) — stop before backup:")
        for h in holders:
            print(f"  - pid {h['pid']}: {h['file']}")
            print(f"      cmd: {h['cmd']}")
        print()

    mech = report.get("mechanisms", {})
    print("Per-mechanism survival (item-5 table):")
    for mname in ("full_backup", "named_profile_export", "default_profile_export"):
        block = mech.get(mname, {})
        surv = block.get("survives", [])
        dropped = block.get("dropped", [])
        print(f"  {mname}:")
        print(f"    survives ({len(surv)}): {', '.join(surv) if surv else '-'}")
        print(f"    dropped  ({len(dropped)}): {', '.join(dropped) if dropped else '-'}")
    print()

    findings = report.get("findings", [])
    if findings:
        print(f"DATA-LOSS findings ({len(findings)}) — resolve before `hermes backup`:")
        for f in findings:
            print(f"  [{f['severity']}] {f['message']}")
        print()
    else:
        print("No data-loss findings. State is safe for `hermes backup`.")
        print()


def _render_migration_json(report: Dict[str, Any]) -> None:
    """Machine-readable --migration output."""
    print(json.dumps(report, indent=2, sort_keys=True, default=str))


def _migration_exit_code(report: Dict[str, Any]) -> int:
    """Non-zero ONLY for data-loss findings (issue #283 item 6)."""
    if report.get("status") == "data_loss":
        return 1
    return 0


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def _chroma_db_integrity() -> "CheckResult":
    """ChromaDB store-health check (issues #358 / #364 / #369).

    Lazy import keeps the check optional: if the module is unavailable it
    degrades to a WARN instead of crashing the doctor.
    """
    try:
        from memchorus.check_chroma_db_integrity import check_chroma_db_integrity
    except ImportError as exc:
        return CheckResult(
            name="chroma_db_integrity",
            status=WARN,
            message=f"integrity module unavailable: {exc}",
        )
    return check_chroma_db_integrity()


def run_checks(strict: bool = False) -> List[CheckResult]:
    """Execute every check and return results.

    ``strict`` threads through to :func:`check_bin_entrypoints` (and
    :func:`check_wing_isolation`, #286 — cross-profile misroutes promoted from
    WARN to FAIL) and the ``--palace-layout`` path is handled separately in
    :func:`main` so a ``--strict`` invocation promotes a broken advertised bin
    entrypoint from WARN to FAIL (#252 / AC2). It defaults to ``False`` so
    existing callers that invoke ``run_checks()`` positionally are unaffected.
    """
    checks = [
        check_python_version,
        check_dependency_integrity,
        lambda: check_bin_entrypoints(strict=strict),
        check_memory_source_registration,
        check_embedding_collection_count,
        check_plugin_hooks,
        check_inprocess_interpreter,
        check_config_validation,
        check_auto_tune_pipeline,
        check_data_directory,
        lambda: _chroma_db_integrity(),
        check_project_record_resolution,
        check_test_suite,
        check_version_alignment,
        lambda: check_wing_isolation(strict=strict),
        lambda: check_wing_orphans(strict=strict),
    ]
    return [fn() for fn in checks]


# ---------------------------------------------------------------------------
# Report printer
# ---------------------------------------------------------------------------

_BADGES = {
    PASS: "\u2705",
    WARN: "\u26a0",
    FAIL: "\U0001f534",
}


def print_report(results: List[CheckResult]) -> None:
    """Print human-readable diagnostic report to stdout."""
    width = max(len(r.name) for r in results) + 8 if results else 42

    print()
    print(f"MemChorus Install Doctor".center(width, "="))
    print()

    counts = {PASS: 0, WARN: 0, FAIL: 0}

    for r in results:
        badge = _BADGES.get(r.status, "?")
        label = f"{r.name}:"
        line = f"  {label:<{width}} {badge} {r.message}"
        print(line)
        if r.hint:
            print(f"  {'':>{width}}     {r.hint}")
        counts[r.status] += 1

    # Summary line ---------------------------------------------------
    parts = [f"{counts[PASS]} passed"]
    if counts[WARN]:
        parts.append(f"{counts[WARN]} warnings")
    if counts[FAIL]:
        parts.append(f"{counts[FAIL]} failed")
    print()
    print("Summary: " + ", ".join(parts))
    print()


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _result_to_dict(r: CheckResult) -> Dict[str, Any]:
    """Serialise a CheckResult for ``--json`` output."""
    out: Dict[str, Any] = {
        "name": r.name,
        "status": r.status,
        "message": r.message,
    }
    if r.hint:
        out["hint"] = r.hint
    return out


def _emit(results: List[CheckResult], as_json: bool) -> None:
    """Render results either as the human report or as a JSON document."""
    if as_json:
        print(
            json.dumps(
                {
                    "ok": not any(r.status == FAIL for r in results),
                    "results": [_result_to_dict(r) for r in results],
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print_report(results)


def _repair_entrypoints_main(args: List[str], as_json: bool) -> int:
    """Self-heal malformed console-script launchers (GH #306).

    ``--repair [BIN_DIR]`` — BIN_DIR is the ``venv/bin`` directory to repair
    (optional; defaults to the bin directory of the interpreter running this
    repair).  ``--dry-run`` classifies and reports without writing.

    Exit codes:
      0  every present launcher is healthy or was repaired and re-verified
      1  at least one launcher could not be repaired/verified
      2  usage error
    """
    from memchorus import shebang_repair

    idx = args.index("--repair")
    bin_dir: Optional[Path] = None
    if idx + 1 < len(args) and not args[idx + 1].startswith("-"):
        bin_dir = Path(args[idx + 1])
    dry_run = "--dry-run" in args

    try:
        results = shebang_repair.repair_entrypoints(bin_dir=bin_dir, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 — repair must never crash the CLI
        print(f"[fail] entrypoint repair error: {exc}")
        return 1

    for r in results:
        print(r.describe())

    if dry_run:
        return 1 if any(r.action == "dry-run" for r in results) else 0

    # Re-verify: every repaired launcher must now classify as healthy.
    for r in results:
        if r.action == "unrecognized":
            # Present, but in a shape this repairer cannot fix (e.g. no
            # shebang at all) — leave it, but fail the run so the operator
            # knows a re-provision (GH #252 path) is required.
            print(f"[fail] {r.name} not repairable (unrecognized launcher shape)")
            return 1
        if r.action != "repaired":
            continue
        try:
            info = shebang_repair.classify(Path(r.path))
        except OSError:
            info = None
        if info is None or not info.ok:
            found = info.interpreter if info else "<unreadable>"
            print(f"[fail] {r.name} still malformed after repair: {found}")
            return 1

    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "repaired": [
                        {
                            "name": r.name,
                            "path": r.path,
                            "from": r.found_interpreter,
                            "to": r.set_interpreter,
                        }
                        for r in results
                        if r.action == "repaired"
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
    return 0


# ---------------------------------------------------------------------------
# Probe D (--retrieve "<key>") — the retrieve exit-contract probe (#255).
#
# Runs the real ``memchorus-recall retrieve <key>`` CLI and asserts BOTH the
# exit code AND the body/hint against the real contract:
#
#     0  resolved      (real body printed on stdout)
#     1  miss          (hint on stderr: "Key not found … re-fetch the live source")
#     2  unreachable   (source error)
#
# The stale expectation ("expect exit 2 per upstream #255") treated exit 2 as a
# *miss*; after the #255 fix a miss is exit 1 and exit 2 means *unreachable*.
# This probe therefore cannot be satisfied by a miss: it only goes GREEN when
# the exit code says resolved AND stdout carries a real body (not a hint).
# ---------------------------------------------------------------------------


def _locate_memchorus_recall() -> Optional[str]:
    """Find the ``memchorus-recall`` console script to probe.

    Prefer the one installed beside this interpreter (the same venv this
    doctor runs in), then fall back to ``PATH``.
    """
    import shutil

    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    candidate = os.path.join(exe_dir, "memchorus-recall")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return shutil.which("memchorus-recall")


def _flat_file_location(key: str) -> Optional[str]:
    """Return the first flat-file cache that actually holds ``<key>.json``.

    Checks the two persistent locations the #255 retrieve path consults:
    the MemPalace JSON cache and each profile's ``memories/`` directory.
    Returns the path when found, else ``None``.
    """
    home = os.path.expanduser("~")
    candidates = [os.path.join(home, ".hermes", "mempalace_cache", f"{key}.json")]
    profiles_dir = os.path.join(home, ".hermes", "profiles")
    if os.path.isdir(profiles_dir):
        try:
            profiles = sorted(os.listdir(profiles_dir))
        except OSError:
            profiles = []
        for p in profiles:
            candidates.append(os.path.join(profiles_dir, p, "memories", f"{key}.json"))
    candidates.append(os.path.join(home, ".hermes", "memories", f"{key}.json"))
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


_MISS_HINT_MARKERS = (
    "Key not found",
    "cold cache or never saved",
    "re-fetch the live source",
)


def _looks_like_miss_hint(text: str) -> bool:
    return any(marker in text for marker in _MISS_HINT_MARKERS)


def _retrieve_probe_report(key: str) -> Dict[str, Any]:
    """Run ``memchorus-recall retrieve <key>`` and assert exit code + body.

    Returns a report dict (``status`` ``resolved`` | ``miss`` |
    ``unreachable`` | ``inconsistent`` | ``error``) with ``expected_rc`` /
    ``actual_rc`` / ``stdout`` / ``stderr`` / ``body_present`` and a
    ``verdict`` (``green`` | ``red``). Never raises for expected failure
    modes — mirrors the ``_recall_query`` diagnostic style.
    """
    binary = _locate_memchorus_recall()
    flat = _flat_file_location(key)
    file_exists = flat is not None

    if binary is None:
        return {
            "key": key,
            "file_exists": file_exists,
            "flat_file": None,
            "status": "unreachable",
            "expected_rc": 0,
            "actual_rc": 2,
            "stdout": "",
            "stderr": (
                "memchorus-recall binary not found (not beside this "
                "interpreter and not on PATH)"
            ),
            "body_present": False,
            "verdict": "red",
            "reason": (
                "probe could not run: memchorus-recall is not available "
                "in this environment"
            ),
        }

    try:
        proc = subprocess.run(
            [binary, "retrieve", key],
            capture_output=True,
            text=True,
            timeout=30,
        )
        rc = proc.returncode
        out = proc.stdout or ""
        err = proc.stderr or ""
    except subprocess.TimeoutExpired:
        return {
            "key": key,
            "file_exists": file_exists,
            "flat_file": flat,
            "status": "error",
            "expected_rc": 0,
            "actual_rc": None,
            "stdout": "",
            "stderr": "probe timed out after 30s",
            "body_present": False,
            "verdict": "red",
            "reason": "memchorus-recall retrieve did not return within 30s",
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "key": key,
            "file_exists": file_exists,
            "flat_file": flat,
            "status": "error",
            "expected_rc": 0,
            "actual_rc": None,
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
            "body_present": False,
            "verdict": "red",
            "reason": f"probe failed to spawn memchorus-recall: {type(exc).__name__}",
        }

    body_present = bool(out.strip())
    miss_hint = _looks_like_miss_hint(out) or _looks_like_miss_hint(err)

    if rc == 0 and body_present and not miss_hint:
        status = "resolved"
        verdict = "green"
    elif rc == 1:
        status = "miss"
        verdict = "red"
    elif rc == 2:
        status = "unreachable"
        verdict = "red"
    else:
        # exit 0 with no real body (or a hint in the body) = a miss reported
        # as a hit — exactly the stale behaviour #255 removed. Flag it.
        status = "inconsistent"
        verdict = "red"

    return {
        "key": key,
        "file_exists": file_exists,
        "flat_file": flat,
        "status": status,
        "expected_rc": 0,
        "actual_rc": rc,
        "stdout": out,
        "stderr": err,
        "body_present": body_present,
        "miss_hint": miss_hint,
        "verdict": verdict,
    }


def _render_retrieve_probe_human(report: Dict[str, Any]) -> None:
    """Human render for ``--retrieve <key>`` (probe D, #255)."""
    key = report.get("key", "?")
    verdict = report.get("verdict", "red")
    status = report.get("status", "?")
    actual_rc = report.get("actual_rc")
    body_present = report.get("body_present")
    flat = report.get("flat_file")

    print(f"probe D (retrieve) — key: {key}")
    file_line = f"  flat file exists: {'yes' if report.get('file_exists') else 'no'}"
    if flat:
        file_line += f"  ({flat})"
    print(file_line)

    out = (report.get("stdout") or "").strip()
    err = (report.get("stderr") or "").strip()
    if out:
        print("  retrieve stdout:")
        for line in out.splitlines():
            print(f"    {line}")
    if err:
        print("  retrieve stderr:")
        for line in err.splitlines():
            print(f"    {line}")

    print("  expected: exit 0  (resolved, real body on stdout)")
    if actual_rc is None:
        print("  actual:   (probe did not run to completion)")
    else:
        print(f"  actual:   exit {actual_rc}  [{status}]")
    print(
        "  body assert: "
        + ("body present on stdout" if body_present else "no real body on stdout (hint or empty)")
    )
    print()
    if verdict == "green":
        print("  verdict:  GREEN (PASS) — exit code AND body agree the key resolved")
    else:
        print(
            "  verdict:  RED (FAIL) — this key did not resolve; a miss must "
            "fail the probe, not pass it"
        )


def _render_retrieve_probe_json(report: Dict[str, Any]) -> None:
    """JSON render for ``--retrieve <key>`` — stable schema."""
    out: Dict[str, Any] = {
        "key": report.get("key", ""),
        "file_exists": report.get("file_exists", False),
        "status": report.get("status", ""),
        "expected_rc": report.get("expected_rc"),
        "actual_rc": report.get("actual_rc"),
        "body_present": report.get("body_present", False),
        "verdict": report.get("verdict", ""),
    }
    if report.get("flat_file"):
        out["flat_file"] = report["flat_file"]
    if report.get("reason"):
        out["reason"] = report["reason"]
    print(json.dumps(out, indent=2, sort_keys=True, default=str))


def _retrieve_probe_exit_code(report: Dict[str, Any]) -> int:
    """GREEN (resolved) -> 0.  RED (miss/unreachable/inconsistent/error) -> 1.

    A miss is a *failure of the probe's expectation* (the key was expected to
    resolve), so it exits non-zero: the probe must distinguish a resolve from
    a miss rather than passing both.
    """
    return 0 if report.get("verdict") == "green" else 1


# ---------------------------------------------------------------------------
# Probe E (--inprocess) — the in-process interpreter import probe (#312).
#
# Verifies that the **in-process interpreter** — the gateway/tool python under
# ``~/.hermes/tools/python-*/bin/python3``, NOT the install venv — can
# ``import memchorus`` and resolve the orchestrator module. The MCP/CLI
# surface runs under the install venv, so a green MCP does NOT imply a live
# in-process hook (spec-312 clause 3). This probe is the gate that
# distinguishes the two surfaces: RED when the tool python cannot import
# memchorus (the #312 "recall silently dead in the gateway" regression), with
# expected-vs-actual so the operator sees exactly which interpreter failed.
#
#   GREEN   tool python imports memchorus + orchestrator ->
#           ``in-process interpreter OK (<path>)``
#   RED     import fails ->
#           expected: import memchorus OK under <interpreter>
#           actual:   <error line of the traceback>
#   YELLOW  no tool python found under ``~/.hermes/tools`` -> skip (not a
#           failure, but distinguishable from a red; see spec clause 2).
# ---------------------------------------------------------------------------


def _discover_tool_python() -> Optional[str]:
    """Find the in-process (gateway/tool) interpreter to probe.

    First match of ``~/.hermes/tools/python-*/bin/python3`` (glob, sorted).
    Returns ``None`` when no tool python is provisioned (probe E -> YELLOW
    skip, not a red).
    """
    import glob

    pattern = os.path.join(
        os.path.expanduser("~"), ".hermes", "tools", "python-*", "bin", "python3"
    )
    for path in sorted(glob.glob(pattern)):
        if os.path.isfile(path):
            return path
    return None


_PROBE_E_IMPORT = "import memchorus; import memchorus.orchestrator; print('ok')"


def _error_line(stderr: str, stdout: str) -> str:
    """Return the meaningful error line from a failed interpreter run.

    For a Python traceback the exception (e.g.
    ``ModuleNotFoundError: No module named 'memchorus'``) is the final
    non-empty line of stderr; for a plain one-line error it is that line.
    Falls back to the first stdout line, then a placeholder.
    """
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    if lines:
        return lines[-1]
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    return lines[0] if lines else "(no output)"


def _inprocess_probe_report(interpreter: Optional[str] = None) -> Dict[str, Any]:
    """Run ``<interpreter> -c "import memchorus; import memchorus.orchestrator; print('ok')"``
    and assert it succeeds in the in-process interpreter (probe E, #312).

    ``interpreter`` is the python to probe; when ``None`` it is discovered via
    :func:`_discover_tool_python`. Returns a report dict with
    ``interpreter`` / ``status`` (``ok`` | ``missing`` | ``error`` |
    ``skipped``) / ``expected`` / ``actual`` / ``stdout`` / ``stderr`` and a
    ``verdict`` (``green`` | ``red`` | ``yellow``). Never raises for expected
    failure modes — mirrors the ``_retrieve_probe_report`` (probe D) style.
    """
    if interpreter is None:
        interpreter = _discover_tool_python()

    if interpreter is None:
        return {
            "interpreter": None,
            "status": "skipped",
            "expected": "import memchorus OK under a tool python under ~/.hermes/tools",
            "actual": "",
            "stdout": "",
            "stderr": "",
            "verdict": "yellow",
            "reason": "no tool python found under ~/.hermes/tools",
        }

    expected = f"import memchorus OK under {interpreter}"
    try:
        proc = subprocess.run(
            [interpreter, "-c", _PROBE_E_IMPORT],
            capture_output=True,
            text=True,
            timeout=30,
        )
        rc = proc.returncode
        out = proc.stdout or ""
        err = proc.stderr or ""
    except subprocess.TimeoutExpired:
        return {
            "interpreter": interpreter,
            "status": "error",
            "expected": expected,
            "actual": "probe timed out after 30s",
            "stdout": "",
            "stderr": "",
            "verdict": "red",
            "reason": "in-process import probe did not return within 30s",
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "interpreter": interpreter,
            "status": "error",
            "expected": expected,
            "actual": f"{type(exc).__name__}: {exc}",
            "stdout": "",
            "stderr": "",
            "verdict": "red",
            "reason": f"probe failed to spawn the interpreter: {type(exc).__name__}",
        }

    if rc == 0 and "ok" in out:
        return {
            "interpreter": interpreter,
            "status": "ok",
            "expected": expected,
            "actual": "ok",
            "stdout": out,
            "stderr": err,
            "verdict": "green",
        }

    # Non-zero exit (or exit 0 without the expected marker) = the in-process
    # interpreter cannot import memchorus — exactly the #312 regression.
    return {
        "interpreter": interpreter,
        "status": "missing",
        "expected": expected,
        "actual": _error_line(err, out),
        "stdout": out,
        "stderr": err,
        "verdict": "red",
    }


def _render_inprocess_probe_human(report: Dict[str, Any]) -> None:
    """Human render for ``--inprocess`` (probe E, #312)."""
    interpreter = report.get("interpreter")
    verdict = report.get("verdict", "red")
    status = report.get("status", "?")

    print("probe E (in-process interpreter) — #312")
    print(f"  interpreter: {interpreter or '(none found under ~/.hermes/tools)'}")

    err = (report.get("stderr") or "").strip()
    if err:
        print("  interpreter stderr:")
        for line in err.splitlines():
            print(f"    {line}")

    print(f"  expected: {report.get('expected', '')}")
    if verdict == "yellow":
        print(f"  actual:   (skipped) {report.get('reason', '')}")
    else:
        print(f"  actual:   {report.get('actual') or '(no output)'}")
    print()
    if verdict == "green":
        print(
            "  verdict:  GREEN (PASS) — in-process interpreter resolves "
            "memchorus + orchestrator"
        )
    elif verdict == "yellow":
        print(
            "  verdict:  YELLOW (SKIP) — no tool python found; a skip is "
            "distinguishable from a red"
        )
    else:
        print(
            "  verdict:  RED (FAIL) — in-process interpreter cannot import "
            "memchorus (the #312 recall-silently-dead regression)"
        )


def _render_inprocess_probe_json(report: Dict[str, Any]) -> None:
    """JSON render for ``--inprocess`` — stable schema."""
    out: Dict[str, Any] = {
        "interpreter": report.get("interpreter"),
        "status": report.get("status", ""),
        "expected": report.get("expected", ""),
        "actual": report.get("actual", ""),
        "verdict": report.get("verdict", ""),
    }
    if report.get("reason"):
        out["reason"] = report["reason"]
    if report.get("stderr"):
        out["stderr"] = report["stderr"]
    print(json.dumps(out, indent=2, sort_keys=True, default=str))


def _inprocess_probe_exit_code(report: Dict[str, Any]) -> int:
    """GREEN -> 0.  YELLOW (skip) -> 0 (a skip is not a failure).  RED -> 1.

    A red means the in-process interpreter cannot import memchorus — a
    *failure of the probe's expectation* — so it exits non-zero: the probe
    must distinguish a live in-process hook from a dead one. A yellow skip
    (no tool python) is not a failure, and is kept distinguishable from a red
    via the ``verdict``/``status`` fields rather than the exit code.
    """
    return 0 if report.get("verdict") in ("green", "yellow") else 1


def check_inprocess_interpreter() -> CheckResult:
    """Probe E (#312) as a default-run check: the in-process interpreter must
    resolve memchorus (a different interpreter from the install venv).

    Maps the probe verdict onto the check status: green -> PASS, yellow ->
    WARN (skip, not a failure), red -> FAIL (the #312 regression). See
    spec-312-recall-degrade.md clause 2 for the expected-vs-actual contract.
    """
    report = _inprocess_probe_report()
    verdict = report.get("verdict")

    if verdict == "green":
        return CheckResult(
            name="inprocess_interpreter",
            status=PASS,
            message=f"in-process interpreter OK ({report.get('interpreter')})",
        )

    if verdict == "yellow":
        return CheckResult(
            name="inprocess_interpreter",
            status=WARN,
            message=(
                "in-process interpreter probe skipped: "
                "no tool python found under ~/.hermes/tools"
            ),
            hint=(
                "a skip is not a failure; provision a tool python under "
                "~/.hermes/tools to enable probe E"
            ),
        )

    # red — the in-process interpreter cannot import memchorus.
    return CheckResult(
        name="inprocess_interpreter",
        status=FAIL,
        message=(
            f"expected: import memchorus OK under {report.get('interpreter')}; "
            f"actual: {report.get('actual') or '(no output)'}"
        ),
        hint=(
            "the in-process (gateway/tool) interpreter cannot import memchorus — "
            "recall injection is silently dead in the gateway; install memchorus "
            "into that interpreter (spec-312 clause 3), then restart the gateway"
        ),
    )


def main(argv: Optional[List[str]] = None) -> int:
    """Entry point for ``memchorus-doctor``.

    Supported flags::

        memchorus-doctor                 full install-health report (default)
        memchorus-doctor --deps-check    focused dependency-coherence report
                                         (OTel family / core integrity)
        memchorus-doctor --recall "Q"    recall explainability: run the live recall
                                         pipeline for a query and explain each
                                         candidate's score + budget/suppression
        memchorus-doctor --limit N       --recall max-candidates (default 10)
        memchorus-doctor --palace-layout report whether the configured palace
                                         root points at the dir that holds
                                         chroma.sqlite3 (canonical layout)
        memchorus-doctor --palace-layout --strict
                                         --strict makes a legacy-leaf split
                                         FAIL (non-zero exit) so a gate can
                                         block on it
        memchorus-doctor --palace-root <root>
                                         classify this specific root rather
                                         than ``~/.mempalace``
        memchorus-doctor --wing-isolation audit the active profile's palace for
                                         foreign (misrouted) wings (#286).
                                         Out-of-namespace wings are WARN; under
                                         ``--strict`` cross-profile misroutes
                                         are promoted to FAIL (non-zero exit).
        memchorus-doctor --wing-orphans   row-weighted census of embedding rows
                                         stranded in unmapped wing values
                                         (#305): timestamps, empty/None wings,
                                         case-variants, unrecognized slugs.
                                         PASS/WARN/FAIL with count + percentage;
                                         ``--strict`` promotes orphans to FAIL.
        memchorus-doctor --wing-migrate [APPLY]
                                         orphan wing reassignment (#305):
                                         dry-run by default (report the plan),
                                         ``APPLY`` repoints wing metadata in
                                         chroma.sqlite3 (backup made first).
                                         Never touches the embeddings table.
        memchorus-doctor --project <name>  resolve the keyed ``project:<name>``
                                         record (IMPL #163.4 / spec §4.7) and
                                         print its location / standard /
                                         reconciled channels
        memchorus-doctor --retrieve <key>  probe D (#255): run the real
                                         ``memchorus-recall retrieve <key>``
                                         and assert BOTH the exit code
                                         (0 resolved / 1 miss / 2 unreachable)
                                         AND the body — GREEN on a resolve,
                                         RED on a miss/unreachable
        memchorus-doctor --inprocess [INTERPRETER]
                                         probe E (#312): verify the
                                         in-process (gateway/tool) interpreter
                                         can import memchorus + orchestrator.
                                         INTERPRETER is optional and defaults
                                         to the discovered tool python under
                                         ~/.hermes/tools — GREEN when it
                                         imports, RED with expected-vs-actual
                                         when it cannot, YELLOW skip when no
                                         tool python is provisioned
        memchorus-doctor --json          emit machine-readable JSON instead of
                                         the human table
        memchorus-doctor --repair [BIN_DIR]
                                         rewrite malformed console-script
                                         launchers (doubled shebang paths,
                                         GH #306). BIN_DIR defaults to the
                                         bin directory of the interpreter
                                         running the repair.

    Returns:
      * full report / ``--palace-layout`` / ``--deps-check`` -> 0 when no FAIL,
        1 otherwise (a WARN is not a failure; under ``--strict`` a legacy
        palace layout is promoted to FAIL, see :func:`palace_layout_report`).
      * ``--recall <q>`` -> 0 when the pipeline ran (``status`` ``ok``, even if
        the result set is empty), 1 when the pipeline could not run (no
        registered orchestrator, or ``search`` raised), 2 on bad arguments.
        A diagnostic is always printed.
      * ``--project <name>`` -> 0 when the record resolved (``status`` ``ok``),
        1 when it did not (no orchestrator registered, source opted out, or
        the resolver raised), 2 on bad arguments. A diagnostic is always
        printed (human or ``--json``).
      * ``--retrieve <key>`` (probe D, #255) -> 0 when the key resolved
        (exit 0 AND a real body on stdout), 1 when it did not (miss,
        unreachable, inconsistent, or the probe could not run), 2 on bad
        arguments. A diagnostic is always printed showing the expected
        contract (exit 0 + body) versus the actual exit code and body.
      * ``--inprocess [INTERPRETER]`` (probe E, #312) -> 0 when the
        in-process interpreter resolves memchorus (green) or is skipped
        (yellow — no tool python), 1 when it cannot import memchorus
        (red — the #312 recall-silently-dead regression). A diagnostic is
        always printed showing the expected import contract versus the
        actual interpreter stderr.
      * ``--repair [BIN_DIR]`` -> 0 when every present launcher is healthy or
        was repaired and re-verified, 1 when any launcher remains malformed,
        2 on bad arguments.
      * ``--collections`` (issue #349) -> scan all profile stores for
        collections that do NOT use the ``memchorus_`` prefix. LEGACY
        prefixes (mempalace_, mem_chorus_, palace_, mem_) are reported as
        FAIL; PASS when all collections are canonical. Detection only —
        never moves data. The hint names ``memchorus-fix-collections``
        as the migration path.
      * ``--embedding-count`` (issue #338) -> count *embedding rows* per
        profile palace, separating live rows from orphaned rows. FAIL when
        any store has orphaned (search-invisible) rows or holds 0 rows; WARN
        when a provisioned store holds only a seed row. Detection only —
        repair is ``memchorus-embedding-integrity --apply``.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args

    # ------------------------------------------------------------------ #
    # --repair [BIN_DIR] — self-heal malformed console-script launchers   #
    # (GH #306)                                                          #
    # ------------------------------------------------------------------ #
    if "--repair" in args:
        return _repair_entrypoints_main(args, as_json)

    # ------------------------------------------------------------------ #
    # --status — active-project closet + corpus-imbalance diagnostic       #
    # (#209 + #206)                                                      #
    # ------------------------------------------------------------------ #
    if "--status" in args:
        report = _status_report()
        if as_json:
            _render_status_json(report)
        else:
            _render_status_human(report)
        return 0  # a diagnostic is never a failure; it is information.

    # ------------------------------------------------------------------ #
    # --recall "<query>" — explain a live recall decision (IMPL #173)     #
    # ------------------------------------------------------------------ #
    if "--recall" in args:
        try:
            idx = args.index("--recall")
            if idx + 1 >= len(args):
                print(
                    "error: --recall requires a query string, e.g. "
                    '--recall "deployment note"'
                )
                return 2
            query = args[idx + 1]
        except ValueError:  # unreachable — `in` already gated this branch
            return 2

        limit = 10
        if "--limit" in args:
            try:
                lidx = args.index("--limit")
                if lidx + 1 >= len(args):
                    print("error: --limit requires an integer value")
                    return 2
                limit = max(1, int(args[lidx + 1]))
            except ValueError as exc:
                print(f"error: --limit must be an integer (got {exc})")
                return 2

        report = _recall_query(query, limit)
        if as_json:
            _render_recall_json(report)
        else:
            _render_recall_human(report)
        return _recall_exit_code(report)

    # ------------------------------------------------------------------ #
    # --project "<name>" — resolve the keyed project:<name> record        #
    # (IMPL #163.4, spec §4.7)                                            #
    # ------------------------------------------------------------------ #
    if "--project" in args:
        try:
            idx = args.index("--project")
            if idx + 1 >= len(args):
                print('error: --project requires a project name, e.g. --project "memchorus"')
                return 2
            project_name = args[idx + 1]
        except ValueError:  # unreachable — `in` already gated this branch
            return 2

        report = _project_record_report(project_name)
        if as_json:
            _render_project_report_json(report)
        else:
            _render_project_report_human(report)
        return _project_exit_code(report)

    # ------------------------------------------------------------------ #
    # --retrieve "<key>" — probe D: assert the #255 retrieve exit         #
    # contract (0 resolved / 1 miss / 2 unreachable) on BOTH the exit     #
    # code and the body/hint. A miss must RED the probe, not pass it.     #
    # ------------------------------------------------------------------ #
    if "--retrieve" in args:
        try:
            idx = args.index("--retrieve")
        except ValueError:  # unreachable — `in` already gated this branch
            idx = -1
        if idx < 0 or idx + 1 >= len(args):
            print('error: --retrieve requires a key, e.g. --retrieve "learning-abc123"')
            return 2
        retrieve_key = args[idx + 1]
        if not retrieve_key:
            print("error: --retrieve key must be non-empty")
            return 2

        rreport = _retrieve_probe_report(retrieve_key)
        if as_json:
            _render_retrieve_probe_json(rreport)
        else:
            _render_retrieve_probe_human(rreport)
        return _retrieve_probe_exit_code(rreport)

    # ------------------------------------------------------------------ #
    # --inprocess [INTERPRETER] — probe E: verify the in-process          #
    # (gateway/tool) interpreter can `import memchorus` + orchestrator.   #
    # A green MCP/CLI does NOT imply a live in-process hook (spec-312     #
    # clause 3). INTERPRETER is optional and defaults to the discovered   #
    # tool python under ~/.hermes/tools; an explicit path lets an         #
    # operator / test point the probe at a specific interpreter.          #
    # ------------------------------------------------------------------ #
    if "--inprocess" in args:
        try:
            idx = args.index("--inprocess")
        except ValueError:  # unreachable — `in` already gated this branch
            idx = -1
        inprocess_interpreter = None
        if idx >= 0 and idx + 1 < len(args) and not args[idx + 1].startswith("--"):
            inprocess_interpreter = args[idx + 1]

        ereport = _inprocess_probe_report(inprocess_interpreter)
        if as_json:
            _render_inprocess_probe_json(ereport)
        else:
            _render_inprocess_probe_human(ereport)
        return _inprocess_probe_exit_code(ereport)

    # ------------------------------------------------------------------ #
    # --migration — read-only pre-flight for host migration (#283 item 6)  #
    # ------------------------------------------------------------------ #
    if "--migration" in args:
        report = _migration_report()
        if as_json:
            _render_migration_json(report)
        else:
            _render_migration_human(report)
        return _migration_exit_code(report)

    # ------------------------------------------------------------------ #
    # --palace-layout / --deps-check / full install-health report          #
    # --provenance-report — audit source_file coverage in local cache      #
    # ------------------------------------------------------------------ #
    if "--provenance-report" in args:
        report = _provenance_report()
        if as_json:
            _render_provenance_json(report)
        else:
            _render_provenance_human(report)
        return _provenance_exit_code(report)

    # ------------------------------------------------------------------ #
    # --wing-orphans — row-weighted orphan census (#305)                  #
    # --wing-migrate [APPLY] — orphan wing reassignment (#305)            #
    # ------------------------------------------------------------------ #
    if "--wing-orphans" in args:
        results = [check_wing_orphans(strict="--strict" in args)]
        _emit(results, as_json)
        return 1 if any(r.status == FAIL for r in results) else 0

    if "--wing-migrate" in args:
        import memchorus.wing_migrate as _wing_migrate

        idx = args.index("--wing-migrate")
        apply_ = (
            idx + 1 < len(args)
            and not args[idx + 1].startswith("--")
            and args[idx + 1].upper() == "APPLY"
        )
        profile = None
        if "--profile" in args:
            pi = args.index("--profile")
            if pi + 1 < len(args):
                profile = args[pi + 1]
        palace_dir = None
        if "--palace-root" in args:
            pr = args.index("--palace-root")
            if pr + 1 < len(args):
                palace_dir = Path(args[pr + 1]).expanduser()
        result = _wing_migrate.apply_migration(
            palace_dir=palace_dir,
            profile=profile,
            dry_run=not apply_,
            make_backup=True,
        )
        if as_json:
            print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
        else:
            print(result.human_summary())
        if result.error:
            return 2
        if not result.dry_run and result.orphan_rows_after > 0:
            return 1
        return 0

    # ------------------------------------------------------------------ #
    # --pointer-keys — pointer-key vs drawer_id mismatch probe (issue     #
    # #331).  Validates the GH-330 flat/drawer resolution invariant.      #
    # ------------------------------------------------------------------ #
    if "--pointer-keys" in args:
        extra = _collect_pointer_keys(args)
        exit_code, check, report = run_pointer_key_probe(
            strict="--strict" in args, extra_keys=extra
        )
        if as_json:
            payload = report.to_dict()
            payload["check"] = dataclasses.asdict(check)
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            _emit([check], as_json)
        return exit_code

    # ------------------------------------------------------------------ #
    # --collections — validate canonical memchorus_ prefix (issue #349)    #
    # ------------------------------------------------------------------ #
    if "--collections" in args:
        results = [check_collections(strict=True)]
        _emit(results, as_json)
        return 1 if any(r.status == FAIL for r in results) else 0

    # ------------------------------------------------------------------ #
    # --embedding-count — #338: real embedding rows per profile palace +  #
    # orphan detection (no store may hold only a seed row or stranded     #
    # rows invisible to search). Detection only — repair is a separate    #
    # step (memchorus-embedding-integrity --apply).                       #
    # ------------------------------------------------------------------ #
    if "--embedding-count" in args:
        results = [check_embedding_collection_count()]
        _emit(results, as_json)
        return 1 if any(r.status == FAIL for r in results) else 0

    # ------------------------------------------------------------------ #
    # --deps-check / default install-health report                         #
    # ------------------------------------------------------------------ #
    deps_only = "--deps-check" in args
    palace_layout = "--palace-layout" in args
    wing_iso = "--wing-isolation" in args
    strict = "--strict" in args

    def _value(flag: str) -> Optional[str]:
        if flag in args:
            idx = args.index(flag)
            if idx + 1 < len(args):
                return args[idx + 1]
        return None

    explicit_root = _value("--palace-root")

    if wing_iso:
        results = [check_wing_isolation(strict=strict)]
    elif palace_layout:
        results = palace_layout_report(strict=strict, explicit_root=explicit_root)
    elif deps_only:
        results = deps_check_report()
    else:
        results = run_checks(strict=strict)
    _emit(results, as_json)
    return 1 if any(r.status == FAIL for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
