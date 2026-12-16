# Arena and pause controls

## Enter Free Training from the world

1. Open the upper-left game menu. Select **更多** to see **更多功能**, then open **训练场**. On the screen with **专项 / TARGETED** and **自由 / FREE**, choose **自由训练**. Wait for the three squad slots, **预备编队**, and **出战**. This route avoids advancing the story objective.
2. To use a saved squad, open **预备编队** and click **+ SELECT** on the squad card. Verify the yellow border and **SELECTED**, then click **预备出战**. The pencil opens Rename and the portrait opens agent selection. On the deployment screen, verify all three slots in order. The Remielle scenario uses **蕾米埃尔** (Remielle), **菲欧妮** (Phoenix), and **维琳娜** (Velina).
3. Click **出战** at lower right on the confirmed deployment screen. An open **战斗设置** popover can consume the first click. Check whether the popover closed, the deployment screen stayed visible, or loading started before deciding on the next action.
4. After loading, look for the arena, the target's HP bar, the left joystick, the Basic fist button on the right, and the active and reserve portraits at upper left. For the Remielle opener, OD trace can corroborate the available frame with `hud_observed front='remielle' reserves=('phoenix','velina')`. Use fresh portraits after combat switches to confirm outcomes.

## Pause, settings, and resume

- From the arena, the two-bar Pause control just left of the portraits opens the training menu. Check **战况** and the highlighted **训练场** entry. Use the upper-left orange Back arrow here to resume the same encounter. Confirm that the menu disappears and the arena HUD returns. **更换角色**, **退出战斗**, and **重新开始** are different actions. Changing a squad from Pause has not been verified through its full flow. The deployment screen is the verified selection path.
- Record the initial settings before edits. Use the right-side list and scroll to reveal lower rows. `开启` is on and `关闭` is off. Verify the value in a fresh frame after the dropdown closes. Keep the agreed values through a test and restore the recorded values at hand-back.

| Chinese UI | What to verify |
| --- | --- |
| 敌人选择 / 敌人等级 | Enemy and level from the test brief. |
| 敌人是否行动 | Enemy action. Enable it for a test that needs attack cues. |
| 敌人无敌 | Invincibility. Enable it if the approved scenario needs a target to survive repeated cycles. |
| 能否使敌人失衡 | Enemy stagger. Check it when the scenario needs a Chain opportunity. |
| 角色无限能量/闪能/锐能 | Infinite character energy and related resources. |
| 角色无限支援点数 | Infinite Assist Points. |
| 角色无限喧响值 | Infinite Decibels. Verify it separately for a scoped Ultimate test. |

## What the input evidence supports

Local HID and fresh frames demonstrated entry, squad selection, and changing arena settings. A later OD MCP check also demonstrated Resume and Pause from the same Free Training encounter. The operator used one `click_game` on Back, confirmed the combat HUD, then located Pause on that new HUD and used one `click_game` to return to the training menu. Both used a 0.1-second press with `pc_alt=false`. Re-locate each control in the current frame. Two earlier Back acknowledgements left the game paused, so check the screen after every action.

MCP settings changes and cross-process HID release still need live evidence. An HID initialization error stops the run before further clicks. A closed port and an absent helper only show that those processes stopped.

For hand-back, use the OneDragon stop control, or the configured F10 shortcut when verified, and check Idle plus the input-release evidence. Pause the game separately from the HUD. Verify the expected training menu and restored settings before releasing the machine. A GUI-owned cached HID client can stay open in Idle, so distinguish a clean release from the separate question of which process owns the device.
