# MemChorus Behavioral Enforcement Specification

**Status**: Draft  
**Date**: 2026-11-26  
**Version**: 0.1

## Overview

This specification defines an additive layer on top of the existing MemChorus architecture to enforce high-priority behavioral rules (process adherence, truth standard, scope discipline) more reliably than context injection alone.

## Architecture

### New Voice: RuleEnforcementVoice

- Type: `RuleEnforcementVoice`
- Backed by: Same MemPalace instance as the profile (or a dedicated high-priority collection).
- Responsibility: Store, retrieve, and actively check high-tier rules and violation records.

### Enforcement Points

The orchestration engine shall invoke RuleEnforcementVoice at the following decision points:

1. **Pre-action check** (before planning or tool use on high-stakes actions)
2. **Post-action recording** (after significant outcomes or errors)
3. **Context injection** (still performed, but now augmented with enforcement signals)

### Rule Representation

Rules shall be stored as structured records containing:
- Rule identifier
- Description (human + machine readable)
- Severity
- Enforcement mode (warn / block / record only)

### Violation Records

When a violation or near-violation is detected, a `ViolationRecord` shall be created containing:
- Rule violated
- Context at time of violation
- Agent decision
- Outcome
- Timestamp

These records become first-class memories that can influence future recall and enforcement.

## Integration

- RuleEnforcementVoice registers as an additional voice in the MultiVoiceOrchestrator.
- It participates in both recall and the new enforcement hooks.
- Existing voices (MemPalace, HermesDefault) remain unchanged.

## Diagnostics

- `memchorus-doctor` shall gain a `--behavioral-enforcement` probe.
- Violation records shall be queryable via `memchorus-recall` with a dedicated category (`violation`).

## Migration

- Existing high-priority rules (dev process, truth standard) shall be migrated into the RuleEnforcementVoice.
- No data migration from existing voices is required for v1.
