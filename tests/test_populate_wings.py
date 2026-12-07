"""Issue #360 — wing-scoped collection population pipeline.

Covers the contract from the issue's acceptance criteria:

1. routing (``wing_target_collection``) is total and matches the writer's
   ``_DEFAULT_WING_MAP`` for every shape the fleet actually writes;
2. backfill moves primary-store drawers into their wing collections without
   duplication, including the split-brain (duplicate-name) palace case;
3. seeding fills still-empty collections deterministically and idempotently;
4. verification reports per-wing population and ``populate_profile`` folds
   that into the ``ok`` acceptance flag;
5. the steady-state save-path hook mirrors a confirmed save into the wing
   collection and never sinks the save on mirror failure.
"""
from __future__ import annotations

import sys
import types

import pytest

from memchorus import populate_wings as pw


# ---------------------------------------------------------------------------
# Fakes — duck-typed to the mempalace backend surface the pipeline uses
# ---------------------------------------------------------------------------

class FakeGetResult:
    def __init__(self, ids, documents, metadatas):
        self.ids = ids
        self.documents = documents
        self.metadatas = metadatas


class FakeCollection:
    def __init__(self, name: str):
        self.name = name
        self.rows: dict = {}  # id -> {"document": str, "metadata": dict}
        self.upserts: list = []

    def count(self) -> int:
        return len(self.rows)

    def get(self, **kwargs):
        items = list(self.rows.items())
        offset = int(kwargs.get("offset") or 0)
        limit = int(kwargs.get("limit") or 10)
        window = items[offset:offset + limit]
        ids = [k for k, _ in window]
        docs = [v["document"] for _, v in window]
        metas = [v["metadata"] for _, v in window]
        return FakeGetResult(ids, docs, metas)

    def upsert(self, *, documents, ids, metadatas=None, **kwargs):
        metas = metadatas or [{}] * len(ids)
        for i, rid in enumerate(ids):
            self.rows[str(rid)] = {
                "document": documents[i] if i < len(documents) else "",
                "metadata": dict(metas[i]) if i < len(metas) else {},
            }
        self.upserts.append((list(ids), list(documents)))


class FakeBackend:
    """get_collection / get_or_create_collection over an in-memory store.

    ``preloaded`` maps collection name -> rows ``[{"id","document","metadata"}]``
    to simulate an existing primary drawer store.
    """

    def __init__(self, preloaded: dict | None = None):
        self._cols: dict = {}
        self.calls: list = []
        for name, rows in (preloaded or {}).items():
            col = self._get(name)
            for row in rows:
                col.rows[str(row["id"])] = {"document": row.get("document", ""),
                                            "metadata": dict(row.get("metadata") or {})}

    def _get(self, name: str) -> FakeCollection:
        if name not in self._cols:
            self._cols[name] = FakeCollection(name)
        return self._cols[name]

    def get_collection(self, palace, name, *a, **k):
        self.calls.append(("get_collection", palace, name))
        return self._get(name)

    def get_or_create_collection(self, palace, name, *a, **k):
        self.calls.append(("get_or_create_collection", palace, name))
        return self._get(name)


def _drawer(id_, wing, doc="d", **meta):
    row = {"id": id_, "document": doc, "metadata": {"wing": wing}}
    row["metadata"].update(meta)
    return row


# ---------------------------------------------------------------------------
# 1. Routing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("wing, expected", [
    # canonical names (any case)
    ("memchorus_decisions", "memchorus_decisions"),
    ("MEMCHORUS_DECISIONS", "memchorus_decisions"),
    ("memchorus_learning", "memchorus_learning"),
    ("memchorus_general", "memchorus_general"),
    ("memchorus_workspace", "memchorus_workspace"),
    # bare significance categories — must match the writer's _DEFAULT_WING_MAP
    ("DECISION", "memchorus_decisions"),
    ("LEARNING", "memchorus_learning"),
    ("MISTAKE", "memchorus_learning"),
    ("RESULT", "memchorus_general"),
    ("WORKING_STATE", "memchorus_workspace"),
    ("working_state", "memchorus_workspace"),
    # GH-297 profile-prefixed keys (the shape cthugha/nyarlathotep actually write)
    ("cthugha_DECISION", "memchorus_decisions"),
    ("nyarlathotep_LEARNING", "memchorus_learning"),
    ("GLAUX_RESULT", "memchorus_general"),
    ("glaux_WORKING_STATE", "memchorus_workspace"),
    ("cthugha_MISTAKE", "memchorus_learning"),
    # legacy + unknown fall to the writer's DEFAULT target
    ("memchorus", "memchorus_general"),
    ("some_custom_wing", "memchorus_general"),
    (None, "memchorus_general"),
    ("", "memchorus_general"),
])
def test_wing_target_collection_routing(wing, expected):
    assert pw.wing_target_collection(wing) == expected
    assert expected in pw.WRITER_COLLECTIONS


def test_population_targets_exclude_primary_and_cover_writers():
    targets = pw.population_targets()
    assert pw.PRIMARY_COLLECTION not in targets
    for wing_col in pw.WRITER_COLLECTIONS:
        assert wing_col in targets


def test_stable_drawer_id_deterministic_and_distinct():
    a = pw.stable_drawer_id("content", "memchorus_decisions", "decisions")
    b = pw.stable_drawer_id("content", "memchorus_decisions", "decisions")
    c = pw.stable_drawer_id("different", "memchorus_decisions", "decisions")
    assert a == b
    assert a != c
    assert a.startswith("memchorus-sync-")


# ---------------------------------------------------------------------------
# 2. Backfill
# ---------------------------------------------------------------------------

def test_backfill_routes_drawers_to_wing_collections():
    primary = {
        pw.PRIMARY_COLLECTION: [
            _drawer("r1", "cthugha_DECISION", "decided to ship it"),
            _drawer("r2", "DECISION", "another decision"),
            _drawer("r3", "LEARNING", "lesson learned", room="lessons-learned"),
            _drawer("r4", "MISTAKE", "got the flag wrong"),
            _drawer("r5", "RESULT", "shipped fine"),
            _drawer("r6", "WORKING_STATE", "mid-task state"),
            _drawer("r7", "unknown_wing", "misc"),
        ]
    }
    bk = FakeBackend(preloaded=primary)
    report = pw.backfill_wing_collections(bk, "/palace")

    assert report["total"] == 7
    assert report["routed"]["memchorus_decisions"] == 2
    assert report["routed"]["memchorus_learning"] == 2
    assert report["routed"]["memchorus_general"] == 2
    assert report["routed"]["memchorus_workspace"] == 1

    decisions = bk._get("memchorus_decisions")
    assert decisions.count() == 2
    assert "decided to ship it" in decisions.rows["r1"]["document"]
    # wing metadata is normalised to the canonical target
    assert decisions.rows["r1"]["metadata"]["wing"] == "memchorus_decisions"
    # original provenance survives
    assert decisions.rows["r1"]["metadata"]["copied_from"] == pw.PRIMARY_COLLECTION


def test_backfill_is_idempotent():
    primary = {pw.PRIMARY_COLLECTION: [_drawer("r1", "DECISION", "x")]}
    bk = FakeBackend(preloaded=primary)
    pw.backfill_wing_collections(bk, "/palace")
    pw.backfill_wing_collections(bk, "/palace")
    assert bk._get("memchorus_decisions").count() == 1


def test_backfill_dedupes_repeated_ids():
    primary = {pw.PRIMARY_COLLECTION: [
        _drawer("r1", "DECISION", "first"),
        _drawer("r1", "DECISION", "duplicate id, different doc"),
    ]}
    bk = FakeBackend(preloaded=primary)
    report = pw.backfill_wing_collections(bk, "/palace")
    assert report["total"] == 1  # dedup by id


def test_backfill_strips_reserved_chroma_keys():
    primary = {pw.PRIMARY_COLLECTION: [
        _drawer("r1", "DECISION", "doc", **{"chroma:document": "doc", "room": "decisions"}),
    ]}
    bk = FakeBackend(preloaded=primary)
    pw.backfill_wing_collections(bk, "/palace")
    meta = bk._get("memchorus_decisions").rows["r1"]["metadata"]
    assert "chroma:document" not in meta
    assert meta["room"] == "decisions"


def test_backfill_with_sibling_fallback(monkeypatch):
    # Primary resolves empty (glaux's split-brain name collision); the
    # duplicate-name sibling carries the rows.
    bk = FakeBackend(preloaded={pw.PRIMARY_COLLECTION: []})
    monkeypatch.setattr(
        pw, "sibling_collection_rows",
        lambda palace, name, page=500: [
            _drawer("s1", "cthugha_DECISION", "from the sibling store"),
            _drawer("s2", "LEARNING", "also from sibling"),
        ],
    )
    report = pw.backfill_wing_collections(bk, "/palace")
    assert report["total"] == 2
    assert report["used_siblings"] is True
    assert bk._get("memchorus_decisions").count() == 1
    assert bk._get("memchorus_learning").count() == 1


def test_backfill_without_siblings_uses_primary_only(monkeypatch):
    called = {}
    def boom(*a, **k):
        called["yes"] = True
    monkeypatch.setattr(pw, "sibling_collection_rows", boom)
    bk = FakeBackend(preloaded={pw.PRIMARY_COLLECTION: [_drawer("r1", "DECISION", "x")]})
    pw.backfill_wing_collections(bk, "/palace", use_siblings=False)
    assert "yes" not in called
    assert bk._get("memchorus_decisions").count() == 1


def test_backfill_dry_run_writes_nothing():
    primary = {pw.PRIMARY_COLLECTION: [_drawer("r1", "DECISION", "x")]}
    bk = FakeBackend(preloaded=primary)
    report = pw.backfill_wing_collections(bk, "/palace", dry_run=True)
    assert report["dry_run"] is True
    assert report["routed"]["memchorus_decisions"] == 1
    # no wing collection was ever created/written
    assert "memchorus_decisions" not in bk._cols


def test_read_primary_drawers_paged(monkeypatch):
    # page=2 over 5 rows -> all rows, no loss, dedup intact
    primary = {pw.PRIMARY_COLLECTION: [
        _drawer(f"r{i}", "DECISION", f"d{i}") for i in range(5)
    ]}
    bk = FakeBackend(preloaded=primary)
    rows = pw.read_primary_drawers(bk, "/palace", page=2)
    assert len(rows) == 5
    assert {r["id"] for r in rows} == {f"r{i}" for i in range(5)}


# ---------------------------------------------------------------------------
# Orphan reader: rows in the store file that the chroma API can't see
# (glaux's 103-row memchorus_drawers, uuid 57ca2722)
# ---------------------------------------------------------------------------

def test_unwrap_document_text_plain_passthrough():
    assert pw._unwrap_document_text("just text") == "just text"
    assert pw._unwrap_document_text("  padded  ") == "  padded  "
    assert pw._unwrap_document_text(None) == ""
    assert pw._unwrap_document_text(42) == 42


def test_unwrap_document_text_json_wrapper():
    raw = '{"text": "hello \\"world\\"\\u2014 end"}'
    assert pw._unwrap_document_text(raw) == 'hello "world"\u2014 end'


def test_unwrap_document_text_truncated_wrapper():
    # glaux shape: {"text": "<json-escaped payload>} cut mid-string at 800 chars
    raw = '{"text": "{\\"content\\": \\"1|\\"...\\"58|    \\"htmlcov\\","'
    out = pw._unwrap_document_text(raw)
    assert out.startswith('{"content": "1|')
    assert '"htmlcov",' in out
    # no leftover JSON wrapper
    assert not out.startswith('{"text"')


def _write_chroma_store(path, docs):
    """Minimal chromadb>=1.5 sqlite layout the orphan reader understands.

    ``docs`` is a list of ``(stored_payload, wing, room)`` where
    ``stored_payload`` is exactly the ``string_value`` written to the
    ``chroma:document`` metadata key (already wrapped/truncated as the real
    store would hold it).
    """
    import sqlite3
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE collections (id TEXT PRIMARY KEY, name TEXT)")
    con.execute("CREATE TABLE segments (id TEXT PRIMARY KEY, collection TEXT)")
    con.execute("CREATE TABLE embeddings (id INTEGER PRIMARY KEY, embedding_id TEXT, segment_id TEXT)")
    con.execute("CREATE TABLE embedding_metadata (id INTEGER, key TEXT, string_value, int_value, float_value, bool_value)")
    con.execute("INSERT INTO collections VALUES (?, ?)", ("57ca", "memchorus_drawers"))
    con.execute("INSERT INTO segments VALUES (?, ?)", ("seg1", "57ca"))
    for i, (payload, wing, room) in enumerate(docs, start=1):
        con.execute("INSERT INTO embeddings VALUES (?, ?, ?)", (i, f"doc{i}", "seg1"))
        con.execute("INSERT INTO embedding_metadata VALUES (?, ?, ?, NULL, NULL, NULL)", (i, "chroma:document", payload))
        con.execute("INSERT INTO embedding_metadata VALUES (?, ?, ?, NULL, NULL, NULL)", (i, "wing", wing))
        con.execute("INSERT INTO embedding_metadata VALUES (?, ?, ?, NULL, NULL, NULL)", (i, "room", room))
        con.execute("INSERT INTO embedding_metadata VALUES (?, ?, NULL, ?, NULL, NULL)", (i, "chunk_index", 0))
    con.commit()
    con.close()


def test_orphan_rows_via_sqlite_reads_and_unwraps(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    import json
    normal = json.dumps({"text": "hello world"})
    truncated = '{"text": "{\\"content\\": \\"1|line one\\"..." '  # unterminated JSON
    _write_chroma_store(palace / "chroma.sqlite3", [
        (normal, "glaux_DECISION", "decisions"),
        (truncated, "glaux_LEARNING", "learning"),
    ])
    rows = pw._orphan_rows_via_sqlite(str(palace), "57ca")
    assert len(rows) == 2
    assert rows[0]["document"] == "hello world"
    assert rows[0]["metadata"]["wing"] == "glaux_DECISION"
    assert rows[0]["metadata"]["room"] == "decisions"
    assert rows[0]["metadata"]["chunk_index"] == 0
    # truncated wrapper recovered, reserved key kept out of metadata
    assert rows[1]["document"].startswith('{"content": "1|line one')
    assert "chroma:document" not in rows[1]["metadata"]
    # limit honored
    assert len(pw._orphan_rows_via_sqlite(str(palace), "57ca", limit=1)) == 1


def test_orphan_rows_missing_store_returns_empty(tmp_path):
    (tmp_path / "empty").mkdir()
    assert pw._orphan_rows_via_sqlite(str(tmp_path / "empty"), "57ca") == []
    assert pw._orphan_rows_via_sqlite("/nonexistent/path", "57ca") == []


def test_sibling_collection_rows_falls_back_to_sqlite(monkeypatch, tmp_path):
    # API raises NotFoundError for every uuid (orphaned database) -> the
    # sqlite reader still delivers the rows.
    palace = tmp_path / "palace"
    palace.mkdir()
    _write_chroma_store(palace / "chroma.sqlite3", [
        ("row from the invisible store", "cthugha_DECISION", "decisions"),
        ("another row", "cthugha_LEARNING", "learning"),
    ])

    class _InvisibleClient:
        def get_collection_by_id(self, uuid):
            raise Exception(f"NotFoundError: Collection {uuid}")

    fake_chroma = types.SimpleNamespace(PersistentClient=lambda **kwargs: _InvisibleClient())
    monkeypatch.setitem(sys.modules, "chromadb", fake_chroma)

    rows = pw.sibling_collection_rows(str(palace), "memchorus_drawers")
    assert len(rows) == 2
    docs = {r["document"] for r in rows}
    assert "row from the invisible store" in docs


def test_sibling_collection_rows_dedupes_api_and_sqlite(monkeypatch, tmp_path):
    # same row visible via BOTH paths (id collision) -> counted once
    palace = tmp_path / "palace"
    palace.mkdir()
    _write_chroma_store(palace / "chroma.sqlite3", [
        ("shared row", "cthugha_DECISION", "decisions"),
    ])
    captured = {}

    class _PartialClient:
        def get_collection_by_id(self, uuid):
            captured["uuid"] = uuid
            col = types.SimpleNamespace(
                get=lambda **kw: types.SimpleNamespace(
                    ids=["doc1"],
                    documents=["shared row"],
                    metadatas=[{"wing": "cthugha_DECISION"}],
                )
            )
            return col

    fake_chroma = types.SimpleNamespace(PersistentClient=lambda **kwargs: _PartialClient())
    monkeypatch.setitem(sys.modules, "chromadb", fake_chroma)

    rows = pw.sibling_collection_rows(str(palace), "memchorus_drawers")
    assert len(rows) == 1
    assert rows[0]["id"] == "doc1"


# ---------------------------------------------------------------------------
# 3. Seed
# ---------------------------------------------------------------------------

def test_seed_fills_empty_collections_only():
    bk = FakeBackend(preloaded={
        pw.PRIMARY_COLLECTION: [_drawer("r1", "DECISION", "x")],
        "memchorus_learning": [_drawer("l1", "LEARNING", "existing")],
    })
    pw.backfill_wing_collections(bk, "/palace")
    report = pw.seed_missing_wing_collections(bk, "/palace", profile="glaux")

    # decisions already got a backfilled row -> not seeded
    assert report["memchorus_decisions"]["seeded"] == 0
    # learning already populated -> not seeded
    assert report["memchorus_learning"]["seeded"] == 0
    # general + workspace were empty -> seeded exactly once each
    assert report["memchorus_general"]["seeded"] == 1
    assert report["memchorus_workspace"]["seeded"] == 1
    assert bk._get("memchorus_general").count() == 1
    assert bk._get("memchorus_workspace").count() == 1


def test_seed_is_idempotent_and_stable():
    bk = FakeBackend()
    pw.seed_missing_wing_collections(bk, "/palace", profile="cthugha")
    pw.seed_missing_wing_collections(bk, "/palace", profile="cthugha")
    for name in pw.population_targets():
        assert bk._get(name).count() == 1, f"{name} duplicated by re-seed"
    # stable seed id
    gen = bk._get("memchorus_general")
    assert list(gen.rows) == [f"memchorus-populate-seed-memchorus_general"]


def test_seed_embeds_profile_and_snippet():
    bk = FakeBackend()
    pw.seed_missing_wing_collections(
        bk, "/palace", profile="glaux",
        seed_texts={"memchorus_general": "glaux durable lesson: verify before merging"},
    )
    gen = bk._get("memchorus_general")
    doc = list(gen.rows.values())[0]["document"]
    assert "glaux" in doc
    assert "verify before merging" in doc


def test_seed_dry_run_writes_nothing():
    bk = FakeBackend()
    report = pw.seed_missing_wing_collections(bk, "/palace", profile="x", dry_run=True)
    assert all(entry["seeded"] == 1 for entry in report.values())
    assert all(bk._get(name).count() == 0 for name in pw.population_targets())


def test_build_seed_texts_prefers_memory_md(monkeypatch, tmp_path):
    home = tmp_path / "glaux"
    (home / "memories").mkdir(parents=True)
    (home / "memories" / "MEMORY.md").write_text("glaux memory line one\nline two\n")
    monkeypatch.setattr("memchorus.hermes_home.profile_home", lambda name: home)
    texts = pw.build_seed_texts("glaux")
    assert texts
    assert all("glaux memory line one" in v for v in texts.values())


def test_build_seed_texts_json_fallback(monkeypatch, tmp_path):
    home = tmp_path / "cthugha"
    (home / "memories").mkdir(parents=True)
    (home / "memories" / "learning-001.json").write_text(
        '{"_content": "cta: always run the test suite before handoff"}'
    )
    monkeypatch.setattr("memchorus.hermes_home.profile_home", lambda name: home)
    texts = pw.build_seed_texts("cthugha")
    assert "always run the test suite" in texts["memchorus_decisions"]


def test_build_seed_texts_empty_when_no_memories(monkeypatch, tmp_path):
    (tmp_path / "empty" / "memories").mkdir(parents=True)
    monkeypatch.setattr("memchorus.hermes_home.profile_home", lambda name: tmp_path / "empty")
    assert pw.build_seed_texts("empty") == {}


# ---------------------------------------------------------------------------
# 4. Verify + end-to-end
# ---------------------------------------------------------------------------

def test_verify_reports_per_collection():
    bk = FakeBackend(preloaded={
        pw.PRIMARY_COLLECTION: [_drawer("r1", "DECISION", "x")],
        "memchorus_learning": [_drawer("l1", "LEARNING", "y")],
    })
    pw.backfill_wing_collections(bk, "/palace")
    pw.seed_missing_wing_collections(bk, "/palace", profile="t")
    result = pw.verify_wing_population(bk, "/palace")
    assert set(result) == set(pw.population_targets())
    for name, entry in result.items():
        assert entry["count"] >= 1
        assert entry["populated"] is True


def test_verify_flags_missing_collections():
    bk = FakeBackend()  # nothing anywhere: empty (or unreadable) everywhere
    result = pw.verify_wing_population(bk, "/palace")
    for name in pw.population_targets():
        assert result[name]["count"] in (0, -1)
        assert result[name]["populated"] is False


def test_populate_profile_full_pipeline_ok(monkeypatch, tmp_path):
    # End-to-end: empty palace + a primary store with real drawers ->
    # every population target ends populated and the acceptance flag holds.
    home = tmp_path / "glaux"
    (home / "memories").mkdir(parents=True)
    (home / "memories" / "MEMORY.md").write_text("glaux durable memory snippet\n")

    real_preload = None
    def _get_backend_and_palace(profile=None, data_dir=None):
        backend = FakeBackend(preloaded=real_preload)
        return backend, str(tmp_path / "palace")

    real_preload = {pw.PRIMARY_COLLECTION: [
        _drawer("r1", "cthugha_DECISION", "decision row"),
        _drawer("r2", "LEARNING", "lesson row"),
    ]}
    monkeypatch.setattr(pw, "get_backend_and_palace", _get_backend_and_palace)

    from memchorus import auto_provision
    def _no_op_ensure(profile=None, dry_run=False, data_dir=None):
        return []
    monkeypatch.setattr(auto_provision, "ensure_standard_collections", _no_op_ensure)
    monkeypatch.setattr("memchorus.hermes_home.profile_home", lambda name: home)

    report = pw.populate_profile(profile="glaux")
    assert report["ok"] is True
    assert report["backfill"]["total"] == 2
    assert all(e["populated"] for e in report["verification"].values())
    # the acceptance criterion: non-zero population per wing
    assert report["verification"]["memchorus_decisions"]["count"] >= 1
    assert report["verification"]["memchorus_learning"]["count"] >= 1
    assert report["verification"]["memchorus_general"]["count"] >= 1
    assert report["verification"]["memchorus_workspace"]["count"] >= 1


def test_populate_profile_reports_incomplete_when_unseedable(monkeypatch, tmp_path):
    # No primary rows AND seeding disabled -> targets stay empty -> ok is
    # False (loud, never silent).
    def _get_backend_and_palace(profile=None, data_dir=None):
        return FakeBackend(), str(tmp_path / "palace")
    monkeypatch.setattr(pw, "get_backend_and_palace", _get_backend_and_palace)
    monkeypatch.setattr(pw, "build_seed_texts", lambda *a, **k: {})
    monkeypatch.setattr(pw, "sibling_collection_rows", lambda *a, **k: [])

    from memchorus import auto_provision
    monkeypatch.setattr(auto_provision, "ensure_standard_collections",
                        lambda **k: [])

    report = pw.populate_profile(profile="ghost", no_seed=True)
    assert report["ok"] is False
    assert not any(e["populated"] for e in report["verification"].values())


def test_populate_profile_raises_without_backend(monkeypatch):
    def boom(*a, **k):
        raise ModuleNotFoundError("No module named 'mempalace'")
    monkeypatch.setattr(pw, "get_backend_and_palace", boom)
    with pytest.raises(RuntimeError, match="mempalace chroma backend unavailable"):
        pw.populate_profile(profile="x")


def test_cli_exit_codes_and_json(monkeypatch, capsys):
    def _fake_report(**kwargs):
        return {
            "profile": "glaux", "palace": "/p", "dry_run": False, "ok": True,
            "backfill": {"routed": {w: 1 for w in pw.WRITER_COLLECTIONS},
                         "total": 4, "dry_run": False, "used_siblings": False},
            "seed": {"memchorus_decisions": {"seeded": 0}},
            "verification": {name: {"count": 1, "populated": True}
                             for name in pw.population_targets()},
        }
    monkeypatch.setattr(pw, "populate_profile", _fake_report)
    rc = pw.main(["-p", "glaux", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    assert '"ok": true' in out


# ---------------------------------------------------------------------------
# 5. Save-path dual-write hook (mempalace_memory_source)
# ---------------------------------------------------------------------------

def test_sync_wing_collection_upserts_into_target():
    from memchorus.mempalace_memory_source import MemPalaceMemorySource

    bk = FakeBackend()
    monkeypatched_palace = "/palace"

    import memchorus.populate_wings as pw_mod
    def _gbp(profile=None, data_dir=None):
        return bk, monkeypatched_palace
    original = pw_mod.get_backend_and_palace
    pw_mod.get_backend_and_palace = _gbp
    try:
        self = types.SimpleNamespace(_profile_name="cthugha")
        MemPalaceMemorySource._sync_wing_collection(
            self, wing="memchorus_decisions", room="decisions",
            content="ship it", source_file="session-1",
        )
    finally:
        pw_mod.get_backend_and_palace = original

    col = bk._get("memchorus_decisions")
    assert col.count() == 1
    row = list(col.rows.values())[0]
    assert row["document"] == "ship it"
    assert row["metadata"]["wing"] == "memchorus_decisions"
    assert row["metadata"]["room"] == "decisions"


def test_sync_wing_collection_never_raises():
    from memchorus.mempalace_memory_source import MemPalaceMemorySource

    import memchorus.populate_wings as pw_mod
    def boom(*a, **k):
        raise RuntimeError("store offline")
    original = pw_mod.get_backend_and_palace
    pw_mod.get_backend_and_palace = boom
    try:
        self = types.SimpleNamespace(_profile_name="cthugha")
        # must not raise — the primary save is authoritative
        MemPalaceMemorySource._sync_wing_collection(
            self, wing="DECISION", room="decisions",
            content="x", source_file=None,
        )
    finally:
        pw_mod.get_backend_and_palace = original


def test_sync_disabled_by_env(monkeypatch):
    from memchorus.mempalace_memory_source import MemPalaceMemorySource

    monkeypatch.setenv("MEMCHORUS_WING_SYNC", "0")
    import memchorus.populate_wings as pw_mod

    def boom(*a, **k):
        raise AssertionError("should not even try to resolve the backend")
    original = pw_mod.get_backend_and_palace
    pw_mod.get_backend_and_palace = boom
    try:
        self = types.SimpleNamespace(_profile_name="cthugha")
        MemPalaceMemorySource._sync_wing_collection(
            self, wing="DECISION", room="decisions", content="x", source_file=None,
        )
    finally:
        pw_mod.get_backend_and_palace = original


def test_save_calls_sync_on_success():
    from memchorus.mempalace_memory_source import MemPalaceMemorySource

    src = object.__new__(MemPalaceMemorySource)
    src._to_str = lambda value: str(value)
    src._resolve_wing = lambda category=None: "memchorus_decisions"
    src._active_slug = lambda: None
    src._ensure_connected = lambda: True
    src._client = types.SimpleNamespace(is_alive=True, add_drawer=lambda **k: True)
    src._categorize_room = lambda value, room_map=None: "decisions"
    src._room_map = {}
    src._key_to_room = lambda key: "decisions"
    src._cache_locally = lambda *a, **k: True

    synced = []
    src._sync_wing_collection = lambda **k: synced.append(k)

    assert src.save("k1", {"category": "DECISION", "text": "ship it"}) is True
    assert len(synced) == 1
    assert synced[0]["wing"] == "memchorus_decisions"
    assert "ship it" in synced[0]["content"]
