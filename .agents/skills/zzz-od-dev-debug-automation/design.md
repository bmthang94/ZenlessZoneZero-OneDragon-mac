# zzz-od-dev-debug-automation design notes

## Motivation

The investigation of a stuck common-choice screen in Lost Void exposed several project-specific pitfalls. The GUI and MCP server write separate logs, the analysis and runtime recognition paths can disagree, OCR parameters can be easy to miss, and `run_status=3` is ambiguous. Record these checks so they can be reused alongside `superpowers:systematic-debugging`.

## Scope

- Cover the checks specific to diagnosing a running OneDragon automation job. Find the correct log, locate the node, validate recognition, and capture evidence.
- Use `superpowers:systematic-debugging` for the general four-phase debugging workflow, `zzz-od-dev-deciding-a-fix` for choosing a fix after diagnosis, and the game documentation for game behavior.

## Decisions and rationale

- Keep the diagnostic method in the skill and game-specific facts in documentation, following the division in `doc_organization`.
- Build on `superpowers:systematic-debugging`. The project's development skills add project-specific checks, as described under Direction A in the harness README.
- Keep implementation details such as `crop_first`, the 940 px rectangle, and the PP-OCRv6 migration PR in this design record. Rule 4 of the skill guide reserves `SKILL.md` for reusable methods. Those values came from one incident and may differ in a new case.
- The draft proposed collecting samples in a separate instance. The owner considered that optional because one or two extra `run_record` entries in the main instance were usually acceptable. The skill omits it.
- **GREEN verification is pending.** The skill guide classifies this as a methodology-based skill and allows skipping the RED baseline. During the next real automation failure, check whether these instructions make the investigation more systematic. Revise missing or impractical checks based on that run.

## Case study: Lost Void stalled on common-choice recognition

**Symptom.** The user reported that all recent Lost Void runs had failed.

**Analysis tool and runtime disagreed.** The `analyze_screen` MCP tool matched `通用选择`, but the bot did not. The tool used `crop_first=False` (OCR the full image and filter the result). The runtime followed `check_and_update_current_screen` → `is_target_screen` → `find_area_in_screen` with `crop_first=True` (crop the rectangle before OCR). After the PP-OCRv6 migration (PR #2415), OCR on the 940 px-wide `按钮-确定` rectangle `[466,758,1406,977]` missed `确定`. The missing `id_mark` prevented the screen match and stalled the run. This led to check 3.

**PP-OCRv5 introduced a false match.** Switching to PP-OCRv5 temporarily reduced missed detections. The wide rectangle and `lcs_percent=0.5` then let overworld text `以太稳定` match `确定` at an LCS score of 0.5. Together with TAB, this misclassified the overworld as `通用选择`. `LostVoidChooseCommon` received an empty title and looped. After 12 clears, the live run stalled for about two hours in front of the NPC `玛琳` during `挚交会谈` and logged `fallback:none` 2,101 times. This led to checks 2 and 3.

**Capture and reproduction.** An `is_debug`-gated `save_screenshot` call at the `handle_interact` routing node captured the actual choice screens. An offline sweep of crop order, LCS threshold, and rectangle size isolated the cause. The rectangle was tightened to `[855,795,1165,975]` and the LCS threshold raised to 0.7. This led to check 4.

**Process and log mix-up.** The initial investigation searched only `.debug/zzz_od_mcp/main_server.log`. The user had run through the GUI and OneDragon scheduler, so the relevant evidence was in `.log/log.txt`. This led to check 1.

## Follow-up ideas for framework maintainers

1. Add a watchdog for routing nodes such as `handle_interact` that use `round_retry`. After repeated attempts without progress, save a diagnostic screenshot and log both the current and expected screen.
2. For exact screen matches, log which `id_mark` entries matched, their actual OCR values, and confidence. The current matched-screen log does not explain the match.
3. Add a `screen_info` lint check for wide text `id_mark` rectangles paired with low `lcs_percent`, since that combination increases false matches.
4. For OCR model migrations, run the `test_get_match_screen_name` fixture suite with both models to catch recognition regressions.

## Case study: Remielle's PlayCover opener

The same apparent missing click had different verified causes across runs. The initial HUD region missed a full bar. In the portrait-based swap, the window was visible in a recording but stale by the time the handler could use it. After switching to a release-relative click, one run stopped at a one-pixel cursor discrepancy and another passed that check but missed the deadline because expensive window queries ran twice. A later in-window refusal was reproduced with a PlayCover title-bar surface above the game window.

The first live click that reached the game still exposed a separate post-click failure. Phoenix entered and the reserve bar drained, but OneDragon's recognition region missed the fill. The next switch was separately blocked by a crop that cut off six pixels of the right arrow template. Replay proved the recognition failure and checked locked, opposite-side and Assist controls before a live run confirmed the ordinary-Special opener through Velina. The EX variant had replay evidence only at that checkpoint.

The reusable lesson is to measure the first unproven boundary in one correlated attempt. A cursor position, pipe write, native acknowledgement, and HUD change answer different questions. Keep the case's timing values and tolerances out of the diagnostic recipe. The PlayCover reference holds the reusable trace and probes.
