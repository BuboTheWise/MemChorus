"""Tests for memchorus.auto_init — config generation + file writing."""

from __future__ import annotations

import os
import tempfile
import textwrap
from pathlib import Path

import pytest
import yaml

from memchorus.auto_init import (
    _build_wing_map,
    generate_config,
    write_config,
    enable_plugin,
    STANDARD_CATEGORIES,
    ensure_complete_wing_map,
    heal_profile_wing_map,
    wing_map_missing_standard,
)


# ---------------------------------------------------------------------------
# Wing map tests
# ---------------------------------------------------------------------------

class TestBuildWingMap:
    def test_default_profile_unprefixed(self):
        wmap = _build_wing_map("default")
        assert "DECISION" in wmap
        assert "LEARNING" in wmap
        # No profile prefix on keys
        for key in wmap:
            assert not key.startswith("_"), f"Unexpected prefix on {key}"

    def test_custom_profile_prefixed(self):
        wmap = _build_wing_map("test_executor")
        assert "test_executor_DECISION" in wmap
        assert "test_executor_LEARNING" in wmap
        for key in wmap:
            assert key.startswith("test_executor_"), f"Missing prefix on {key}"

    def test_rooms_are_defensive_copies(self):
        wmap = _build_wing_map("x")
        original_len = len(wmap["x_DECISION"])
        wmap["x_DECISION"].append("mutated")
        # Second call should be unaffected (template never modified)
        w2 = _build_wing_map("x")
        assert len(w2["x_DECISION"]) == original_len


# ---------------------------------------------------------------------------
# Issue #355 — wing_map completeness (MISTAKE / RESULT wings on every profile)
# ---------------------------------------------------------------------------

class TestIssue355WingCompleteness:
    """The issue-#355 contract: no profile's wing_map may omit MISTAKE/RESULT.

    Every profile config on the box already carries both wings (they were
    regenerated after the issue was filed), so these tests pin the *guarantee*
    that prevents the regression: the generator is always complete, a partial
    map is detectable as incomplete, the guard heals it, and the config heal
    tool applies the fix in place — while preserving custom wings.
    """

    @pytest.mark.parametrize(
        "profile",
        ["default", "cthugha", "cthugtha", "glaux", "nyarlathotep", "bubo", "grok"],
    )
    def test_generated_wing_map_is_always_complete(self, profile):
        """AC: all profile wing_maps include MISTAKE and RESULT wings."""
        wmap = _build_wing_map(profile)
        assert wing_map_missing_standard(wmap, profile) == []
        # And the two wings the issue names are present under the right prefix.
        prefix = "" if profile == "default" else f"{profile}_"
        assert f"{prefix}MISTAKE" in wmap
        assert f"{prefix}RESULT" in wmap

    def test_standard_categories_contract(self):
        """The completeness contract is exactly the four standard categories."""
        assert STANDARD_CATEGORIES == ("DECISION", "LEARNING", "MISTAKE", "RESULT")
        # The default-profile generator emits every one of them un-prefixed.
        wmap = _build_wing_map("default")
        for cat in STANDARD_CATEGORIES:
            assert cat in wmap

    def test_audit_reports_missing_mistake_and_result(self):
        """A map that omits MISTAKE/RESULT is flagged as incomplete."""
        partial = {
            "cthugha_DECISION": ["design"],
            "cthugha_LEARNING": ["patterns"],
        }
        assert wing_map_missing_standard(partial, "cthugha") == ["MISTAKE", "RESULT"]

    def test_audit_on_empty_map_reports_all_standard(self):
        assert wing_map_missing_standard({}, "default") == list(STANDARD_CATEGORIES)
        assert wing_map_missing_standard(None, "default") == list(STANDARD_CATEGORIES)

    def test_audit_accepts_profile_prefixed_keys(self):
        """Completeness is recognised whether keys are bare or profile-prefixed."""
        complete = {
            "glaux_DECISION": ["d"],
            "glaux_LEARNING": ["l"],
            "glaux_MISTAKE": ["m"],
            "glaux_RESULT": ["r"],
        }
        assert wing_map_missing_standard(complete, "glaux") == []

    def test_guard_adds_missing_and_preserves_custom(self):
        """The guard fills MISTAKE/RESULT without clobbering a custom wing."""
        partial = {
            "cthugha_DECISION": ["my_custom_room"],
            "cthugha_LEARNING": ["patterns"],
            "cthugha_CUSTOM": ["extra"],
        }
        healed = ensure_complete_wing_map(partial, "cthugha")
        assert wing_map_missing_standard(healed, "cthugha") == []
        assert healed["cthugha_MISTAKE"], "MISTAKE wing must be added"
        assert healed["cthugha_RESULT"], "RESULT wing must be added"
        # Existing entries survive the merge (custom + overrides intact).
        assert healed["cthugha_DECISION"] == ["my_custom_room"]
        assert healed["cthugha_CUSTOM"] == ["extra"]

    def test_guard_is_idempotent(self):
        partial = {"cthugha_DECISION": ["design"]}
        once = ensure_complete_wing_map(partial, "cthugha")
        twice = ensure_complete_wing_map(once, "cthugha")
        assert set(once.keys()) == set(twice.keys())
        assert wing_map_missing_standard(twice, "cthugha") == []

    def test_heal_patches_incomplete_config_in_place(self, tmp_path):
        """AC: heal tool adds MISTAKE/RESULT to an incomplete config, in place."""
        pdir = tmp_path / "profiles" / "cthugha"
        pdir.mkdir(parents=True)
        cfg = {
            "profile_name": "cthugha",
            "mempalace_config": {
                "data_dir": str(tmp_path / "palace"),
                "mempalace_routing": {
                    "source": "chroma",
                    "wing_map": {
                        "cthugha_DECISION": ["design"],
                        "cthugha_LEARNING": ["patterns"],
                    },
                },
            },
        }
        cf = pdir / "memchorus.yaml"
        cf.write_text(yaml.safe_dump(cfg, sort_keys=False))

        report = heal_profile_wing_map(str(cf))
        assert report["changed"] is True
        assert report["missing"] == ["MISTAKE", "RESULT"]
        assert report["profile"] == "cthugha"

        routing = yaml.safe_load(cf.read_text())["mempalace_config"]["mempalace_routing"]
        wm = routing["wing_map"]
        assert "cthugha_MISTAKE" in wm
        assert "cthugha_RESULT" in wm
        # Custom + routing marker survive the rewrite.
        assert wm["cthugha_DECISION"] == ["design"]
        assert routing["source"] == "chroma"
        # And the healed config now reads back as complete.
        assert wing_map_missing_standard(wm, "cthugha") == []

    def test_heal_is_noop_when_complete(self, tmp_path):
        """A complete config is left byte-for-byte untouched."""
        pdir = tmp_path / "profiles" / "glaux"
        pdir.mkdir(parents=True)
        cfg = {
            "profile_name": "glaux",
            "mempalace_config": {
                "data_dir": str(tmp_path / "palace"),
                "mempalace_routing": {
                    "source": "chroma",
                    "wing_map": _build_wing_map("glaux"),
                },
            },
        }
        cf = pdir / "memchorus.yaml"
        before = cf.write_text(yaml.safe_dump(cfg, sort_keys=False))
        text_before = cf.read_text()

        report = heal_profile_wing_map(str(cf))
        assert report["changed"] is False
        assert report["missing"] == []
        assert cf.read_text() == text_before

    def test_heal_creates_routing_section_when_absent(self, tmp_path):
        """A config with no routing section gets a complete wing_map added."""
        pdir = tmp_path / "profiles" / "nyarlathotep"
        pdir.mkdir(parents=True)
        cfg = {
            "profile_name": "nyarlathotep",
            "mempalace_config": {"data_dir": str(tmp_path / "palace")},
        }
        cf = pdir / "memchorus.yaml"
        cf.write_text(yaml.safe_dump(cfg, sort_keys=False))

        report = heal_profile_wing_map(str(cf))
        assert report["changed"] is True
        assert set(report["missing"]) == set(STANDARD_CATEGORIES)

        routing = yaml.safe_load(cf.read_text())["mempalace_config"]["mempalace_routing"]
        wm = routing["wing_map"]
        assert wing_map_missing_standard(wm, "nyarlathotep") == []
        assert "nyarlathotep_MISTAKE" in wm and "nyarlathotep_RESULT" in wm

    def test_heal_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            heal_profile_wing_map(str(tmp_path / "does-not-exist" / "memchorus.yaml"))


# ---------------------------------------------------------------------------
# YAML generation tests
# ---------------------------------------------------------------------------

class TestGenerateConfig:
    def test_returns_yaml_string(self):
        txt = generate_config(profile="test_agent")
        assert isinstance(txt, str)
        assert "skip_mcp" in txt  # core field present

    def test_default_profile_omits_profile_name_key(self):
        txt = generate_config(profile="default")
        assert "profile_name:" not in txt

    def test_custom_profile_includes_profile_name(self):
        txt = generate_config(profile="test_executor")
        assert "profile_name: test_executor" in txt

    def test_data_dir_embedded_when_supplied(self):
        custom = "/opt/mem palace/data"
        txt = generate_config(profile="p", data_dir=custom)
        # YAML dumps paths literally
        assert custom.replace("/", "/") in txt  # identity check

    def test_skip_mcp_is_false_by_default(self):
        txt = generate_config()
        assert "skip_mcp: false" in txt

    def test_has_mempalace_and_heredefault_sections(self):
        txt = generate_config(profile="a")
        assert "mempalace_config:" in txt
        assert "hermes_default_config:" in txt


# ---------------------------------------------------------------------------
# File writer tests (idempotency + atomic rename)
# ---------------------------------------------------------------------------

class TestWriteConfig:
    def test_creates_file_in_new_dir(self, tmp_path):
        """Even when the parent doesn't exist yet."""
        dest = str(tmp_path / "new_pro" / "memchorus.yaml")
        # Monkey-patch home temporarily via env trick is overkill — just
        # use the generate_config path directly on a custom profile.
        import memchorus.auto_init as ai

        orig_resolver = ai._resolve_config_path

        def fake_resolver(_p):
            return Path(dest)

        ai._resolve_config_path = fake_resolver  # type: ignore

        try:
            ai.write_config(profile="new_pro")
            assert Path(dest).exists()
        finally:
            ai._resolve_config_path = orig_resolver  # restore

    def test_idempotent_on_second_call(self, tmp_path, capsys):
        dest = str(tmp_path / "idem.yaml")
        import memchorus.auto_init as ai

        orig_resolver = ai._resolve_config_path
        ai._resolve_config_path = lambda _p: Path(dest)  # type: ignore

        try:
            ai.write_config(profile="idem_test")  # first — creates file
            captured_first = capsys.readouterr()

            ai.write_config(profile="idem_test")  # second — same profile = same content
            captured_second = capsys.readouterr()

            assert "[skip]" in captured_second.out, "Second write should skip"
        finally:
            ai._resolve_config_path = orig_resolver


# ---------------------------------------------------------------------------
# Plugin-enablement tests
# ---------------------------------------------------------------------------

class TestEnablePlugin:
    def _write_fake_cfg(self, content, tmp_dir):
        """Helper: write a config.yaml under tmp_dir."""
        cfg = Path(str(tmp_dir)) / "config.yaml"
        cfg.write_text(content)
        return cfg

    def test_adds_memchorus_when_absent(self, tmp_path, capsys):
        import memchorus.auto_init as ai  # noqa: F811
        fake_cfg = self._write_fake_cfg("plugins:\n  enabled: [existing]\n",
                                       tmp_path)

        orig_res = ai._resolve_hermes_config
        ai._resolve_hermes_config = lambda _p: fake_cfg  # type: ignore

        try:
            result = ai.enable_plugin(profile="default")
            assert result is True
            updated = fake_cfg.read_text()
            assert "memchorus" in updated
        finally:
            ai._resolve_hermes_config = orig_res

    def test_overwrites_existing_config_without_error(self, tmp_path, monkeypatch, capsys):
        """Regression (GH-146): ``enable_plugin`` must overwrite a pre-existing
        ``config.yaml`` rather than hit ``FileExistsError [WinError 183]``.

        On Windows, ``Path.rename(src, dst)`` over an *existing* target raises
        ``FileExistsError [WinError 183]``; ``os.replace`` overwrites it instead.
        The plugin-enablement path (``enable_plugin``) *always* renames into an
        already-existing file — the config file is a precondition (``enable_plugin``
        returns early if it is absent) — so every successful call walks this line.
        On POSIX the old code masked the bug (``rename`` over existing works
        silently); on Windows it ``SystemExit(1)``.

        To make this a *real* regression test on the Linux CI box (where a bare
        rename-over-existing would also succeed), we reproduce the WinError 183
        behaviour directly by patching ``pathlib.Path.rename`` to raise
        ``FileExistsError`` when the destination already exists — which is exactly
        what Windows does. The fix uses ``os.replace`` (the C-level API, NOT the
        ``Path.rename`` wrapper), which the patch does not affect, so the old
        code fails this test and the new code passes on every platform.
        """
        import memchorus.auto_init as ai  # noqa: F811

        existing = ("agents:\n"
                    "  max_context: 8\n"
                    "plugins:\n"
                    "  enabled: [existing_a, existing_b]\n")
        fake_cfg = self._write_fake_cfg(existing, tmp_path)

        # Reproduce WinError 183: Path.rename over an existing target raises.
        def win_error_rename(self, target):
            if Path(target).exists():
                raise FileExistsError(
                    183,
                    "The process cannot access the file because it is being "
                    "used by another process.",
                )
            return orig_rename(self, target)

        orig_rename = Path.rename
        monkeypatch.setattr(Path, "rename", win_error_rename)

        orig_res = ai._resolve_hermes_config
        ai._resolve_hermes_config = lambda _p: fake_cfg  # type: ignore

        try:
            # Old (Path.rename) would raise SystemExit here under the simulated
            # WinError 183; the portable os.replace path must succeed.
            result = ai.enable_plugin(profile="default")
            assert result is True, "enable_plugin must overwrite, not raise"
            updated = fake_cfg.read_text()
            # Overwrite in place: memchorus added AND prior entries preserved.
            assert "memchorus" in updated
            assert "existing_a" in updated
            assert "existing_b" in updated
        finally:
            ai._resolve_hermes_config = orig_res  # restore

    def test_noop_when_already_enabled(self, tmp_path, capsys):
        import memchorus.auto_init as ai  # noqa: F811
        fake_cfg = self._write_fake_cfg("plugins:\n  enabled: [memchorus]\n", tmp_path)

        orig_res = ai._resolve_hermes_config
        ai._resolve_hermes_config = lambda _p: fake_cfg  # type: ignore

        try:
            result = ai.enable_plugin(profile="default")
            assert result is False, "Should return False when already present"
        finally:
            ai._resolve_hermes_config = orig_res

    def test_returns_false_when_config_missing(self, tmp_path, capsys):
        import memchorus.auto_init as ai  # noqa: F811
        fake_cfg = tmp_path / "nonexistent.yaml"

        orig_res = ai._resolve_hermes_config
        ai._resolve_hermes_config = lambda _p: fake_cfg  # type: ignore

        try:
            result = ai.enable_plugin(profile="default")
            assert result is False, "Missing config => graceful no-op"
        finally:
            ai._resolve_hermes_config = orig_res


# ---------------------------------------------------------------------------
# GH-#335 — plugins.enabled validation (boolean / number / None entries)
# ---------------------------------------------------------------------------


class TestValidateEnabledEntries:
    """validate_enabled_entries splits a raw list into valid names and the
    entries that are not (bare booleans, numbers, None, empty strings)."""

    def test_rejects_yaml_boolean_true(self):
        from memchorus.auto_init import validate_enabled_entries
        valid, invalid = validate_enabled_entries([True, "memchorus"])
        assert valid == ["memchorus"]
        assert invalid == [True]

    def test_rejects_yaml_boolean_false(self):
        from memchorus.auto_init import validate_enabled_entries
        valid, invalid = validate_enabled_entries([False])
        assert valid == []
        assert invalid == [False]

    def test_rejects_numbers(self):
        from memchorus.auto_init import validate_enabled_entries
        valid, invalid = validate_enabled_entries([42, 3.14, "mempalace-mcp"])
        assert valid == ["mempalace-mcp"]
        assert invalid == [42, 3.14]

    def test_rejects_none(self):
        from memchorus.auto_init import validate_enabled_entries
        valid, invalid = validate_enabled_entries([None, "memchorus"])
        assert valid == ["memchorus"]
        assert invalid == [None]

    def test_rejects_nested_collections(self):
        from memchorus.auto_init import validate_enabled_entries
        valid, invalid = validate_enabled_entries([["a", "b"], {"k": "v"}, "ok"])
        assert valid == ["ok"]
        assert invalid == [["a", "b"], {"k": "v"}]

    def test_rejects_empty_and_whitespace_strings(self):
        from memchorus.auto_init import validate_enabled_entries
        valid, invalid = validate_enabled_entries(["", "   ", "memchorus"])
        assert valid == ["memchorus"]
        assert invalid == ["", "   "]

    def test_accepts_valid_plugin_names(self):
        from memchorus.auto_init import validate_enabled_entries
        valid, invalid = validate_enabled_entries(
            ["memchorus", "mempalace-mcp", "my_plugin", "v2"]
        )
        assert valid == ["memchorus", "mempalace-mcp", "my_plugin", "v2"]
        assert invalid == []

    def test_strips_whitespace_from_valid_names(self):
        from memchorus.auto_init import validate_enabled_entries
        valid, invalid = validate_enabled_entries(["  memchorus  "])
        assert valid == ["memchorus"]
        assert invalid == []

    def test_rejects_name_starting_with_digit(self):
        from memchorus.auto_init import validate_enabled_entries
        valid, invalid = validate_enabled_entries(["2fast", "9lives"])
        assert valid == []
        assert invalid == ["2fast", "9lives"]

    def test_handles_none_and_empty_input(self):
        from memchorus.auto_init import validate_enabled_entries
        assert validate_enabled_entries(None) == ([], [])
        assert validate_enabled_entries([]) == ([], [])

    def test_true_is_not_accepted_as_a_string_name(self):
        # The core of GH-#335: the YAML boolean `true` must not be treated as
        # the string "true", and the boolean-like *strings* "true"/"false" are
        # rejected too (a plugin literally named that is the bug, not a name).
        from memchorus.auto_init import validate_enabled_entries
        valid, invalid = validate_enabled_entries(["true", "false", "True", True])
        assert valid == []
        # All four offenders must be preserved in order in `invalid`.
        assert "true" in invalid
        assert "false" in invalid
        assert "True" in invalid
        assert True in invalid

    def test_boolean_like_strings_rejected_case_insensitive(self):
        from memchorus.auto_init import validate_enabled_entries
        valid, invalid = validate_enabled_entries(
            ["TRUE", "False", "memchorus"]
        )
        assert valid == ["memchorus"]
        assert "TRUE" in invalid
        assert "False" in invalid


class TestCoerceEnabledList:
    """_coerce_enabled_list normalises the three shapes the config can take."""

    def test_none_becomes_empty_list(self):
        from memchorus.auto_init import _coerce_enabled_list
        assert _coerce_enabled_list(None) == []

    def test_list_is_preserved(self):
        from memchorus.auto_init import _coerce_enabled_list
        assert _coerce_enabled_list(["a", "b"]) == ["a", "b"]

    def test_tuple_is_preserved(self):
        from memchorus.auto_init import _coerce_enabled_list
        assert _coerce_enabled_list(("a",)) == ["a"]

    def test_bare_scalar_is_wrapped(self):
        from memchorus.auto_init import _coerce_enabled_list
        assert _coerce_enabled_list(True) == [True]
        assert _coerce_enabled_list("memchorus") == ["memchorus"]
        assert _coerce_enabled_list(42) == [42]


class TestEnablePluginValidation335:
    """GH-#335: enable_plugin rejects / drops non-name entries and normalises
    bare booleans instead of leaving them as phantom plugin names."""

    def _write_fake_cfg(self, text, tmp_path):
        fake_cfg = tmp_path / "config.yaml"
        fake_cfg.write_text(text)
        return fake_cfg

    def _patch(self, fake_cfg):
        import memchorus.auto_init as ai
        orig_res = ai._resolve_hermes_config
        ai._resolve_hermes_config = lambda _p: fake_cfg  # type: ignore
        return orig_res

    def test_drops_true_keeps_memchorus(self, tmp_path, capsys):
        import memchorus.auto_init as ai
        fake_cfg = self._write_fake_cfg(
            "plugins:\n  enabled: [true, memchorus]\n", tmp_path
        )
        orig_res = self._patch(fake_cfg)
        try:
            result = ai.enable_plugin(profile="default")
            import yaml
            data = yaml.safe_load(fake_cfg.read_text())
            enabled = data["plugins"]["enabled"]
            assert result is True
            assert enabled == ["memchorus"], f"got {enabled!r}"
            assert True not in enabled and "true" not in enabled
            # A warning should have been emitted on stderr.
            err = capsys.readouterr().err
            assert "rejecting" in err and "True" in err
        finally:
            ai._resolve_hermes_config = orig_res

    def test_block_list_true_not_corrupted(self, tmp_path):
        # The old line-based parser orphaned block-list items and produced
        # invalid YAML.  It must now normalise cleanly.
        import memchorus.auto_init as ai
        fake_cfg = self._write_fake_cfg(
            "plugins:\n  enabled:\n    - true\n    - memchorus\n", tmp_path
        )
        orig_res = self._patch(fake_cfg)
        try:
            result = ai.enable_plugin(profile="default")
            import yaml
            data = yaml.safe_load(fake_cfg.read_text())  # must parse
            assert data["plugins"]["enabled"] == ["memchorus"]
            assert result is True
        finally:
            ai._resolve_hermes_config = orig_res

    def test_bare_boolean_true_normalised(self, tmp_path):
        import memchorus.auto_init as ai
        fake_cfg = self._write_fake_cfg("plugins:\n  enabled: true\n", tmp_path)
        orig_res = self._patch(fake_cfg)
        try:
            result = ai.enable_plugin(profile="default")
            import yaml
            data = yaml.safe_load(fake_cfg.read_text())
            assert data["plugins"]["enabled"] == ["memchorus"]
            assert result is True
        finally:
            ai._resolve_hermes_config = orig_res

    def test_bare_boolean_false_normalised(self, tmp_path):
        import memchorus.auto_init as ai
        fake_cfg = self._write_fake_cfg("plugins:\n  enabled: false\n", tmp_path)
        orig_res = self._patch(fake_cfg)
        try:
            result = ai.enable_plugin(profile="default")
            import yaml
            data = yaml.safe_load(fake_cfg.read_text())
            assert data["plugins"]["enabled"] == ["memchorus"]
            assert result is True
        finally:
            ai._resolve_hermes_config = orig_res

    def test_mixed_null_number_string_cleaned(self, tmp_path):
        import memchorus.auto_init as ai
        fake_cfg = self._write_fake_cfg(
            "plugins:\n  enabled: [null, 42, memchorus, other-plug]\n", tmp_path
        )
        orig_res = self._patch(fake_cfg)
        try:
            result = ai.enable_plugin(profile="default")
            import yaml
            data = yaml.safe_load(fake_cfg.read_text())
            assert data["plugins"]["enabled"] == ["memchorus", "other-plug"]
            assert result is True
        finally:
            ai._resolve_hermes_config = orig_res

    def test_noop_when_memchorus_present_and_clean(self, tmp_path, capsys):
        import memchorus.auto_init as ai
        fake_cfg = self._write_fake_cfg(
            "plugins:\n  enabled: [memchorus, other-plug]\n", tmp_path
        )
        orig_res = self._patch(fake_cfg)
        before = fake_cfg.read_text()
        try:
            result = ai.enable_plugin(profile="default")
            assert result is False, "clean + already present => no-op"
            # File must be left untouched (idempotent).
            assert fake_cfg.read_text() == before
        finally:
            ai._resolve_hermes_config = orig_res

    def test_repairs_dirty_list_even_when_memchorus_present(self, tmp_path):
        # memchorus is present but a `true` entry lingers — the list is dirty,
        # so enable_plugin must clean it and report a change.
        import memchorus.auto_init as ai
        fake_cfg = self._write_fake_cfg(
            "plugins:\n  enabled: [memchorus, true]\n", tmp_path
        )
        orig_res = self._patch(fake_cfg)
        try:
            result = ai.enable_plugin(profile="default")
            import yaml
            data = yaml.safe_load(fake_cfg.read_text())
            assert data["plugins"]["enabled"] == ["memchorus"]
            assert result is True
        finally:
            ai._resolve_hermes_config = orig_res


# ---------------------------------------------------------------------------
# Issue #352 — per-profile palace isolation at init time
# ---------------------------------------------------------------------------

class TestIssue352ProfileScopedShell:
    """A bare ``memchorus-init`` inside a profile-scoped shell
    (``$HERMES_HOME=.../profiles/<name>`` with ``$HERMES_PROFILE`` unset —
    the standard agent-terminal layout) must resolve to *that* profile and
    must not point it at the default profile's shared global palace."""

    @staticmethod
    def _setup_profile_home(tmp_path, name):
        base = tmp_path / "home"
        (base / "profiles" / name).mkdir(parents=True)
        return base

    @staticmethod
    def _clear_profile_env(monkeypatch):
        monkeypatch.delenv("HERMES_KANBAN_PROFILE", raising=False)
        monkeypatch.delenv("HERMES_PROFILE", raising=False)

    def test_generate_config_resolves_active_profile(self, tmp_path, monkeypatch):
        base = self._setup_profile_home(tmp_path, "alpha")
        monkeypatch.setenv("HERMES_HOME", str(base / "profiles" / "alpha"))
        self._clear_profile_env(monkeypatch)
        txt = generate_config()
        leaf = str(base / "profiles" / "alpha" / ".mempalace" / "palace")
        assert f"data_dir: {leaf}" in txt
        assert "profile_name: alpha" in txt

    def test_write_config_lands_in_active_profile_home(self, tmp_path, monkeypatch):
        base = self._setup_profile_home(tmp_path, "alpha")
        monkeypatch.setenv("HERMES_HOME", str(base / "profiles" / "alpha"))
        self._clear_profile_env(monkeypatch)
        dst = write_config()
        assert dst == base / "profiles" / "alpha" / "memchorus.yaml"
        txt = dst.read_text()
        leaf = str(base / "profiles" / "alpha" / ".mempalace" / "palace")
        assert f"data_dir: {leaf}" in txt
        shared = str(base / ".mempalace" / "palace")
        assert f"data_dir: {shared}" not in txt

    def test_kanban_profile_env_wins_over_hermes_home(self, tmp_path, monkeypatch):
        base = self._setup_profile_home(tmp_path, "alpha")
        (base / "profiles" / "beta").mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(base / "profiles" / "alpha"))
        monkeypatch.setenv("HERMES_KANBAN_PROFILE", "beta")
        monkeypatch.delenv("HERMES_PROFILE", raising=False)
        txt = generate_config()
        assert "profile_name: beta" in txt
        leaf = str(base / "profiles" / "beta" / ".mempalace" / "palace")
        assert f"data_dir: {leaf}" in txt

    def test_explicit_profile_wins_over_env(self, tmp_path, monkeypatch):
        base = self._setup_profile_home(tmp_path, "alpha")
        (base / "profiles" / "gamma").mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(base / "profiles" / "alpha"))
        monkeypatch.setenv("HERMES_KANBAN_PROFILE", "beta")
        monkeypatch.delenv("HERMES_PROFILE", raising=False)
        txt = generate_config(profile="gamma")
        assert "profile_name: gamma" in txt
        leaf = str(base / "profiles" / "gamma" / ".mempalace" / "palace")
        assert f"data_dir: {leaf}" in txt

    def test_base_shell_still_resolves_default(self, tmp_path, monkeypatch):
        base = tmp_path / "home"
        base.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(base))
        self._clear_profile_env(monkeypatch)
        txt = generate_config()
        leaf = str(base / ".mempalace" / "palace")
        assert f"data_dir: {leaf}" in txt
        assert "profile_name:" not in txt

    def test_named_profile_pointing_at_shared_palace_warns(
            self, tmp_path, monkeypatch, capsys):
        # Deliberate override onto the default profile's canonical leaf —
        # allowed, but must surface the cross-profile collision (issue #352).
        base = self._setup_profile_home(tmp_path, "alpha")
        monkeypatch.setenv("HERMES_HOME", str(base))
        self._clear_profile_env(monkeypatch)
        shared = str(base / ".mempalace" / "palace")
        write_config(profile="alpha", data_dir=shared)
        err = capsys.readouterr().err
        assert "issue #352" in err
        assert "cross-profile collision" in err


# ---------------------------------------------------------------------------
# Issue #359 — legacy shared-global palace roots caught at init time
# ---------------------------------------------------------------------------

class TestIssue359SharedGlobalPalace:
    """A profile whose ``data_dir`` resolves to one of the *legacy global*
    shared palace roots (``~/.config/mempalace/palace`` or
    ``~/.mempalace/palace`` — shared across every profile, pre-dating
    per-profile isolation) must surface a warning at init.  The issue #352
    check only catches the default profile's canonical leaf; these two older
    roots are the second shared location #359 adds a guard for.

    The guard's legacy roots are monkeypatched (via
    ``_legacy_global_palace_roots``) to point at a tmp fake home, so the test
    is independent of how ``Path.home()`` resolves on the host (Windows reads
    ``%USERPROFILE%``, not ``$HOME``).  ``$HERMES_HOME`` is set so the config
    write lands in a tmp profile tree instead of the real one.
    """

    @staticmethod
    def _env(monkeypatch, tmp_path, profile):
        home = tmp_path / "home"          # the fake home the legacy roots live under
        base = tmp_path / "base"          # drives HERMES_HOME → profile writes
        (home / ".mempalace").mkdir(parents=True)
        (base / "profiles" / profile).mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(base))
        monkeypatch.delenv("HERMES_KANBAN_PROFILE", raising=False)
        monkeypatch.delenv("HERMES_PROFILE", raising=False)
        # Point the guard's legacy roots straight at our fake home instead of
        # deriving them from Path.home() — on Windows that reads %USERPROFILE%,
        # not $HOME, so a $HOME-only patch would miss them.
        monkeypatch.setattr(
            "memchorus.auto_init._legacy_global_palace_roots",
            lambda: [
                home / ".config" / "mempalace" / "palace",
                home / ".mempalace" / "palace",
            ],
        )
        return home, base

    def test_named_profile_pointing_at_home_mempalace_root_warns(
            self, tmp_path, monkeypatch, capsys):
        home, _ = self._env(monkeypatch, tmp_path, "alpha")
        shared = str(home / ".mempalace" / "palace")
        write_config(profile="alpha", data_dir=shared)
        err = capsys.readouterr().err
        assert "issue #359" in err
        assert "shared global palace" in err
        # It must also name the offending profile.
        assert "'alpha'" in err

    def test_named_profile_pointing_at_config_mempalace_root_warns(
            self, tmp_path, monkeypatch, capsys):
        home, _ = self._env(monkeypatch, tmp_path, "alpha")
        shared = str(home / ".config" / "mempalace" / "palace")
        write_config(profile="alpha", data_dir=shared)
        err = capsys.readouterr().err
        assert "issue #359" in err
        assert str(shared) in err

    def test_default_profile_pointing_at_global_root_warns(
            self, tmp_path, monkeypatch, capsys):
        # The acceptance criterion is "no global/shared references" for
        # *every* profile — the guard fires even for "default", whose #352
        # check is intentionally skipped.
        home, _ = self._env(monkeypatch, tmp_path, "alpha")
        shared = str(home / ".mempalace" / "palace")
        write_config(profile="default", data_dir=shared)
        err = capsys.readouterr().err
        assert "issue #359" in err

    def test_per_profile_leaf_does_not_warn(self, tmp_path, monkeypatch, capsys):
        # A correctly isolated per-profile leaf must not trip either the
        # #352 or the #359 guard — no false positive.
        _, base = self._env(monkeypatch, tmp_path, "alpha")
        leaf = str(base / "profiles" / "alpha" / ".mempalace" / "palace")
        write_config(profile="alpha", data_dir=leaf)
        err = capsys.readouterr().err
        assert "issue #352" not in err
        assert "issue #359" not in err

    def test_explicit_profile_not_misattributed(
            self, tmp_path, monkeypatch, capsys):
        # The guard must not warn when the active profile *itself* is the
        # owner of the default profile's canonical leaf (the #352 "allowed"
        # case) — i.e. a default-profile write to the base leaf stays silent
        # under #359 because it is not one of the two legacy global roots.
        _, base = self._env(monkeypatch, tmp_path, "alpha")
        base_leaf = str(base / ".mempalace" / "palace")
        write_config(profile="default", data_dir=base_leaf)
        err = capsys.readouterr().err
        assert "issue #359" not in err
