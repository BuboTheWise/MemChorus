"""
auto_storage_engine -- automatic post-action outcome capture module.

Provides ``AutoStorageEngine`` that intercepts text after task/tool completion,
detects significance (LEARNING/MISTAKE/DECISION/RESULT), filters trivial
content, deduplicates, and writes structured payloads via a MemoryOrchestrator.

Bug 3 additions ([TASK-ID]):
    - AC1: min_content_length threshold (default 50 chars before storage)
    - AC2: Noise pattern recognition (rejects tracebacks, boilerplate, hex dumps)
    - AC3: Shannon entropy gating (rejects repetitive/low-signal content)
    - AC4: Provenance marker on payloads for RelevanceScorer penalty (P=0.3)
"""

from __future__ import annotations

import math
import logging
import re
import time as _time_mod
from collections import Counter
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

if TYPE_CHECKING:
    from memchorus.tool_capture_buffer import ToolCaptureBuffer

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Enums and constants
# ---------------------------------------------------------------------------


class SignificanceCategory(str, Enum):
    """Significance class detected from text keywords."""

    LEARNING = "LEARNING"
    MISTAKE = "MISTAKE"
    DECISION = "DECISION"
    RESULT = "RESULT"


ALL_CATEGORIES: List[SignificanceCategory] = [
    SignificanceCategory.LEARNING,
    SignificanceCategory.MISTAKE,
    SignificanceCategory.DECISION,
    SignificanceCategory.RESULT,
]

# Priority order — higher index = lower priority.
# RESULT is the fallback; it only fires when no higher-priority category matches.
_SIGNIFICANCE_PRIORITY: List[SignificanceCategory] = list(ALL_CATEGORIES)


# Mapping of category -> search strings (case-insensitive)
_SIG_KEYWORDS: Dict[SignificanceCategory, List[Tuple[str, str]]] = {
    SignificanceCategory.LEARNING: [
        ("learned", r'\blearned\b'),
        ("realized", r'\brealized\b'),
        ("understood", r'\bunderstood\b'),
        ("found that", r'found\s+that'),
    ],
    SignificanceCategory.MISTAKE: [
        ("went wrong", r'went\s+wrong'),
        ("wrong approach", r'wrong\s+approach'),
        ("should have", r'should\s+have\b'),
        ("mistake was", r'mistake\s+was\b'),
        ("incorrectly", r'\bincorrectly\b'),
    ],
    SignificanceCategory.DECISION: [
        ("decided", r'\bdecided\b'),
        ("chose", r'\bchose\b'),
        ("go with", r'go\s+with'),
        ("settled on", r'settled\s+on'),
    ],
    SignificanceCategory.RESULT: [
        ("result", r'\bresult\b'),
        ("outcome", r'\boutcome\b'),
        ("achieved", r'\bachieved\b'),
        ("success", r'\bsuccess(?!ful)?\b'),
    ],
}


# Minimal stop-set for similarity comparison (pure-English frequent words).
_STOP_WORDS: Set[str] = frozenset(
    "a an the was were be been being have has had do does did may might can"
    " could will would shall should of in on at to for with by from or if i "
    "me my we our us it its that this these those which who whom but also than "
    "how when where why what not no so yet each every neither".split()
)

# Patterns used by _is_trivial() -- precompiled once.
_TRIVIAL_PATTERNS: List[re.Pattern] = [
    re.compile(r'\b(omg|ok|yep)\s*$', re.I),
    re.compile(r'^omg\b', re.I),
]

# Single-word confirmations that are trivial when there's little else to say.
_TRIVIAL_WORDS: frozenset[str] = frozenset({"ok", "done", "yep", "yeah", "omg"})


# ---------------------------------------------------------------------------
# Stored prompt-injection guard (security fix) -- structural recall-block delimiters
# ---------------------------------------------------------------------------
# The recall block rendered back to the model during on_pre_llm_call is wrapped in
# four structural markers (hooks.py, _build_context_entries / on_pre_llm_call):
#
#     [MemChorus Memory Recall] ... [/MemChorus Memory Recall]
#       [MemChorus injected context] ... [/MemChorus injected block]
#
# Auto-captured tool output is *untrusted* — it is rendered verbatim into that
# block on a later turn. If a captured string contains a forged close-marker, the
# model sees a malformed / prematurely-closed (or nested) recall block and an
# attacker-controlled tail is attributed by the model to MemChorus. This is a
# stored prompt-injection via the auto-capture path.
#
# The fix: neutralize every structural delimiter in auto-captured content BEFORE
# it is stored, so that no captured body can ever open or close a recall block.
# A space is substituted for the brackets (e.g. "[MemChorus Memory Recall]" ->
# " MemChorus Memory Recall ") — this preserves the human/model readability of the
# content while stripping the structural brackets that carry the injection.
#
# capture_outcome() is the single chokepoint every auto-capture flows through
# (all three hook save paths + the enforcement_manager caller funnel into it),
# so neutralizing here protects every auto-save path in one place.
STRUCTURAL_MARKERS: tuple = (
    "[MemChorus Memory Recall]",
    "[MemChorus injected context]",
    "[MemChorus injected block]",
    # Close markers include the leading "/" — match those too via the alternation.
)

# Ordered longest-first so overlap-prone alternatives resolve correctly; each
# bracket is escaped independently.
_STRUCTURAL_MARKER_RE: re.Pattern = re.compile(
    r"\[(/?)"
    r"(?:MemChorus Memory Recall|MemChorus injected context|MemChorus injected block)"
    r"\]"
)


def _neutralize_structural_markers(text: str) -> str:
    """Replace structural recall-block delimiters with a readable, non-structural
    form so auto-captured (untrusted) content can open or close a recall block.

    Each ``[MemChorus ...]`` / ``[/MemChorus ...]`` marker is rewritten with the
    brackets swapped to a ``space + word + space`` shape, e.g.::

        "[MemChorus Memory Recall]"      -> "MemChorus Memory Recall"
        "[/MemChorus injected block]"    -> "/MemChorus injected block"

    The slashes on close-markers are preserved (they still read as labels) and the
    surrounding space is normalised so we don't introduce double spaces into
    mid-line text. Idempotent and a near no-op for content that carries no
    delimiter.
    """
    if not text:
        return text

    def _sub(match: re.Match[str]) -> str:
        slash, label = match.group(1), _match_label(match.group(0))  # type: ignore[arg-type]
        return f" {slash}{label}"

    return _STRUCTURAL_MARKER_RE.sub(_sub, text)


def _match_label(marker: str) -> str:
    """Strip the leading bracket/slash and trailing bracket from a raw marker,
    returning just the human label (e.g. "MemChorus injected block")."""
    return marker.removeprefix("[").removeprefix("/").removesuffix("]")


# ---------------------------------------------------------------------------
# Noise pattern rejection (Bug 3 AC-2) -- precompiled regex patterns that match
# error stacks, tracebacks, binary dumps, empty imports, and boilerplate that
# provides no semantic signal worth storing.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Self-referential internal artifact filter — GAP097
# Rejects raw tool output, session metadata dumps, recursive introspection
# results, and truncated capture blobs that pollute memory with noise.
# ---------------------------------------------------------------------------

_INTERNAL_JSON_SIGNATURES: List[re.Pattern] = [
    # JSON shaped like session_search / tool result payloads
    re.compile(r'"session_id"\s*:', re.I),
    re.compile(r'"match_message_id"\s*:', re.I),
    re.compile(r'"mode"\s*:.*"(?:discover|scroll|read)"', re.I),
    re.compile(r'"tool_output"\s*:', re.I),
    re.compile(r'"tool_call_id"\s*:', re.I),
    re.compile(r'"session_meta"\s*:', re.I),
    re.compile(r'"total_count"\s*:.*"paths"\s*:', re.I),
    # JSON shaped like a Hermes tool-result envelope (skill_view / skill_view file,
    # and other skill-registry payloads). These are raw tool output, not a
    # distilled memory — auto-storing them surfaces a config dump on retrieve.
    re.compile(r'"skill_dir"\s*:', re.I),
    re.compile(r'"readiness_status"\s*:', re.I),
    re.compile(r'"usage_hint"\s*:', re.I),
    re.compile(r'"related_skills"\s*:', re.I),
    re.compile(r'"setup_needed"\s*:', re.I),
]

_INTERNAL_TRUNCATION: re.Pattern = re.compile(
    r'\(\s*truncated[,\s]+budget\s+exceeded\s*\)', re.I)


def _is_internal_artifact(text: str) -> bool:
    """Return True when *text* appears to be an internal tool artifact that should
    NOT be auto-stored.

    Targets:
     - Raw JSON with Hermes/MemChorus structural signatures
     - Recursive introspection dumps (session_search result shapes)
     - Truncated capture blobs cut by context budget limits
     - Entities/triples/knowledge-graph dump shapes

    False positive guard: only triggers on content that actually looks like a
    raw artifact (JSON start, truncation marker). Human commentary containing
    keywords is allowed through.
    """
    stripped = text.strip()
    if not stripped:
        return False

    # Quick gate: truncated artifacts are always noise
    if _INTERNAL_TRUNCATION.search(stripped):
        return True

    # Only inspect JSON-shaped content for internal keys — prevents false
    # positives on natural language that happens to mention "success" etc.
    if stripped.startswith('{'):
        for pattern in _INTERNAL_JSON_SIGNATURES:
            if pattern.search(stripped):
                return True

        # Knowledge graph / entity dump detection
        kg_pattern = re.compile(r'"(?:entities|triples)"\s*:', re.I)
        if kg_pattern.search(stripped):
            return True

    # Catch {"text": "...", "content": "..."} wrapper shapes (MemChorus decision payloads)
    wrapper = re.compile(r'^\s*\{\s*"text"\s*:', re.I)
    if wrapper.search(stripped):
        return True

    return False


_NOISE_PATTERNS: List[Tuple[str, re.Pattern]] = [
    # Generic error/exception prefixes (e.g. "Error: ...", "Exception: ...")
    ("error_prefix", re.compile(r'^\s*(?:Error|Exception)[:\s]', re.M)),
    # Python/Java tracebacks (stack traces)
    ("traceback_header", re.compile(r'^\s*Traceback\s*\(most recent call last\)', re.M)),
    ("python_trace_files", re.compile(r'''^\s*File\s+"[^"]+",\s*line\s+\d+''', re.M)),
    # Common Python exception classes at line start
    ("exception_class", re.compile(
        r'^\s*(?:ValueError|KeyError|TypeError|AttributeError|'
        r'ImportError|ModuleNotFoundError|RuntimeError|IndexError|'
        r'OSError|FileNotFoundError|PermissionError|ConnectionError)\b', re.M)),
    # Java-style stack frames (at com.example.Class.method(...))
    ("stack_frame_java", re.compile(r'^\s+at\s+\w+(\.\w+)+\(\w+:\d+\)', re.M)),
    # Hex dumps -- pairs of hex bytes with spaces/tabs between (8+ pairs)
    ("hex_dump", re.compile(r'(?:[0-9a-fA-F]{2}\s){8,}')),
    # Import-only blocks where most lines are just 'import X' or 'from X import Y'
    # and less than 30% of lines are actual code.
    ("import_block_pattern", re.compile(
        r'^\s*(?:import\s+\w+|from\s+\w+\s+import\s+.+)$', re.M)),
    # License copyright boilerplate alone (lines starting with copyright/license/mit)
    ("license_boilerplate", re.compile(
        r'^\s*(?:#\s*(?:copyright|licen[se]|MIT licen|Apache Licen)'
        r'|^\s*\([Cc]\))', re.M)),
    # Repeated identical lines (>5 consecutively) -- padding / whitespace walls
    ("repeated_lines", re.compile(r'(^.*\n)(?:\1){5,}')),
    # All-dashes-or-equals separator walls (>5 consecutive separator-only lines)
    ("separator_wall", re.compile(r'(?:^[-=~]{3,}\s*$\n){5,}', re.M)),
    # Trivial/empty results: bare "None" or empty list/dict
    ("trivial_result", re.compile(r'^\s*(?:None(?:\s|$)|\[\]|(?:dict|list)\(\))', re.S)),
    # Version/copyright metadata boilerplate (e.g. "version: 1.23.45")
    ("version_metadata", re.compile(
        r'^\s*version\s*[:=]\s*\d+\.\d+', re.M | re.I)),
    # importlib.metadata dump lines (package inspection noise)
    ("importlib_dump", re.compile(
        r'importlib\.metadata\.(requires|entry_points|files)\s+returns', re.I)),
    # "No results found" patterns -- empty search/tool output
    ("no_results", re.compile(r'\bno[ _]?results?\b\s*(?:found|returned)?', re.I)),
]


def _is_noise(text: str) -> bool:
    """Return True when *text* matches known noise patterns (tracebacks, binary dumps,
    boilerplate, etc.) that would waste memory without providing meaningful content.

    Checks each precompiled pattern; returns True on the first match found.
    For import blocks specifically, a density threshold of 70% must be met to
    account for mixed input containing some real code alongside imports.
    """
    for label, pattern in _NOISE_PATTERNS:
        if label == "import_block_pattern":
            # Special case: only reject if imports dominate the whole text (>70% of lines)
            matches = pattern.findall(text)
            total_lines = max(len(text.splitlines()), 1)
            if len(matches) / total_lines >= 0.7:
                return True
        else:
            if pattern.search(text):
                return True

    return False


# ---------------------------------------------------------------------------
# Shannon entropy gating -- Bug 3 AC-3
# ---------------------------------------------------------------------------

_MIN_ENTROPY_CHARS = 20
"""Minimum number of characters required before Shannon entropy is calculated at all."""

_MIN_ENTROPY_THRESHOLD = 1.5
"""Shannon entropy floor (bits/char) -- below this the content is considered repetitive noise."""


def _shannon_entropy(text: str) -> float:
    """Calculate Shannon entropy (bits per character) from raw character frequencies.

    Returns a value between 0.0 (single repeated char) and ~8.0 (dense random).
    English prose typically sits around 3.5-4.5 bits/char, while repetitive or
    boilerplate content tends below 2.5 bits/char.
    """
    if not text:
        return 0.0

    length = len(text)
    freqs = Counter(text)
    entropy = 0.0
    for count in freqs.values():
        p = count / length
        if p > 0:
            entropy -= p * math.log2(p)

    return float(entropy)


def _has_minimum_signal(text: str, threshold_entropy: float = 1.5) -> bool:
    """Return True when *text* has sufficient Shannon entropy to be considered
    meaningful (above *threshold_entropy* bits/char).

    Low-entropy text such as repeated separators, whitespace walls, or extremely
    repetitive boilerplate will fail this check regardless of length."""
    normalized = re.sub(r'\s+', ' ', text.strip())
    if len(normalized) < _MIN_ENTROPY_CHARS:
        return False
    ent = _shannon_entropy(normalized)
    return ent >= threshold_entropy


# ---------------------------------------------------------------------------
# Known query templates from AutoRecallEngine._QUERY_MAP -- if text matches one of
# these verbatim, it is a query echo artifact and must be skipped.
# Hardcoded copy to keep storage engine independent of recall engine import.
# ---------------------------------------------------------------------------

_KNOWN_QUERY_TEMPLATES: frozenset[str] = frozenset({
    # Expanded templates (current _QUERY_MAP values — GAP P0-3 fix, 2026-07-19)
    # Updated 2026-08-05 to match current CONTEXTUAL_SYNTHESIS_COMPLETION template in _QUERY_MAP
    "past planning patterns architecture decisions strategy notes project organization conventions documentation standards workflow",
    "tool usage history command conventions domain-specific guidance preferences user context setup configuration environment debug findings verification testing procedures scripts",
    "post-action learnings outcomes results decisions made changes completed tasks progress milestones reviews improvements",
    "errors recovery patterns failure modes known issues bugs fixes troubleshooting diagnostic root cause debugging steps workarounds",
    "synthesis analysis findings key insight understanding learned important patterns review summary conclusions takeaways documentation research",
    # Truncated templates (pre-v1.5 legacy — still block echoes from older recall cycles)
    "past planning patterns architecture decisions strategy notes",
    "tool usage history command conventions domain-specific guidance",
    "post-action learnings outcomes results",
    "errors recovery patterns failure modes known issues",
})


def _is_query_echo(text: str) -> bool:
    """Return True when *text* is a deterministic recall query template rather
    than actual meaningful content.

    Prevents query echo artifacts -- where the search query string itself gets
    stored as memory content via the post-recall storage cycle.
    """
    if text is None or not str(text).strip():
        # Not a query echo — no template to match against.  Callers treat
        # this as "not an echo" and fall through to their own length /
        # placeholder / internal-artifact gates.  (Implements the
        # §4.2 sentinel for PROJECT_START: the ``None`` in _QUERY_MAP means
        # "keyed lookup", not a template.)
        return False
    stripped = text.strip()
    if stripped in _KNOWN_QUERY_TEMPLATES:
        return True
    # Also catch near-exact matches (substring containment in either direction)
    stripped_lower = stripped.lower()
    for template in _KNOWN_QUERY_TEMPLATES:
        if template.lower() in stripped_lower or stripped_lower in template.lower():
            if min(len(stripped), len(template)) / max(len(stripped), len(template)) >= 0.85:
                return True
    return False


# ---------------------------------------------------------------------------
# Placeholder artifact detection -- rejects synthetic boilerplate filler that
# upstream integration points inject as tool_output when no real content is
# available (e.g. "session context t_XXXX current task").
# ---------------------------------------------------------------------------

_PLACEHOLDER_PATTERNS: list[re.Pattern] = [
    # "session context t_<hex> current task"  (canonical placeholder from gateway)
    re.compile(r'session\s+context\s+\w+\s+current\s+task', re.IGNORECASE),
    # Generic filler: short phrase with a hash/hex token but no real information
    # e.g. "tool output for t_<hex>", "execution context <task_id>"
    re.compile(r'(?:tool\s+(?:output|result)|execution\s+context)\s+(?:for\s+)?t_[0-9a-f]+', re.IGNORECASE),
]


def _is_placeholder_artifact(text: str) -> bool:
    """Return True when *text* is a synthetic placeholder / boilerplate filler
    that carries no real informational signal.

    Catch patterns like "session context [TASK-ID] current task" that slip
    through entropy gates because their character variety looks superficially
    informative but contain zero actionable content.

    NOTE: This function uses ONLY explicit regex patterns derived from observed
    placeholder formats. Heuristic fallbacks (length thresholds, structure
    checks) were removed because they produced false positives on legitimate
    short tool output like "pip install completed successfully with exit code 0".
    New placeholder variants should be added as new patterns here.
    """
    for pattern in _PLACEHOLDER_PATTERNS:
        if pattern.search(text):
            return True
    return False


# ---------------------------------------------------------------------------
# Public dataclass
# ---------------------------------------------------------------------------


@dataclass
class CaptureResult:
    """Return value of ``AutoStorageEngine.capture_outcome()``."""

    saved: bool
    key: str
    significance: str  # enum-value string e.g. "LEARNING"
    reason: Optional[str] = None
    outcome_type: str = "automatic"
    importance_score: float = 0.0


# ---------------------------------------------------------------------------
# Significance detection
# ---------------------------------------------------------------------------


def _detect_significance(text: str) -> List[SignificanceCategory]:
    """Scan *text* for keywords across all categories; return matched list.

    RESULT only fires as a fallback when no higher-value category (LEARNING,
    MISTAKE, or DECISION) matched. This prevents generic tool-output words like
    ``result``, ``success``, and ``outcome`` from inflating importance scores on
    everything.  Corpus data showed RESULT matching 94.7% of stored items simply
    because those words appear naturally in command output — not because the
    content meaningfully describes a result.

    Higher-value categories can still co-fire (e.g., a mistake that teaches
    something returns both MISTAKE and LEARNING).

    Priority hierarchy: LEARNING > MISTAKE > DECISION > RESULT (catch-all).
    """
    lower: str = text.lower()
    out: List[SignificanceCategory] = []

    # High-value categories — checked first; they may co-fire legitimately.
    for cat in (SignificanceCategory.LEARNING,
                SignificanceCategory.MISTAKE,
                SignificanceCategory.DECISION):
        for label, pattern in _SIG_KEYWORDS[cat]:
            if re.search(pattern, lower):
                out.append(cat)
                break  # one match per category is enough
    # RESULT only fires as fallback when nothing else matched
    if not out:
        for label, pattern in _SIG_KEYWORDS[SignificanceCategory.RESULT]:
            if re.search(pattern, lower):
                out.append(SignificanceCategory.RESULT)
                break

    return out


# ---------------------------------------------------------------------------
# Importance scoring
# ---------------------------------------------------------------------------


def _score_importance(text: str, categories: List[SignificanceCategory]) -> float:
    """Rough 0-1 importance score.  More matching categories & longer text = higher."""
    # Base = fraction of matched categories out of total.
    base = len(categories) / len(ALL_CATEGORIES) if categories else 0.0
    # Length bonus up to 0.3 (diminishing at 50 tokens).
    words = text.split()
    length_bonus = min(len(words) / 150.0, 0.3)
    # Even content that misses all keyword categories still gets a floor of ~0.1 so
    # it is not completely invisible in recall results (fixes zero-signal gap for
    # infrastructure/devops content whose terminology predates the keyword list).
    return min(base + length_bonus, 1.0) if base > 0 else max(length_bonus, 0.1)


# ---------------------------------------------------------------------------
# Key generation
# ---------------------------------------------------------------------------


def _gen_key(text: str, categories: List[SignificanceCategory],
             source: str = "", title: str = "") -> str:
    """Content-hash key with category tags.

    GH-142 (option 2): the key is derived from a canonical sha over
    (source, title, body) so re-saving the *same* content maps to the *same*
    key and the backend overwrites (merge) instead of stacking a second copy.
    The previous implementation embedded a 4-char timestamp suffix, which forced
    identical content re-saved across sessions onto distinct keys — the stacking
    this card removes.  The content hash is now the sole disambiguator (64-bit,
    so two genuinely-different payloads still land on distinct keys), and there
    is no time component at all: same content ⇒ same key, stable forever.
    """
    tag = "|".join(c.value for c in (categories or [SignificanceCategory.LEARNING]))
    import hashlib
    canonical = "\x1f".join([
        " ".join((source or "").lower().split()),
        " ".join((title or "").lower().split()),
        " ".join((text or "").lower().split()),
    ])
    h = hashlib.sha256(canonical.encode("utf-8", "replace")).hexdigest()[:16]
    return f"{tag}_{h}"


# ---------------------------------------------------------------------------
# Similarity helpers (pure-Python Jaccard on meaningful-word bags).
# ---------------------------------------------------------------------------



def _normalize_capture(text: str) -> str:
    """Canonical form for exact-identical comparison (case + whitespace).

    Lowercases and collapses all internal runs of whitespace to single spaces
    so that a re-rendered / re-emitted capture is recognised as *identical*,
    while any genuine wording change (even one word) yields a different form
    and therefore must be treated as a superseding correction (GH-263).
    """
    if not text:
        return ""
    return " ".join(text.lower().split())


def _text_to_bag(text: str) -> Set[str]:
    """Lowercased, deduplicated bag of >=2-character alpha-words excluding stop words."""
    return {w.lower() for w in re.findall(r'[a-z]{2,}', text) if w not in _STOP_WORDS}


def _jaccard_similarity(a: str, b: str) -> float:
    """Return Jaccard similarity of meaningful-word bags between *a* and *b*.

    Returns 0.0 when either input produces an empty bag.
    """
    bag_a = _text_to_bag(a)
    bag_b = _text_to_bag(b)
    if not bag_a or not bag_b:
        return 0.0
    intersection = len(bag_a & bag_b)
    union = len(bag_a | bag_b)
    return intersection / union


def _containment_similarity(a: str, b: str) -> float:
    """Return containment (overlap / smaller set size) of meaningful-word bags.

    GH-142 option 2: when one saved entry is a strict subset of the incoming
    text (the long-doc case), Jaccard returns a low value because the union is
    large — but containment returns ~1.0, so the OR-gate in ``_check_dedup``
    still merges.  Returns 0.0 when either bag is empty.
    """
    bag_a = _text_to_bag(a)
    bag_b = _text_to_bag(b)
    if not bag_a or not bag_b:
        return 0.0
    overlap = len(bag_a & bag_b)
    smaller = min(len(bag_a), len(bag_b))
    return overlap / smaller if smaller else 0.0


# ---------------------------------------------------------------------------
# AutoStorageEngine
# ---------------------------------------------------------------------------


class AutoStorageEngine:
    """Automatically captures significant outcomes via a MemoryOrchestrator.

    Constructor::

        AutoStorageEngine(orchestrator, dedup_window_seconds=30.0,
                         dedup_similarity_threshold=0.6, min_content_length=50)

    Bug 3 parameters (AC1):
        min_content_length: minimum characters before storage is attempted
                            (default 50 to reject near-empty tool outputs)

    Public API:
        capture_outcome(text, outcome_type='automatic') -> dict
    """

    def __init__(
        self,
        orchestrator: Any,  # MemoryOrchestrator or None
        dedup_window_seconds: float = 30.0,
        dedup_similarity_threshold: float = 0.6,
        min_content_length: int = 30,
        buffer: Optional["ToolCaptureBuffer"] = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.dedup_window_seconds = dedup_window_seconds
        self.dedup_similarity_threshold = dedup_similarity_threshold

        # AC1: minimum content length threshold (default 30 chars — rejects
        # single-word confirmations and empty tool outputs while allowing
        # legitimate short sentences like "I learned that X")
        self.min_content_length = min_content_length

        # Internal dedup store: list of (text, key, timestamp)
        self._dedup_cache: List[Tuple[str, str, float]] = []

        # Batch buffer — when set, payloads go into the buffer instead of
        # being written immediately; the buffer flushes by count/time.
        self._buffer = buffer

    def capture_outcome(
        self,
        text: Optional[str],
        outcome_type: str = "automatic",
        *,
        source_tool: str | None = None,
        source_url: str | None = None,
    ) -> Dict[str, Any]:
        """Capture a significant outcome from post-action text.

        Returns a dict with keys: saved, key, significance, outcome_type,
        reason (optional), importance_score.

        ``text`` may be ``None`` — in that case this method degrades gracefully
        (no template to echo-check, no placeholder to match, no placeholder to
        save) and returns ``saved=False``.  This implements the §4.5 graceful
        degradation contract used by the IMPL #163.2 PROJECT_START sentinel,
        which is routed via a *deterministic keyed lookup* before ``text`` is
        ever consulted here; the sentinel never actually reaches this path
        through the recall flow, but callers (e.g. tests, hooks) may pass
        ``None`` to exercise the graceful-degradation contract directly.

        Filtering pipeline (in order, when text is non-None and non-empty):
         1. Query echo prevention (existing)
         2. Min content length gate (Bug 3 AC1)
         3. Noise pattern rejection (Bug 3 AC2)
         4. Shannon entropy signal gating (Bug 3 AC3)
         5. Trivial content filter (existing)
         6. Significance detection + scoring (existing)
         7. Deduplication (existing)
         8. Save via orchestrator with provenance marker (Bug 3 AC4)
        """
        # --- Step 0: graceful degradation — None sentinel (spec §4.5) ----
        # PROJECT_START routes through a *deterministic keyed lookup*
        # (resolve_project_record) before any text is consulted; the
        # ``None`` in _QUERY_MAP is never meant to reach this path.
        # If a caller passes ``None`` directly (tests, hooks), degrade:
        # not an echo, not a placeholder — simply nothing to save.
        if text is None:
            logger.debug("AutoStorageEngine: capture_outcome(None) — degrading cleanly.")
            return {
                "saved": False,
                "key": "",
                "significance": "",
                "reason": "no_content",
                "outcome_type": outcome_type,
                "importance_score": 0.0,
            }

        # --- Step 0b: stored prompt-injection mitigation (security fix) -----
        # Auto-captured content is untrusted tool output that is later rendered
        # VERBATIM into the recall block on a future turn. Neutralize every
        # structural recall-block delimiter so a forged close-marker cannot
        # prematurely close / nest the block the model is reading. Runs before
        # the filter pipeline so the neutralized text is what gets stored and
        # what the recall renderer later injects.
        neutralized = _neutralize_structural_markers(text)
        if neutralized is not text:
            logger.debug(
                "AutoStorageEngine: neutralized structural recall-block marker(s) "
                "in auto-captured content (%d chars)",
                len(text),
            )
            text = neutralized

        # --- Step 1: filter query echo artifacts ---
        if _is_query_echo(text):
            logger.debug("AutoStorageEngine: skipping query echo artifact")
            return {
                "saved": False,
                "key": "",
                "significance": "",
                "reason": "query_echo_artifact",
                "outcome_type": outcome_type,
                "importance_score": 0.0,
            }

        # --- Step 1b: filter placeholder artifacts (MC-004) ---
        if _is_placeholder_artifact(text):
            logger.debug("AutoStorageEngine: skipping placeholder artifact")
            return {
                "saved": False,
                "key": "",
                "significance": "",
                "reason": "placeholder_artifact",
                "outcome_type": outcome_type,
                "importance_score": 0.0,
            }

        # --- Step 1c: filter self-referential internal artifacts (GAP097) ---
        if _is_internal_artifact(text):
            logger.debug("AutoStorageEngine: rejecting internal artifact")
            return {
                "saved": False,
                "key": "",
                "significance": "",
                "reason": "internal_artifact",
                "outcome_type": outcome_type,
                "importance_score": 0.0,
            }

        # --- Step 2: min content length gate (Bug 3 AC1) ---
        if len(text.strip()) < self.min_content_length:
            logger.debug(
                "AutoStorageEngine: content too short (%d chars < %d threshold)",
                len(text.strip()), self.min_content_length,
            )
            return {
                "saved": False,
                "key": "",
                "significance": "",
                "reason": "below_min_content_length",
                "outcome_type": outcome_type,
                "importance_score": 0.0,
            }

        # --- Step 3: noise pattern rejection (Bug 3 AC2) ---
        if _is_noise(text):
            logger.debug("AutoStorageEngine: rejecting noise-pattern content")
            return {
                "saved": False,
                "key": "",
                "significance": "",
                "reason": "noise_pattern",
                "outcome_type": outcome_type,
                "importance_score": 0.0,
            }

        # --- Step 4: Shannon entropy gate (Bug 3 AC3) ---
        if not _has_minimum_signal(text):
            logger.debug(
                "AutoStorageEngine: low entropy content rejected (%.2f bits/char)",
                _shannon_entropy(text.strip()),
            )
            return {
                "saved": False,
                "key": "",
                "significance": "",
                "reason": "low_entropy_signal",
                "outcome_type": outcome_type,
                "importance_score": 0.0,
            }

        # --- Step 5: filter trivial content (existing) ---
        if self._is_trivial(text):
            return {
                "saved": False,
                "key": "",
                "significance": "",
                "reason": "below_significance_threshold",
                "outcome_type": outcome_type,
                "importance_score": 0.0,
            }

        # --- Step 6: detect significance ---
        categories = _detect_significance(text)
        if categories:
            chosen_category = categories[0]  # highest priority first
            category_str = chosen_category.value
        else:
            chosen_category = SignificanceCategory.RESULT  # fallback default
            category_str = "RESULT"

        importance = _score_importance(text, categories)

        # --- Step 7: generate key ---
        category_list = [chosen_category] if chosen_category else []
        key = _gen_key(text, category_list)

        # --- Step 8: dedup check (GH-263: honest outcomes) ---
        # Two distinct buckets, both reported honestly:
        #  - identical to a recent capture   -> suppressed (reason "deduped_identical")
        #  - near-duplicate but not identical -> PERSISTED under a fresh key (reason
        #    "superseded"): the newer correction wins instead of being silently
        #    dropped while still claiming saved=True.
        # Neither path below is a lie: every capture reported as saved=True was
        # actually persisted (or is a verifiable exact-echo of one that was).
        dedup_hit = self._check_dedup(text)
        if dedup_hit is not None:
            if dedup_hit.get("identical"):
                logger.debug(
                    "AutoStorageEngine: identical re-capture suppressed "
                    "(key=%s, jaccard=%.3f, containment=%.3f)",
                    dedup_hit["key"],
                    dedup_hit.get("jaccard", 0.0),
                    dedup_hit.get("containment", 0.0),
                )
                self._dedup_cache.append((text, dedup_hit["key"], _time_mod.time()))
                return {
                    "saved": True,
                    "key": dedup_hit["key"],
                    "significance": category_str,
                    "reason": "deduped_identical",
                    "outcome_type": outcome_type,
                    "importance_score": importance,
                }
            logger.debug(
                "AutoStorageEngine: near-duplicate correction persisting as a new "
                "key (superseded=%s new=%s, jaccard=%.3f, containment=%.3f)",
                dedup_hit["key"], key,
                dedup_hit.get("jaccard", 0.0),
                dedup_hit.get("containment", 0.0),
            )
            # Fall through to Step 9 — write the *newer* text under its own key.
            # The reason "superseded" is stamped on the returned dict below by
            # the writer path (which also seeds the dedup cache only on success).
            _dedup_superseded = True
        else:
            _dedup_superseded = False

        # --- Step 9: save to orchestrator with provenance marker (Bug 3 AC4) ---
        # Detected significance categories only — no "AUTO" tag here anymore so the
        # payload survives strict category validation in
        # MemoryOrchestrator._validate_categories_in_value (BUG_2).
        # Auto-provenance is carried by _auto_provenance and provenance fields instead.
        detected_cats = [c.value for c in categories] or ["RESULT"]
        payload = {
            "text": text,
            "categories": detected_cats,
            "significance": category_str,       # hook tests + downstream consumers read this key
            "category": category_str,
            "outcome_type": outcome_type,
            "timestamp": _time_mod.time(),
            "importance_score": importance,
            # AC4: provenance marker -- RelevanceScorer checks this key to apply P=0.3
            "_auto_provenance": True,
            "provenance": "auto_stored",
            # IMPL #166: provenance locator.  The orchestrator.save() path will
            # forward this to MemPalace's add_drawer so the drawer's source_file
            # metadata is non-empty.  We use the content-hash key as the locator
            # because capture_outcome has no external file context — the key
            # uniquely identifies the source content.
            "source_file": key,
        }
        # Provenance: record the originating tool / URL when the caller
        # supplied it. These are OPTIONAL enrichment fields — the base provenance
        # contract above is unchanged, so existing consumers (RelevanceScorer's
        # _auto_provenance P=0.3 check, category validation, dedup) are unaffected.
        # Rides through orchestrator.save() as a top-level value key.
        if source_tool:
            payload["source_tool"] = source_tool
        if source_url:
            payload["source_url"] = source_url

        # --- Step 9b: write via batch buffer OR direct save -------------
        try:
            if self._buffer is not None:
                # Queue the payload for batch write. The buffer handles
                # flush by count/time; we assume success since the buffer
                # re-queues on callback failure.
                buffered_payload = {
                    **payload,
                    "_ac_key": key,
                }
                self._buffer.add(buffered_payload)
                success = True
            else:
                write_type = {
                    "LEARNING":     "memory",
                    "MISTAKE":      "memory",
                    "MEMORY":       "memory",
                    "DECISION":     "decision",
                    "RESULT":       "general",
                    "RELATIONSHIP": "graph",
                }.get(category_str.upper(), "general")

                candidate_sources = self.orchestrator.recommended_sources(write_type=write_type)  # type: ignore[union-attr]

                write_both = category_str.upper() in ("LEARNING", "MISTAKE", "DECISION")

                success = False
                saved_to: set[str] = set()

                for src_name in candidate_sources:
                    result = self.orchestrator.save(key, payload, source_name=src_name)  # type: ignore[union-attr]
                    if result:
                        saved_to.add(src_name)
                        success = True
                        if not write_both:
                            break

                # Dual-write: ensure hermes_default also got the record
                if write_both and "hermes_default" not in saved_to:
                    result = self.orchestrator.save(key, payload, source_name="hermes_default")  # type: ignore[union-attr]
                    if result:
                        success = True

        except Exception as exc:
            logger.warning("AutoStorageEngine: orchestrator save failed: %s", exc)
            success = False

        # GH-263: seed the dedup cache ONLY on successful persistence. The old
        # behaviour appended unconditionally, so a failed save was still recorded
        # as "seen" — a corrected retry inside the window then matched the
        # cache and was reported as merged/saved while nothing landed on disk.
        # Only a capture that was actually written (or buffered) becomes a
        # dedup anchor; failures are left out so the next attempt can still
        # persist and report honestly.
        if success:
            self._dedup_cache.append((text, key, _time_mod.time()))

        # GH-263 honest reporting: "reason" names the outcome bucket that the
        # caller can branch on. successful => "written" (fresh capture) or
        # "superseded" (a near-duplicate correction that displaced an older
        # capture); failure => "failed" (persisted=False). The earlier
        # "merged_into_existing" label is retired: it claimed success while
        # dropping the newer text, which is exactly the bug this card fixes.
        reason = "written" if not _dedup_superseded else "superseded"
        if not success:
            reason = "failed"

        return {
            "saved": success,
            "key": key,
            "significance": category_str,
            "reason": reason,
            "outcome_type": outcome_type,
            "importance_score": importance,
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _check_dedup(self, text: str) -> Optional[Dict[str, Any]]:
        """Classify *text* against recent captures inside the dedup window.

        Returns ``{"key": <existing_key>, "identical": True,
        "jaccard": float, "containment": float}`` on a hit, else ``None``.

        ``identical`` is True only when the incoming text is an exact
        (whitespace/case-normalized) re-capture of content already persisted —
        that bucket may be suppressed as a harmless echo. A near-duplicate hit
        (``identical`` False) is a *different* fact (typically a correction) and
        must never be merged away into the older key; the caller persists it
        under a fresh key as ``superseded``. GH-263.
        """
        now = _time_mod.time()

        # Remove expired entries first
        self._dedup_cache = [  # type: ignore[assignment]
            (t, k, ts)
            for t, k, ts in self._dedup_cache
            if now - ts <= self.dedup_window_seconds
        ]

        # Check similarity against remaining entries
        for stored_text, stored_key, _ts in self._dedup_cache:
            ratio = _jaccard_similarity(text, stored_text)  # type: ignore[union-attr]
            containment = 0.0
            if ratio >= self.dedup_similarity_threshold:
                containment = _containment_similarity(text, stored_text)  # type: ignore[union-attr]
                return {
                    "key": stored_key,
                    "identical": self._is_identical(text, stored_text),
                    "jaccard": ratio,
                    "containment": containment,
                }
            # GH-142 option 2: containment OR-gate. A short saved entry fully
            # contained in the incoming text (or vice-versa) scores a low
            # Jaccard (large union) but near-1.0 containment, so we still merge
            # the long-doc case that Jaccard alone would let through.
            containment = _containment_similarity(text, stored_text)  # type: ignore[union-attr]
            if containment >= self.dedup_similarity_threshold:
                return {
                    "key": stored_key,
                    "identical": self._is_identical(text, stored_text),
                    "jaccard": ratio,
                    "containment": containment,
                }

        return None

    @staticmethod
    def _is_identical(text: str, stored_text: str) -> bool:
        """True when *text* is the exact same capture as *stored_text*.

        Normalizes case and collapses internal whitespace so a re-rendered or
        re-emitted line is recognised as identical, while a genuine correction
        (even a single word changed) is *not* identical and must supersede.
        """
        _norm = lambda s: " ".join(s.lower().split())  # noqa: E731
        return _norm(text) == _norm(stored_text)  # type: ignore[arg-type]

    def _is_trivial(self, text: str) -> bool:
        """Return True when *text* is short or contains only trivial word confirmations."""
        # Short text (< 20 characters)
        if len(text.strip()) < 20:
            return True

        text_lower = text.lower()

        # Pre-compiled confirmation patterns (ok/yep/omg at string boundary)
        for pattern in _TRIVIAL_PATTERNS:
            if pattern.search(text):
                return True

        # Standalone trivial words when paired with little to no substantive content
        for word in _TRIVIAL_WORDS:
            if re.search(rf"\b{word}\b", text_lower):
                # Remove stop-words and the matched trivial word from meaningful set
                meaningful = {w for w in re.findall("[a-z]{2,}", text_lower)
                              if w not in _STOP_WORDS and w != word.lower()}
                if len(meaningful) <= 2:
                    return True

        return False
