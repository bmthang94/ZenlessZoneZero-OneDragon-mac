# zzz-od-dev-character design notes

## Scope

Cover the four parts of adding an agent to Auto Battle: the agent definition, avatar templates, state templates, and Auto Battle YAML. Keep game-specific keys, coordinates, and mechanics in the game documentation. Refer to `agent-auto-battle-config` for detailed YAML syntax.

## Decisions and rationale

### Prefix agent-specific states with the agent name (August 2026)

While adding `希格莉德`, `AgentStateDef('巡空枪势', ...)` and the YAML expression `states: "[巡空枪势]"` failed to match. Updating the definition to `希格莉德-巡空枪势` and the YAML expression to `[希格莉德-巡空枪势]` restored detection in testing.

Auto Battle shares a single state namespace across agents. Unprefixed names can collide with another agent's states or fail to resolve in YAML. Existing agent-specific states include `简-萨霍夫跳` and `雅-落霜`.

Use the `角色名-状态名` form for any state that belongs to one agent's mechanics. References in `states` and `interrupt_states` must match exactly. Shared states such as `前台-能量` and `按键可用-x` use their existing names without an agent prefix.

### Match `connect_cnt` to the detection region

The initial `希格莉德` template sampled one pixel but used `connect_cnt=5`. The region could never reach the connected-area threshold, so the state never triggered.

Keep `connect_cnt` at or below the largest contiguous area of matching pixels possible in the detection region. Use 1 for a region of only a few pixels when one matching pixel is sufficient.

### Sample colors in the framework's color space

The original local sampler used `cv2.COLOR_BGR2HSV` while the framework's `filter_by_color` uses `cv2.COLOR_RGB2HSV`. Swapping the red and blue channels produced incorrect hue bounds. Ensure the sampled image is in RGB, then use the same `COLOR_RGB2HSV` conversion as the framework before choosing `hsv_color` and `hsv_color_diff`.

### Read coordinates from the template configuration

Use the state template's `point_list` in `config.yml` as the detection region when calibrating or verifying colors. Sample that 1080p region directly.

## Version history

- 1.1.0 adds the state-name prefix convention, the `connect_cnt` threshold rule, color-space guidance, and this design record.
