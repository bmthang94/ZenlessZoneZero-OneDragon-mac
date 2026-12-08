---
name: zzz-od-dev-debug-automation
description: Use to diagnose OneDragon automation that fails, stalls, or behaves unexpectedly during a run, before choosing a fix. Trace the node flow and reproduce screen recognition or OCR with runtime settings.
---

# Debugging OneDragon Automation During a Run

Use **superpowers:systematic-debugging** for its four general phases (read the error, reproduce it, find the root cause, and verify it). Apply the project-specific checks below during diagnosis. Once the failure mechanism is known, use `zzz-od-dev-deciding-a-fix` to choose an intervention. [design.md](design.md) records why these checks exist.

## 1. Identify the process and find its log

Confirm which process handled the failed run before looking for evidence.

- **GUI and OneDragon scheduler** (routine user automation) write to `.log/log.txt` in the project root. Daily rotation produces `log.txt.YYYY-MM-DD`.
- **MCP server** (the daemon that serves `mcp__zzz_od__*`) writes to `.debug/zzz_od_mcp/main_server.log`.

Start with the GUI log for user-reported automation failures. Use the MCP server log for failures in an MCP tool call itself.

In `config/<instance>/app_run_record/<app>.yml`, `run_status` means **0 for never run, 1 for success, 2 for failure, and 3 for running**. Check `daily_run_times` and `weekly_run_times` alongside it. Status 3 can persist after an interruption. Check the live log. Advancing timestamps indicate activity, while a timestamp that stopped long ago points to an interrupted run whose status was never reset.

## 2. Locate the failing operation node

- Read the final node transitions in the log to locate the failure. Search for the actual log format, `节点 X -> Y 返回状态 Z`.
- Count repeated status or action lines over the affected interval. A line repeated thousands of times can signal a stuck loop. Check whether transitions are still advancing through the operation.
- Trace the operation graph from its `@operation_node` declarations and `@node_from` edges. Identify the branch the bot entered and the node that branch should reach.

## 3. Verify screen recognition and OCR in the runtime path

- Match the bot's runtime recognition path. Analysis tools such as `analyze_screen` can use different parameters, including different cropping behavior, and may disagree with the bot on edge cases. Read the runtime code to confirm its parameters or reproduce the result offline with the same settings.
- For an OCR or screen-recognition issue, run an offline script on captured screenshots or test-repository fixtures. Vary the crop order (crop before OCR or run OCR on the full image), match threshold, and region width in combination. Check whether an overly wide region and a loose threshold allow partially overlapping text to match.

## 4. Capture the frame the bot acted on

- Temporarily save a game screenshot at the point where the operation recognizes a screen and is about to dispatch its handler. Gate the capture with `is_debug` so routine runs avoid repeated disk writes. Correlate captured frames with log timestamps and remove the temporary capture when diagnosis is complete.
- Reproduce the case with a standalone script using the captured frames or test fixtures and the same recognition parameters as the runtime. Change the suspected parameter and check whether the failure appears or disappears.
