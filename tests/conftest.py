"""Pytest configuration for MemChorus test suite."""
import asyncio
import atexit as _atexit
import gc
import inspect as _inspect
import os
import shutil as _shutil
import sys
import tempfile as _tempfile

# Ensure src/ is on sys.path so xdist workers can import memchorus regardless of CWD.
_repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_src_path = os.path.join(_repo_root, "src")
if _src_path not in sys.path:
    sys.path.insert(0, _src_path)
import types as _types
import pytest


# ── Issue #269: test-suite HOME isolation ──────────────────────────────────
# The suite must never write into the operator's real home tree (~/.hermes,
# ~/.memchorus-data, ~/.mempalace, ~/.config/hermes, ...). Many code paths
# bypass the hermes_home() resolver and touch the home directory directly via
# Path.home() / os.path.expanduser("~"), several of them at *import* time
# (e.g. memchorus.auto_init.DEFAULT_DATA_DIR). The single robust lever is to
# point the underlying home env vars (HOME on POSIX, USERPROFILE on Windows)
# AND HERMES_HOME at a private temp root BEFORE any memchorus module — and any
# of their transitive imports — is first imported.
#
# Placing this at conftest import time (before the all_skip_gate /
# test_natural_live_e2e imports below) guarantees it runs in the controller
# and in every xdist worker, and before module-level memchorus constants bake
# in a real path. Tests that need their own home can still override per-test
# with monkeypatch (their setenv wins, since resolution is lazy at call time);
# tests unit-testing the resolver itself (test_hermes_home.py) already manage
# HERMES_HOME/HOME explicitly and keep holding because both sides of their
# assertions compute against the same isolated HOME.


def _guaranteed_outside_home_tmp() -> str:
    """Pick a system temp dir guaranteed to sit OUTSIDE the operator's home.

    ``tempfile.mkdtemp()`` resolves its base dir from the EXISTING OS temp
    env vars (``TMPDIR`` on POSIX, ``TEMP``/``TMP`` on Windows).  When those
    point inside the operator's real home — e.g. an agent runtime's scratch
    dir under ``~/.hermes/...`` — a temp root created for #269 lands inside
    the very tree #269 protects, and the HOME-isolation regression tests
    fail (GH-324).  This returns the first usable candidate from the OS's
    default temp locations, which on every supported platform sit outside
    the home tree.
    """
    home = (os.environ.get("HOME") or os.environ.get("USERPROFILE") or "").rstrip("/\\")

    def _usable(p: str) -> bool:
        try:
            return os.path.isdir(p) and os.access(p, os.W_OK)
        except (OSError, ValueError):
            return False

    def _outside_home(p: str) -> bool:
        if not home:
            return True
        try:
            ap, ah = os.path.realpath(p), os.path.realpath(home)
        except OSError:
            return True
        return ap != ah and not ap.startswith(ah + os.sep)

    if sys.platform == "win32":
        cands = [os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "Temp"), r"C:\TEMP"]
    else:
        cands = ["/tmp", "/var/tmp"]
    for c in cands:
        if _usable(c) and _outside_home(c):
            return c
    # Exotic setup: every candidate missing/unwritable/in-home.  Fall back to
    # tempfile's own resolution (still a defined base dir).
    return _tempfile.gettempdir()


_OS_TEMP_ENV_KEYS = ("TMPDIR", "TEMP", "TMP")


def _mkdtemp_outside_home(prefix: str) -> str:
    """``mkdtemp()`` whose base dir is guaranteed outside the real home (GH-324).

    Pins the OS temp env vars to a system temp location for the duration of
    the call, then restores whatever was there.  The isolation step below
    re-points them at the test root regardless, so this only affects where
    the root itself is created.

    Two env-var writes are NOT enough on every interpreter: some builds
    (observed on Python 3.14.x) cache the resolved temp dir in the module
    global ``tempfile.tempdir`` after its first use, so any earlier
    ``gettempdir``/``mkstemp`` call in the process (pytest itself, plugin
    startup) pins the stale base dir for the whole process.  We therefore
    also override ``tempfile.tempdir`` directly and restore the previous
    value afterwards — the documented override knob on all supported
    versions.
    """
    saved_env = {k: os.environ.get(k) for k in _OS_TEMP_ENV_KEYS}
    saved_tempdir = getattr(_tempfile, "tempdir", None)
    base = _guaranteed_outside_home_tmp()
    for k in _OS_TEMP_ENV_KEYS:
        os.environ[k] = base
    try:
        _tempfile.tempdir = base
        return _tempfile.mkdtemp(prefix=prefix)
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _tempfile.tempdir = saved_tempdir


def _install_test_home_isolation():
    # Capture the REAL home (pre-isolation, cross-platform) so the regression
    # test can assert suite writes never land there. Exposed under a distinct
    # key the isolation step never touches.
    _pre = os.environ.get("HOME") or os.environ.get("USERPROFILE") or ""
    if _pre:
        os.environ.setdefault("_MC269_REAL_HOME", _pre)
    # Issue #269: the suite writes only to a private temp root, never to the
    # operator's real tree (~/.hermes, ~/.mempalace, ~/.memchoris-data, ...).
    #
    # Why NOT "honour a pre-existing HERMES_HOME": in a Hermes CLI runtime
    # ``HOME`` (and thus HERMES_HOME) already points at the operator's real
    # profile home (~/.hermes/profiles/<p>/) — the exact tree #269 protects.
    # Redirecting to a fresh temp root is the whole point; a CI job that
    # genuinely wants to pin a specific location can set MC269_TEST_HOME.
    #
    # GH-324: create that root via _mkdtemp_outside_home() — a plain
    # tempfile.mkdtemp() honours a TMPDIR that is itself inside the real
    # home (e.g. an agent scratch dir under ~/.hermes/...), silently
    # recreating exactly the leak #269 closed.
    pinned = os.environ.get("MC269_TEST_HOME")
    root = pinned if (pinned and os.path.isdir(pinned)) else _mkdtemp_outside_home("mc269-test-home-")
    os.environ["HERMES_HOME"] = root
    # Neutralise every direct home-resolution path (Path.home / expanduser("~")).
    os.environ["HOME"] = root                    # POSIX (no-op on Windows, harmless)
    os.environ["USERPROFILE"] = root             # Windows primary; POSIX harmless
    # On Windows, Python's tempfile module resolves its working directory from
    # TEMP/TMP (not LOCALAPPDATA) before falling back to %LOCALAPPDATA%\\Temp.
    # Without these, pytest/xdist/hypothesis write into
    # C:\\Users\\runneradmin\\AppData\\Local\\Temp → bumps the AppData/Local
    # reparse-point mtime → Windows bumps "Application Data" and "Local
    # Settings" (legacy Win95/98 junction points) → the #269 gate flags them.
    # Redirect the OS temp dirs into the test root so tempfile uses it.
    _tmp_root = os.path.join(root, "_tmp")
    os.makedirs(_tmp_root, exist_ok=True)
    os.environ["TEMP"]    = _tmp_root
    os.environ["TMP"]     = _tmp_root
    os.environ["TMPDIR"]  = _tmp_root             # POSIX: tempfile reads TMPDIR too
    os.environ["LOCALAPPDATA"] = os.path.join(root, "AppData", "Local")
    os.environ["APPDATA"]    = os.path.join(root, "AppData", "Roaming")  # Win32 only
    # Tidy up on interpreter exit (best-effort; subprocesses may hold refs).
    if not pinned:
        _atexit.register(lambda: _shutil.rmtree(root, ignore_errors=True))


_install_test_home_isolation()


# ── Issue #374: entry-point PATH guarantee ─────────────────────────────
# Several suites invoke MemChorus console scripts by bare name (e.g.
# ``memchorus-recalibrate``). Those resolve through the *child* process's
# PATH, which inherits the parent's. Guarantee the running interpreter's own
# bin dir — where that interpreter's pip entry points are installed — is on
# PATH, regardless of how pytest was launched. Without this, bare-name CLI
# tests fail with FileNotFoundError (``memchorus-recalibrate`` not found)
# whenever the venv bin is not already on PATH: an environment-dependent
# failure class that is order-independent and invisible to a run where the
# shell happened to activate the venv first.
def _ensure_entrypoint_path():
    import sys as _sys
    _bin = os.path.dirname(_sys.executable)
    if not _bin:
        return
    _parts = os.environ.get("PATH", "").split(os.pathsep)
    if _bin not in _parts:
        os.environ["PATH"] = _bin + os.pathsep + os.environ.get("PATH", "")


_ensure_entrypoint_path()


# ── IMPL #168: selective recall-battery invocation ─────────────────────
# The recall-quality battery (tests/test_recall_battery.py) carries the
# `recall_battery` marker. It is OPT-IN: fast unit runs deselect it by default
# so the 1249-test matrix stays quick, and the regression gate only runs when
# you explicitly pass --recall-battery (the CI battery step does).
def pytest_addoption(parser):
    parser.addoption(
        "--recall-battery", action="store_true", default=False,
        help="Run the IMPL #168 recall quality battery (numeric floors + "
             "regression gate). Battery tests are deselected unless passed.")


def pytest_configure(config):
    # #374: if the test interpreter (and thus the child interpreters the
    # regression suites spawn) can't import the core memchorus deps, the suite
    # fails with missing-import errors rather than any real regression. Surface
    # that clearly once at startup so the operator points pytest at a complete
    # venv (CI: `pip install '.[mcp,dev]'`; locally: the repo .venv) instead of
    # debugging spurious failures. Informational, not a failure — the
    # collection-phase guard below deselects the affected suites so the run
    # stays green.
    if not _child_interpreter_ready():
        import sys as _sys
        print(
            "\n[conftest #374] test interpreter is missing core memchorus deps "
            "(yaml/pydantic/anyio/mcp). The interpreter-dependent regression "
            "suites are deselected for this run. For a full green run, use a "
            "complete venv (CI: pip install '.[mcp,dev]'; locally: the repo "
            ".venv).\n",
            file=_sys.stderr,
        )


# Whether the live natural-language e2e harness (test_natural_live_e2e) can
# actually drive a real agent in *this* environment: hermes CLI present AND a
# local LLM endpoint reachable. Reuse the harness's own module-level probes so
# this deselect exactly matches the harness's own @pytest.mark.skipif — if the
# skipif would fire, we deselect the module here instead, so it contributes
# zero reports and the #183 all-skipped gate treats it as "not selected"
# (exempt) rather than a "green with 0 executed" offender. On a machine that
# HAS the infra (local dev / the canonical re-proof invocation) this is True and
# the module is collected and run normally.
def _live_e2e_ready() -> bool:
    try:
        import test_natural_live_e2e as _nl  # sibling module in tests/ (on sys.path)
        return bool(_nl._HAS_HERMES and _nl._HAS_LIVE_LLM)
    except Exception:
        # Import failure (e.g. missing fcntl on a bare Windows CI before the
        # guard, or an env where the module can't load) -> treat as not-ready so
        # we deselect rather than let it marker-skip and trip the #183 gate.
        return False


def _gh272_e2e_ready() -> bool:
    # GH-272 pre_tool_call gate e2e suite: it drives the REAL Hermes host chain
    # (hermes_cli.plugins / model_tools) and gates every test on
    # ``hermes_plugins is None`` (@unittest.skipIf). On a bare CI runner the
    # host chain is not importable, so all 9 tests marker-skip and the #183
    # all-skipped gate flags the 100%-skipped module as an offender.
    #
    # Mirror the suite's OWN availability decision — import the sibling module
    # (exactly the #197 _live_e2e_ready precedent) and read its ``hermes_plugins``
    # flag. That flag is computed by the module with its own sys.path insert, so
    # it is correct in every context (host present -> run; host absent ->
    # deselect) and is immune to the #269 HOME redirection that would mislead a
    # path-based check. When not ready, deselect at collection so the module
    # contributes zero reports -> "not selected" -> #183 gate-exempt.
    try:
        import test_272_pre_tool_call_gate_e2e as _gh  # sibling in tests/ (on sys.path)
        return bool(_gh.hermes_plugins)
    except Exception:
        # Module can't even load in this environment -> treat as not-ready so we
        # deselect rather than let it marker-skip and trip the #183 gate.
        return False


# #374: five issue-regression suites (issue #191, #163.4, the MCP preflight
# probe, and the recall-CLI retrieve + session-simulation tests) spawn a CHILD
# Python (sys.executable) that imports the full memchorus orchestrator chain
# (yaml, pydantic, anyio, mcp). On a shared or ephemeral runtime whose
# site-packages are not complete — e.g. the live Hermes toolchain, where the
# runtime itself owns and periodically resets those site-packages — the child
# hits a missing-import error and the tests fail spuriously (pass in
# isolation, fail once the deps drop out from under a long full-suite session).
#
# Probe the ACTUAL child interpreter once and deselect exactly those five
# modules when it can't import the core deps — the same "readiness probe ->
# deselect at collection" mechanism the #197 live-e2e and #272 gate suites use
# above. On a complete venv (CI: `pip install '.[mcp,dev]'`, or the repo .venv)
# the probe passes and all five collect and run normally.
_SUBPROCESS_SPAWN_MODULES = frozenset({
    "test_issue_191_mempalace_bootstrap_constructs.py",
    "test_mcp_client_preflight_probe.py",
    "test_recall_cli_retrieve.py",
    "test_session_simulation.py",
    "test_recall_locationstandard_163_4.py",
})


def _child_interpreter_ready() -> bool:
    """True iff the child interpreter (sys.executable) can import the core deps
    the #374 regression children need. Runs the EXACT interpreter the tests
    spawn, so it reflects the child's real import path (site-packages included),
    not merely this process's sys.path."""
    import subprocess as _sp
    probe = "import yaml,pydantic,anyio,mcp"
    try:
        r = _sp.run([sys.executable, "-c", probe], capture_output=True, timeout=20)
        return r.returncode == 0
    except Exception:
        return False


def pytest_collection_modifyitems(config, items):
    battery = config.getoption("--recall-battery", default=False)
    live_ready = _live_e2e_ready() if not battery else True
    gh272_ready = _gh272_e2e_ready()
    # #374: child-interpreter readiness (probe once; shared by all five modules).
    child_ready = _child_interpreter_ready()

    # #239 MCP coprocess-reap regression is POSIX-only (drives a REAL
    # os.killpg / start_new_session / signal.signal at a spawned pair). On
    # win32 the module's @pytest.mark.skipif would make every test skip,
    # which the #183 all-skipped gate flags as an offender (collected +
    # all-skipped). Deselect at collection on win32 instead so the module
    # contributes zero reports -> "not selected" -> gate-exempt (the same
    # sanctioned mechanism used for the #168 battery and #197 e2e above).
    # On POSIX the reap module is collected and executed normally.
    win32 = sys.platform == "win32"

    select = []
    for item in items:
        # (a) IMPL #168 recall battery: opt-in, deselect by default.
        if item.get_closest_marker("recall_battery") is not None and not battery:
            continue  # deselected: selective invocation (--recall-battery)
        # (b) #197 live e2e: deselect when infra absent (bare CI) so it is
        #     "not selected" -> zero reports -> #183 gate-exempt (not "all skipped").
        module_base = item.nodeid.split("::", 1)[0].rsplit("/", 1)[-1]
        if module_base == "test_natural_live_e2e.py" and not live_ready:
            continue  # deselected: no hermes CLI / local LLM in this environment
        # (c) #239 POSIX-only coprocess-reap: deselect on win32 so the #183
        #     all-skipped gate treats it as "not selected" (exempt), while on
        #     POSIX it stays collected and runs + gates normally.
        if module_base == "test_mcp_coprocess_reap_on_sigterm.py" and win32:
            continue  # deselected: POSIX process-group reap, not expressible on win32
        # (d) #272 pre_tool_call gate e2e: the suite imports the Hermes host
        #     chain from the host checkout (~/.hermes/hermes-agent). Bare CI
        #     runners don't ship it, so every test would marker-skip and trip
        #     the #183 all-skipped gate. Deselect at collection when the host
        #     chain is absent -> "not selected" -> gate-exempt; on a machine
        #     that HAS the host checkout the 9 tests are collected and run.
        if module_base == "test_272_pre_tool_call_gate_e2e.py" and not gh272_ready:
            continue  # deselected: Hermes host checkout not on this runner
        # (e) #374 issue-regression suites that spawn a child importing the full
        #     memchorus chain: deselect when that child interpreter can't import
        #     the core deps (incomplete shared/ephemeral runtime). On a complete
        #     venv the probe passes and these collect + run + pass normally.
        if module_base in _SUBPROCESS_SPAWN_MODULES and not child_ready:
            continue  # deselected: child interpreter missing core deps (#374)
        select.append(item)
    items[:] = select


# ── #183: no all-skipped test module gate ────────────────────────────
# A module whose whole test set is skipped (or errors at setup) reports "N
# skipped" green-style in the summary but contributes zero coverage.  That is
# an unexplained pass — a coverage defect.  The evaluator is in all_skip_gate
# (pure function, unit-tested by test_all_skipped_module_gate.py).  The hooks
# below wire it into the live session's report stream.
#
# Empirically confirmed (see all_skip_gate.py docstrings + the /tmp/xdist_probe*
# experiments): pytest_runtest_logreport fires in the main/controller process
# even under -n N (xdist), so the module-level global below accumulates the full
# suite's reports and can be read inside pytest_terminal_summary.
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import all_skip_gate  # noqa: E402  (sibling module in tests/)

# module-nodeid -> list of (when, outcome) reports seen for tests in it
_all_skip_reports: dict = {}


def pytest_runtest_logreport(report):
    key = report.nodeid.split("::", 1)[0]
    _all_skip_reports.setdefault(key, []).append((report.when, report.outcome))


def _render_gate_message(terminalreporter):
    _ok, offenders = all_skip_gate.evaluate(_all_skip_reports)
    if not offenders:
        return
    terminalreporter.write("")
    terminalreporter.write("═" * 64)
    terminalreporter.write("  All-skipped test module gate  (BuboTheWise/MemChorus#183)")
    terminalreporter.write("═" * 64)
    terminalreporter.write("")
    for module, evidence in offenders:
        terminalreporter.write(f"  {module}")
        terminalreporter.write(f"      {evidence}")
    terminalreporter.write("")
    terminalreporter.write(
        "  FAIL: every test in the module(s) above was skipped or errored "
        "before a body ran."
    )
    terminalreporter.write(
        "  A green module with zero executed tests is an unexplained pass — "
        "not a pass.  Re-point the tests at the live code path, delete the "
        "dead module, or keep one genuinely unit-level test running so the "
        "module is no longer 100% skipped in a bare CI environment."
    )
    terminalreporter.write("")


def pytest_sessionfinish(session, exitstatus):
    ok, offenders = all_skip_gate.evaluate(_all_skip_reports)
    # A green module with zero executed tests is a coverage defect. Escalate
    # the exit code ONLY when the suite is otherwise clean — a hard test failure
    # (exit 1) is a stronger signal than a coverage gap (usage error) and should
    # not be masked by it.
    if offenders and session.exitstatus == 0:
        session.exitstatus = pytest.ExitCode.USAGE_ERROR


def pytest_terminal_summary(terminalreporter, exitstatus):
    _render_gate_message(terminalreporter)


# Counter for batched gc - only collect every N tests to reduce overhead
_gc_counter = [0]
_GC_BATCH_INTERVAL = 50  # Only do expensive gc.collect every 50 tests

@pytest.fixture(autouse=True, scope="module")
def _cleanup_asyncio_between_modules():
    """Cleanup asyncio state when switching between test modules."""
    _asyncio_cleanup()
    yield
    _asyncio_cleanup()
    gc.collect()


@pytest.fixture(autouse=True)
def _teardown_sweep_coroutines(request):
    """Install coro-lifecycle suppressor and teardown after each test."""
    hook = _install_unraisable_suppressor(request.node.name)
    yield
    _restore_unraisable_hook(hook)
    _close_all_coros()
    # Batch gc.collect instead of every single test - reduces overhead ~2s for 1249 tests
    _gc_counter[0] += 1
    if _gc_counter[0] % _GC_BATCH_INTERVAL == 0:
        gc.collect()


_KNOWN_LEAK_PATTERNS = [
    "_call_tool_async",
    "connect.<locals>._do_init",
    "wait_for",
    "broken",
]

# ── Unraisable Exception Hook Suppression ──────────────────────────────

_original_unraisable_hook = None


def _install_unraisable_suppressor(test_id=None):
    """Replace sys.unraisable hook so coro-lifecycle warnings from known leaks are dropped."""
    global _original_unraisable_hook
    _original_unraisable_hook = sys.unraisablehook

    def _suppressed_hook(exc, value, tb):
        if not isinstance(value, RuntimeError):
            _original_unraisable_hook(exc, value, tb)
            return
        msg = str(value).lower()
        if "coroutine" not in msg:
            _original_unraisable_hook(exc, value, tb)
            return
        # Suppress only the coroutines we know are mock artifacts
        for needle in _KNOWN_LEAK_PATTERNS:
            if needle.lower() in msg:
                return  # drop silently
        # Let unraisables through
        _original_unraisable_hook(exc, value, tb)

    sys.unraisablehook = _suppressed_hook


def _restore_unraisable_hook(_):
    """Restore the original unraisable hook."""
    global _original_unraisable_hook
    if _original_unraisable_hook is not None:
        sys.unraisablehook = _original_unraisable_hook
        _original_unraisable_hook = None


def safe_side_effect(exc_factory):
    """Side effect wrapper that aggressively closes ALL leaked coroutines before raising.

    When tests mock _run_async, the coroutine arg (wait_for(inner_coro)) is passed
    but never awaited because we raise in the side_effect handler. That leaves both
    the outer wait_for AND inner targets (_call_tool_async or _do_init) unreachable
    when their last reference disappears - Python's GC will finalizer them and emit
    RuntimeWarning.

    This wrapper closes args[0] AND runs gc.collect() + sweeps all coroutines by name
    BEFORE raising, ensuring everything is .close()d while references still exist.

    Usage: side_effect=safe_side_effect(lambda *a, **k: ExceptionGroup(...))
    """
    def wrapper(*args, **kwargs):
        # Close the primary coroutine argument (wait_for wrapper)
        if args:
            first = args[0]
            if _inspect.iscoroutine(first) or isinstance(first, _types.CoroutineType):
                try:
                    first.close()
                except RuntimeError:
                    pass  # already closed or awaited

        # Close inner coroutines (e.g. _do_init nested inside wait_for) while they're
        # still alive in gc.get_objects() — if we gc.collect() first, Python would
        # finalize them as garbage and emit RuntimeWarning before this runs.
        _close_all_coros_by_name(_KNOWN_LEAK_PATTERNS)
        gc.collect()
        raise exc_factory(*args, **kwargs)
    return wrapper


def safe_return_value(value):
    """Side effect that closes coro args before returning *value* instead of raising.

    When mocking _run_async or asyncio.run with a non-exception (e.g., None to simulate
    graceful failure), the coroutine argument still exists and needs draining - otherwise
    it becomes unreachable after mock teardown and emits RuntimeWarning on GC finalization.

    Usage: side_effect=safe_return_value(None)  # instead of return_value=None
    """
    def wrapper(*args, **kwargs):
        if args:
            first = args[0]
            if _inspect.iscoroutine(first) or isinstance(first, _types.CoroutineType):
                try:
                    first.close()
                except RuntimeError:
                    pass  # already closed or awaited

        # Close inner coroutines (e.g. _do_init nested inside wait_for) while they're
        # still alive in gc.get_objects() — if we gc.collect() first, Python would
        # finalize them as garbage and emit RuntimeWarning before this runs.
        _close_all_coros_by_name(_KNOWN_LEAK_PATTERNS)
        gc.collect()
        return value
    return wrapper


def _close_all_coros_by_name(names):
    """Find and close coroutine objects in GC whose __qualname__ matches *names*."""
    seen = set()
    for obj in gc.get_objects():
        if not isinstance(obj, _types.CoroutineType):
            continue
        qn = getattr(obj, '__qualname__', '')
        fn = getattr(getattr(obj, 'cr_code', None), '__qualname__', '') if hasattr(obj, 'cr_code') else ''
        matched = any(needle in qn or needle in fn for needle in names)
        if matched and obj not in seen:
            try:
                obj.close()
                seen.add(obj)
            except RuntimeError:
                pass  # already closed or awaited


def _close_all_coros():
    """Close ALL coroutine objects currently tracked by GC."""
    seen = set()
    for obj in gc.get_objects():
        if isinstance(obj, _types.CoroutineType) and obj not in seen:
            try:
                obj.close()
                seen.add(obj)
            except (RuntimeError, ValueError):
                pass  # already closed, awaited, or executing


def _asyncio_cleanup():
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        return
    if loop.is_closed():
        return
    tasks = asyncio.all_tasks(loop) if hasattr(asyncio, 'all_tasks') else []
    cancellable = [t for t in tasks if not t.done()]
    for task in cancellable:
        task.cancel()
    if cancellable:
        gather_fut = asyncio.gather(*cancellable, return_exceptions=True)
        try:
            loop.run_until_complete(gather_fut)
        except RuntimeError:
            pass
