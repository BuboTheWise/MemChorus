# MemChorus Behavioral Enforcement Requirements

**Status**: Draft  
**Date**: 2026-11-26  
**Related**: MemChorus Philosophy, issues #350–#352

## Problem Statement

Even when technical isolation and recall are working correctly, MemChorus has not produced strong, consistent adherence to core process rules (dev process, truth standard, scope discipline). Agents continue to require frequent external reminders.

The current model of surfacing memories via context injection is too passive for high-stakes behavioral rules.

## Goals

- Make critical process and truth rules **actively enforced** rather than passively available.
- Reduce the need for constant external correction on foundational behaviors.
- Preserve the existing multi-voice architecture and per-profile isolation.
- Remain compatible with weaker local models (BC-250 class).

## Non-Goals (v1)

- Full rewrite of the memory storage layer.
- Replacing the existing recall injection path for factual/learned memories.
- Adding new backends.

## Requirements

### R1: Rule Enforcement Voice
- There shall be a distinct memory voice for high-priority behavioral rules.
- This voice shall be checked **before** significant actions, not only injected into context.
- Violations or near-violations shall be explicitly recorded and surfaced.

### R2: Tiered Recall
- Memory sources shall support priority tiers.
- High-tier (process/truth) memories shall have stronger guarantees around injection and enforcement than standard factual memories.

### R3: Negative Result Publishing
- When an agent violates or nearly violates a known high-tier rule, this event shall be recorded as a first-class memory (not just context).
- These events shall be queryable and visible in diagnostics.

### R4: Semantic Guarantee Preservation
- All new enforcement mechanisms must remain observable. No silent suppression or rerouting of memories is allowed.

### R5: Compatibility
- Existing MemPalace and Hermes Default Memory voices must continue to function without modification.
- The new enforcement layer shall be additive.
