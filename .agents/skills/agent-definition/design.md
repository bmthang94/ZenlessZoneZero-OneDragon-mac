# Agent definition design notes

## HSV collection

A single screenshot is insufficient to choose HSV bounds. Antialiasing, effects, brightness, and gray empty-state pixels alter a resource's appearance. Sample continuously from actual gameplay before setting the range.

The collector belongs in `agent-definition` because it calibrates state templates and `AgentStateDef` colors. Keeping the one-off calibration entry point in the skill keeps runtime code focused.

The collector reads regions and `mask.png` from the templates. Coordinate changes automatically apply, and the same collector supports different agents, squad sizes, and positions.

The script stores sets of HSV channel values per state in memory, then prints consecutive values as ranges. This supplies the main calibration ranges without writing per-pixel data or debug files.

Remielle used `hsv_color=(150, 255, 255)` and `hsv_color_diff=(30, 255, 200)`, giving H 120–179, S 0–255, and V 55–255. Hue distinguished the resource, and S and V needed room for display variation. The lower V bound still excluded the dark background. Use these values as evidence for that calibration only.

The controller initialized by `ZContext` honors the current instance's screenshot method and window title. The collector sends no mouse, keyboard, or controller input.
