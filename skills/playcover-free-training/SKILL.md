---
name: playcover-free-training
description: Prepare, resume, verify, and hand back Zenless Zone Zero Free Training on macOS PlayCover for OneDragon live tests. Use for Free Training navigation, squad and arena settings, a stuck training pause menu, or the OD MCP to Auto Battle input handoff.
when_to_use: Use when a OneDragon operator needs to set up, resume, or leave a PlayCover Free Training session.
category: workflow
keywords: [PlayCover, Free Training, OneDragon, OD MCP, Auto Battle]
compatibility: macOS, PlayCover, and the OneDragon checkout selected for the live test.
metadata:
  version: "1.0.1"
---

# PlayCover Free Training

## When to use

Use this skill to get a verified training arena ready for an approved test or return it safely afterward. Use the current test brief for preset selection, combat scenarios, and their acceptance criteria. Use the Orca computer-use skill for OneDragon GUI controls.

## Outcome and authority

Prepare offline first. Confirm the worktree and build, read the test brief, identify the target window, and agree on the expected team, enemy settings, and return state. For the CTO's machine, the coordinator gives advance notice, gets fresh permission for this run, and confirms that Knock Knock or any other operator has handed over control. Only the designated Codex Terra live tester operates the desktop or game. Treat a request to plan, document, or package this skill as offline work.

Use the OD MCP for game capture and for game actions covered by the approved test scope. Resolve its current tools from the intended checkout. Use the [arena and pause controls](references/arena-controls.md) to identify the initial state, the intended target, and the next visible state. Use a fresh image after each action. Target the current game image in the coordinate space the tool expects. A success response or HID acknowledgement alone does not establish that PlayCover acted on it.

## Handoff to Auto Battle

1. Get a fresh frame showing the fight HUD and expected active and reserve portraits. Check the agreed training settings in the pause menu before leaving it. When the game starts paused, verify the team after Resume.
2. Resolve the input ownership path before the first action. Stop new MCP input and verify the previous controller has released its keys and buttons before Auto Battle can acquire input. Check GUI readiness on the correct build and preset. MCP and GUI can open separate HID clients. Prior success with a cached GUI client or a clean process exit is insufficient evidence of cross-process release or authentication continuity.
3. Start Auto Battle only after the HUD, previous input release, and GUI readiness are established. A read-only MCP can verify a paused screen but cannot resume it. If the menu stays open after the permitted Back action, record the last observed state and stop. Restart resets the encounter and is outside a Resume action. Use another input path only when the current approval includes it.
4. If the current test needs local authentication, request it when setup allows the dependent action to run immediately. Use visible local authentication and the result callback. When the owner starts the test window after authentication, start the clock on the matching success callback and reserve time for cleanup. Keep credentials out of chat and honor the approved authentication limit. If the owner resumes control, stop sending input immediately and report the observed state.

## Done when

For a setup-only task, show the confirmed training state and settings and report any unverified step. For a live run, collect the requested HUD and trace evidence. Restore the agreed return state after the run. Stop Auto Battle, confirm Idle and input release, pause the game, restore only settings changed for the run, and stop any temporary helpers started for it. If a return control fails, stop using the machine and state what remains visible. Notify the coordinator or owner when computer use ends, before analyzing traces.
