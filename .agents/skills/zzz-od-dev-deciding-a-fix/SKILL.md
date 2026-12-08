---
name: zzz-od-dev-deciding-a-fix
description: Use when a reported bug's failure mechanism is known and you need to decide where to intervene, how far to trace the cause, or which workaround or permanent fix to choose. Use systematic debugging first when the failure mechanism is still unknown.
metadata:
  version: "1.1.0"
---

# Deciding a Fix

Trace the chain of causes and choose where to intervene. Use the five steps below to produce a repair decision that others can review. [design.md](design.md) records the rationale and a worked case.

## When to use it

Use this skill to choose among fixes once you can explain the failure mechanism. Use `superpowers:systematic-debugging` to diagnose an unknown failure and `superpowers:brainstorming` to design a new feature.

## Workflow

**0. Confirm the failure mechanism.** Explain how the failure occurs. If you cannot, return to systematic debugging.

**1. Map the causal chain** using root cause analysis, Five Whys, or a fault tree. Trace the symptom through its immediate cause, failure mechanism, package, system, upstream code, process, and upstream fix status as applicable. Consider each link a possible intervention point. Trace the chain as far as needed to find a layer you have both the authority and the ability to fix.

**2. Assess impact and control.** Mark the links you can change. A failure that affects all users or sits on the main dependency path requires a fix that users receive without taking action. A documented workaround can be acceptable for an isolated environment.

**3. Generate candidate fixes.** Propose a fix for each feasible intervention point. Options can include adding a system dependency, pinning a version, replacing an implementation, removing a problematic call, documenting a workaround, or proposing an upstream change when permitted.

**4. Verify assumptions and compare trade-offs** with a trade-off matrix or Pugh matrix. Record three things for each candidate.

- **Prerequisites.** Distinguish facts from assumptions and test each material assumption with the smallest check that can disprove it. Inspect the build artifact, run the parser, or search the entire repository where relevant.
- **Trade-offs.** Compare cost, risk, reversibility, and whether the candidate is temporary or permanent.
- **Upstream fix status.** Find out whether upstream has fixed it, a release is pending, or the behavior is intentional. Use that status to tell whether a workaround has a clear end condition or would defer the problem indefinitely.

**5. Verify against the failure hypothesis.** Define the observable condition that proves the failure and check whether it recurs after the intervention. A passing run on a developer machine can depend on system resources that users lack. Check the specific path or behavior that failed.

## Compare interventions for timed input

When a timed action has a verified failure, replay the measured timeline before changing the scheduler or widening a window. Compare interventions at the failing boundary. For example, when redundant viewport and focus reads consume the remaining time, test moving expensive preparation earlier and retaining a cheap final destination and cancellation check. Compare the same replay before and after, including replaced windows, interruption, an expired deadline and duplicate input. A simulated down or acknowledgement verifies dispatch. Use a same-attempt HUD change for a claim that the game accepted it.

## Quick reference

| Step | Method | Question |
|---|---|---|
| 0 | Entry check | Can you explain how it fails? |
| 1 | Root cause analysis / Five Whys | Where can you intervene, and which points can you change? |
| 2 | Impact analysis | Who is affected, and who has authority to fix it? |
| 3 | Intervention selection | What fix corresponds to each feasible intervention point? |
| 4 | Trade-off matrix | Have you checked the assumptions and the upstream fix status? |
| 5 | Hypothesis-driven verification | What observable condition indicates failure, and does it still occur? |

## Common mistakes

- Adopting a fix suggested in an issue before checking its assumptions.
- Stopping at a missing file and overlooking an upstream fix when deciding whether a workaround is temporary.
- Treating a successful run as proof without checking the original failure mechanism.
- Assuming a call has only one consumer without searching for other callers.
