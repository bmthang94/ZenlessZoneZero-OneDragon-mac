# Diagnose PlayCover combat input

Use these checks for timed holds, swaps, and input that fails during Auto Battle. Start at the last proven event in the affected run. When evidence is missing, add a diagnostic at that boundary before changing behavior.

## Correlate one attempt

- Identify the process, preset, platform, target window, and run or attempt ID. Record independent capture and replay provenance. A replay can emit the same messages and reuse a recorded attempt ID.
- Record each relevant transition: handler selected, fresh HUD state and its capture age, gate result with expected and observed values, command write, native down and up when available, acknowledgement, and the subsequent HUD state. Use a monotonic clock for elapsed time. Record which event a deadline is relative to, such as native release. An uninstrumented event is unknown.
- Log changed reasons and actual dispatch attempts. Capture a short debug-only sequence around the failure, including the exact frame the runtime used. An independent recording can establish what the game displayed between runtime captures. Remove temporary frame dumps after diagnosis. Redact account identifiers and unrelated windows before sharing samples.

## Follow the first unproven boundary

| Observation | Next check |
|---|---|
| A wait handler repeats, or a selected action never reaches the controller | Check the predicate, its source and age, handler transitions, and the exit from the wait. Look for opener flags that exclude the normal fallback. Distinguish an unset or stale state from a confirmed negative. |
| The control is visible but recognition or dispatch rejects the frame | Replay the actual crop, mask and threshold on the runtime frame and independent frames. Include locked, opposite-side and similar prompts. Compare capture, queue, recognition and dispatch ages to locate the delay. |
| The cursor moved but the native command write is absent or unknown | Log the final gate that returned early, including cancellation, locks, window identity, bounds, focus, cursor and deadline as applicable. Compare planned and reported coordinates in the same coordinate space. A read-only window probe can reproduce destination rejection while combat is paused. |
| The wake time is in range but down is late or absent | Timestamp individual viewport, focus and other preflight checks, then command write and native down. Replay with the measured delays, especially across the target time. Preserve an accurate final check of destination, cancellation and the deadline. |
| Native acknowledges but the transition is missing | Check what the protocol acknowledges, then compare an independent recording with the runtime's post-input detection. Verify the actual Agent, prompt, bar or target-state transition expected by the next step. Investigate the confirmation predicate when the recording already shows the transition. |

## Verify the boundary

Replay the same frames or measured timeline through the real handler, matcher and controller with device output intercepted where possible. Include the closest invalid cases, such as a stale frame, a wrong or replaced window, a locked control, an interruption, or an attempted duplicate. Check that the original mechanism reproduces before the change and that the corrected path emits only the intended action. Report replay and live results with their provenance. Claim game acceptance only after the expected game transition is observed in the same live attempt, and run live input only within the approved test scope.
