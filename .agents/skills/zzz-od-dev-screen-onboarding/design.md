# Screen onboarding design notes

## Motivation and scope

Building `docs/game/` and maintaining `screen_info` repeatedly requires analyzing, documenting, and modeling screenshots. The first trial, on the `打开游戏` screen with four icon buttons at the bottom right, established a repeatable workflow.

The skill covers offline analysis, screen docs, and template and area modeling. Runtime screen matching belongs to the framework. Use gameplay documentation for cross-screen mechanics and separate procedures for adding or deleting entire screen definitions.

## Decisions

1. **Use recognition and vision before documentation, then model observed gaps.** The recognizer and a person see different details. Checking both plus the modeled areas makes known and missing elements explicit.
2. **Guide vision with the user's hint.** Ask about the typical controls and state text for that screen type. A generic prompt missed important elements.
3. **Model graphical controls.** OCR returned only a fragment resembling `C` from the four circular buttons on `打开游戏`. Traditional CV locates controls, `TemplateInfo` crops them, `upsert_screen_area` registers them, and a fresh analysis verifies them.
4. **Use MCP directly and keep area mutations in CRUD.** The MCP tools were already available when a `streamablehttp` client was written unnecessarily. A separate manual edit to `enter_game.yml` and a template-directory rename omitted `_od_merged.yml`. The daemon loaded the old cache and reported a missing template. `save_screen` keeps both YAML forms synchronized.
5. **Keep three recognition outputs.** The screen match, area matches, and full OCR answer different questions. The `同意隐私政策` area's recorded text was incomplete during testing. Overlap is expected.

The shared source is `skills/zzz-od-dev-screen-onboarding/`. The original Windows layout uses a local junction under `.claude/skills/`. The package uses the project development namespace and includes `SKILL.md`, this design record, and the bundled converter.

## Lessons from live onboarding

- **July 6, substates and transitions.** The logout dialog is a modal under `打开游戏`. The account-confirmation case showed that each multi-state screen needs entry and exit actions, such as loading → ready → modal → account confirmation.
- **July 6, icons and rectangles.** Collapsed ▽ and expanded △ each matched their own template at 1.0 and did not cross-match at a 0.9 threshold. Selected radio buttons follow the same method, with modeling pending at the time. The screen editor describes rectangles as slightly larger than templates, so templates were standardized at 10 px padding per side in place of earlier 7 px or asymmetric values.
- **July 6 and 14, snapshot headings.** Numbered `###` headings under the recognition snapshot make six or more substates easy to scan. The earlier `####` level triggered markdownlint MD001.
- **July 11, consult three sources.** `normal_world_basic.yml` already defined the coordinate-only `按钮-菜单`, which recognition did not return. The email area list and application node chain exposed navigation that screenshots alone could not establish. Doc controls and transitions now align with the area list and code.
- **July 12, retry vision failures.** Skipping a vision HTTP 400 during scratch-card capture missed layout details and contributed to treating the newsstand as a separate screen instead of an overworld substate.
- **July 12, capture step by step.** Full runs consumed intermediate scratch-card, disc-dismantling, engagement-reward, and City Fund screens. Capture after each manual operation and pause at intermediate dialogs. Same-map transport kept the old facing direction. An out-and-back transport reset it.
- **July 12, wait after input.** `click_game`, `key_tap`, and `drag` bypass `success_wait`. Immediate capture after F showed the previous screen. Scratch card also needed a brief delay after movement (issue #2405) and a hold such as `press_time=0.2` for F. The MCP tool descriptions gained timing guidance without a new parameter.
- **July 12, check waypoint unlocks.** Two Transport attempts to `吼吼饼铺` in `布亚斯特城区` timed out after about 88 seconds at `执行传送`. The user had not explored the district or unlocked the waypoint. OCR, loading, naming mismatches, and timeouts can look similar, so use both the screen and server logs to confirm.
- **July 12, assert returned status correctly.** `trigrams_collection` copied a scratch-card `is_success` test. Its `get_trigram` returns `round_wait(status='卦象集录')`. Full-image and cropped WebP OCR both recognized the label and `match_word_list_by_priority` matched it. The assertion was the failure. The general rule is recorded in section 3 of `docs/develop/testing/README.md`.
- **July 12, chase camera orientation.** Vision reported that the agent was facing away from the `随便观` entrance when the visible back meant the agent was facing forward in that chase view. Use the actual interaction prompt and outcome for this scene. Other camera setups can differ.
- **July 12, recognize generic structures.** Interacting with `狮耶` produced `screens=[]` because NPC dialogue and loading screens can lack fixed text. Recognize the lower dialogue panel and `好感度标题`, or the loading structure and lore tip, by layout.
- **July 13, capture for fixture use.** Archive stable frames, match key areas before archival, capture each tested substate, and use readable filenames. Transitional frames or missing anchors make fixtures unreliable.
- **July 13, match the operation's movement.** Walking 2.5 seconds after transport overshot the `随便观` interaction. `SuibianTempleApp.goto_suibian_temple` has no movement in that location, while `coffee` and `random_play` use `turn_to_angle` and `move_w` for one second at `POINT_1`. Read the app and check the prompt before moving.
- **July 13, inspect interaction markers.** `> 狮耶 <` marks an in-range target even when OCR drops the triangles. Blindly walking another 0.5–2.5 seconds overshot it. Ask vision to look for markers and compare against the expected position.
- **July 15, single operations also consume intermediate screens.** `run_operation Transport` clicked through the automatic-entry confirmation before capture. `goto_suibian_temple` itself has no `controller.interact` or `key_tap('f')`. It OCR-clicks `确认` and `领取收益` and runs `check_and_update_current_screen`. Interacting with `狮耶` was a manual reproduction step.
- **July 15, use vision for observable details.** Vision read `剩余20时00分` and inferred `制造区2` was dispatched. That was the time-selection preview. The code detects `提前收获` and returns `already_dispatch` for an actual active dispatch. Instance selection also uses name markers that OCR missed.
- **July 18, document orchestration separately.** `随便观` has seven or more activities, each with independent screens and an entry-return loop. Use application-level documentation for at least three activities. Document screen departures for delegated operations and their orchestration separately. A materials shortage in `饮茶仙` delegates to `CraftDispatch` and opens `制造坊`.
- **July 18, compare old code with the live client.** Version 2.5 removed the `百通宝` and `云纹徽` tabs, leaving `德丰珍宝`. `SuibianTemplePawnshop.goto_omnicoin` and `goto_crest` still tried the removed tabs. `handle_pawnshop` returns `未开启` before invoking the obsolete operation. The official update notes confirmed the version.
- **July 18, ask for help with conditional states.** Expedition maturity, missing tea ingredients, a full held-item limit, and rare refreshes cannot always be reproduced in one session. The user supplied four pending screens. Archive core states first and mark the rest pending.
- **July 18, avoid screenshot counts.** One doc said 22 WebPs and the README said 11 after the archive had reached 37. Link to the archive directory.
- **July 19, check references before replacing fixtures.** In the `式舆防卫战` archive, three old images duplicated a new capture and one was renamed from `战斗结束.webp` to `挑战结果-下一防线.webp`. Searches confirmed that the changed images were unreferenced. Use a new state filename or update tests for a referenced capture. An unrelated glob missed files through a Windows junction in the same review, so inspect the actual package directory.
- **July 19, use a complete relative `source_image` path.** Temporary `.debug/screenshot_xxx.png` names are cleared and bare basenames such as `选关主界面-3of5.webp` are ambiguous across screens. The agreed reference is `screens/<screen>/<state>.webp` in frontmatter and substate headings. Q90 works for full-screen recognition in observed cases. Recapture PNG when a new template crop needs one. Local `.debug` images are not shared, so the archive contract uses the fixture path for provenance.
- **Bundle and call the WebP converter directly.** PR #2300 review found that pointing to `design.md` for the command led an agent to write duplicate logic. The bundled script converts one file or a directory at q90, retains PNG, and uses `cv2.imencode` plus `ndarray.tofile` for Windows paths with Chinese characters.
- **July 28, keep screen docs about screen facts.** During Lost Void failure-screen onboarding, pass reports, past bug fixes, and exploratory notes obscured the layouts and transitions. Screen docs now keep test results in the test repo and fix history in commits or PRs. Open questions and modeling gaps belong in Notes. The Lost Void screen doc was cleaned up accordingly.

## Follow-up

- Consider serial batching for multiple updates to one screen. Each save must complete before the next to avoid write contention. This was still pending when recorded.
- Collect common controls by screen category, CV criteria for further shapes, and recurring `screen_info` gaps.
