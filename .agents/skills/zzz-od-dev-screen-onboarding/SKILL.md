---
name: zzz-od-dev-screen-onboarding
description: Use when given a Zenless Zone Zero screenshot of a screen to document or model in OneDragon.
---

# Onboard a Game Screen

Use recognition results, visual inspection, documentation, gap analysis, and targeted modeling in that order. Decide first whether the work covers one screen or a multi-activity application.

## Tools and scope

- Call the MCP tools directly, including `mcp__zzz_od__analyze_screen`, `upsert_screen_area`, and `delete_screen_area`. If the connection is stale, ask the user to reconnect with `/mcp`.
- Change screen areas through `upsert_screen_area` or `delete_screen_area`. Their `save_screen` path updates per-screen YAML, rebuilds `_od_merged.yml`, and reloads it. Manual changes to YAML or template directories can leave the daemon using stale data.
- Use the game docs for game mechanics, keys, and routes, including `docs/game/screens/地图.md`, `docs/game/screens/3D地图.md`, and `docs/game/gameplay/`. Follow the checkout's local instructions for platform-specific capture and input.

## Choose the scope

Use application-wide onboarding when an app orchestrates at least three activities with separate screens and a return loop. Document the entry and each activity screen independently, or group substates under one parent. Document orchestration, branching, and the return loop in `docs/develop/zzz/application/<app>.md`. Use `zzz-od-dev-gameplay-onboarding` for activity goals, resources, and loops. For delegated cross-screen operations, record the point of departure in the screen doc and the orchestration in the development doc. For a single screen or standalone app, use steps 1–6.

## Use three sources

1. Inspect the screenshot with `analyze_screen` and vision.
2. Read `area_list` in `assets/game_data/screen_info/<screen_id>.yml`. It includes modeled areas absent from the current frame. Fields such as `text`, `template_id`, `pc_rect`, `goto_list`, `pc_alt`, and `gamepad_key` identify elements, actions, and destinations.
3. Read the app or operation code under `src/zzz_od/application/<app_id>/`. Trace its `@operation_node` graph and calls to `round_by_find_and_click_area` and `round_by_goto_screen`.

Reconcile documented interactions and transitions with the area list and code. Record unseen substates based on the modeled areas and transitions, and mark their live snapshots as pending. When documenting an old app or working after a major game update, check whether the current client still has the tabs, buttons, and flows the code assumes. Document discrepancies and check the official release notes for the version that changed them. If a placeholder handler returns `未开启` without running the obsolete operation, record that the operation needs rewriting.

## Capture intermediate screens manually

A running app or a single `run_operation` can automatically dismiss intermediate screens before `capture` sees them. Read the operation's node sequence and reproduce it one input at a time with `click_game`, `key_tap`, or `drag` and a capture per step. Stop at dialogs the operation would dismiss. Use `run_standalone_app` or `run_operation` to reach the destination or validate the flow.

### Reproduce transport and movement

- Same-map transport may retain the agent's previous facing direction. When an operation assumes the default direction, transport to another map and then return to reset it.
- Read the node chain for `turn_to_angle`, `move_w`, `press_time`, and the exact interaction target. Match the operation's movement duration when reproducing it with `key_tap w`. If the landing point is already in interaction range and the operation has no move, stay there.
- If `run_operation Transport` opens the map but repeatedly fails to select a destination, check whether the map was explored and the waypoint unlocked. Correlate the screenshot with the timeout node and OCR logs. Choose an unlocked activity if the waypoint cannot yet be reached.

### Allow animations to settle

Low-level input calls do not include the operation round's `success_wait`. Wait before capturing and allow movement to finish before interacting. Typical starting delays are about one second after clicking or moving, one to two seconds after interacting, and half a second after Escape or dragging. If the interaction requires holding F, pass a positive `press_time` instead of a short tap.

### Conditional substates

For states that depend on resource consumption, elapsed time, or randomness, archive the accessible core states and mark the remaining states as pending their conditions. Ask the user to enter a state that needs game conditions they can set. Capture it when those conditions recur.

## 1. Run objective recognition

Call `analyze_screen(screenshot=...)` with an absolute path or a filename in `.debug/images`. Keep all three outputs.

- `screens[].screen_name` and `is_precise` identify precise, fuzzy, or absent matches.
- `screens[].areas` gives matched area names, `text` or `template` type, text or `template_id`, confidence, and position.
- `ocr_texts` contains the full OCR output, including noisy or dynamic text. Retain it alongside area matches even when text overlaps.

## 2. Inspect the image with vision

Use `analyze_image` or another multimodal tool on every screenshot. OCR and area matches can miss icons, layout, selection markers, overlays, and visible orientation cues. Retry a failed vision call with a new capture or upload before documenting the frame.

Use the user's hint to ask about common controls and state text for that type of screen. Otherwise ask about layout, controls, text, icons, and overlays. Separate visible controls from displayed information. Ask for objective details such as labels, coordinates, colors, highlights, or triangles. Infer the state and action from the operation logic. For example, during `choose_period`, the `提前收获` button identifies an active dispatch. A displayed duration alone can be a time-selection preview.

For interaction range, check for `>` and `<` around a label, as in `> 狮耶 <`. OCR can omit the markers, so ask vision to look for them. If the NPC name is visible and the app expects an interaction at that location, try the interaction before moving. Check the resulting screen because the F hint and actual target can differ. In the third-person chase view, seeing the agent's back can mean the agent is facing the destination. Resolve orientation with the OCR interaction prompt and actual interaction result.

## 3. Document the screen

For a standalone screen, add `docs/game/screens/<name>.md` using an English snake_case filename without special characters, retain the exact Chinese `screen_name`, and add a line to `docs/game/screens/README.md`. For a modal or substate, add its entry, exit, interactions, and snapshot to the parent doc.

Document stable screen facts. Keep test results in `zzz-od-test`, bug and repair history in commits or PRs, and open questions, current modeling gaps, and volatile details in Notes. Check that each descriptive statement is about the screen itself.

Include these sections and fields.

- Frontmatter has `screen_name`, `appears_in: [gameplay_name...]`, `last_updated` (the verification date), and `source_image`. A temporary baseline name is acceptable until archival. Then use the test repository's relative path `screens/<screen>/<state>.webp`.
- **When it appears and how it transitions.** Give entry conditions, preceding screens, and the actions that reach each next state. For multiple substates, give an entry and exit for each.
- **Recognition features.** Record stable text and icon anchors. Flag version numbers, progress, announcements, and other dynamic values.
- **Interactive elements.** Record buttons, inputs, and icons. Mark graphical controls that need templates or CV.
- **Recognition snapshot.** Include the matched screen and `is_precise`, the area table with name, type, text or `template_id`, confidence and location, and full OCR. Under the level-two heading, give each substate a numbered level-three heading with its source image, such as `### N. Substate (source_image)`.
- **Notes and open questions.** Record `screen_info` gaps, false-match risks, unresolved questions, how to detect changes, and unstable details.

## 4. Analyze gaps

Compare matched areas with the controls and recognition anchors.

- A high-confidence match indicates an area is already modeled.
- If `is_precise=False` and unrelated areas matched, record the false-match risk and consider tightening criteria or adding a precise anchor.
- For `screens=[]`, first check for a generic loading or dialogue screen. A black frame with a lore tip or a bottom dialogue panel with `好感度标题` can identify a known structure without an exact screen match. Otherwise record a missing screen definition.
- Model interactive elements that have no corresponding area.

## 5. Model graphical controls

OCR usually covers text buttons. Use templates for graphical controls and state indicators such as selected radios, checkboxes, and collapsed ▽ or expanded △ controls. Use one template per state and verify it at an appropriately high threshold, such as 0.9.

1. **Locate the control.** For circles, use `cv2.HoughCircles` and sweep `param2` and radius for stable detections. For other shapes, use contours and circularity `4πA/P² > 0.7` where suitable, or threshold by color. Cross-check the detections.
2. **Crop the template.** Use `TemplateInfo` and follow the existing `raw.png`, `mask.png`, and `config.yml` layout. A circular template uses `template_shape: circle`, `auto_mask: true`, and a `point_list` with its center and a point on its edge. Use the original PNG as `screen_image` because artifacts in a lossy archive can reduce matching confidence in small crops.
3. **Register the area.** Use `upsert_screen_area(screen_name, area_name, pc_rect=[x1,y1,x2,y2], template_sub_dir, template_id, ...)`. Use the Chinese functional area name and an English snake_case template ID. Expand the template bounding box by 10 px per side, clamp to the 1920×1080 frame, and avoid overlap with neighboring controls.
4. **Verify.** Rerun `analyze_screen` and confirm that the new area matches with high confidence.

## 6. Archive representative captures

Archive one stable full-screen image per screen or substate as `zzz-od-test/screens/<screen_name>/<state>.webp`. This is the test repository's root `screens/` directory. `conftest.load_screen` resolves `Path(__file__).parent.parent / 'screens'` from `test/conftest.py`.

- Wait for animations to finish. Recheck the capture with `analyze_screen` and keep frames where the key text or `id_mark` areas needed by tests are visible and match.
- Include distinct substates that drive different branches. Use readable filenames such as `游历-派遣中.webp` or `ready.webp`. Replace punctuation such as colons in screen folder names with underscores, as in `警告_游戏前详阅`.
- Read the node's return behavior before writing assertions. Successful `round_success` and `round_by_find_area` branches can be checked with `is_success`. For `round_wait` or `round_retry`, assert the expected `status`. See `docs/develop/testing/README.md` for the return-type guidance.
- Use native 1080p at WebP quality 90. The project's checks found it suitable for full-screen OCR and template matching. Keep original PNGs for template crops and avoid resizing.
- Use the bundled converter from the repository root with `python .agents/skills/zzz-od-dev-screen-onboarding/convert_to_webp.py <png-file-or-directory>`. It keeps the PNGs and supports non-ASCII paths with `cv2.imencode` and `ndarray.tofile`.
- Before replacing, deleting, or renaming existing WebPs, search the test repository for fixture references. If a fixture is in use, choose a different state filename or update its test references first.
- After archiving, update frontmatter and substate headings to the full test-repository-relative `screens/<screen>/<state>.webp` paths. Document the archive directory without a capture count that can go stale.

## Final checks

Use the area tools so the template files, screen YAML, merged cache, and daemon stay synchronized. Verify stable recognition anchors and cover graphical controls with CV or matching templates.
