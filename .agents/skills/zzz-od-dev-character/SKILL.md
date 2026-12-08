---
name: zzz-od-dev-character
description: Use when adding a playable agent to OneDragon Auto Battle. Covers agent registration, avatar and state templates, per-agent state names, and dispatcher and rotation integration.
metadata:
  version: "1.2.0"
  author: OneDragon-Anything
  tags: "zzz, agent, character, auto-battle, development"
---

# Adding an Agent to Auto Battle

Register the agent in `AgentEnum` and add avatar templates to make it recognizable. For full Auto Battle support, also define its unique states and state templates, then add combat YAML.

## 1. Define the agent

Edit `src/zzz_od/game_data/agent.py`.

### 1.1 Available enums

Specialties

```python
AgentTypeEnum.ATTACK   # Attack
AgentTypeEnum.STUN     # Stun
AgentTypeEnum.SUPPORT  # Support
AgentTypeEnum.DEFENSE  # Defense
AgentTypeEnum.ANOMALY  # Anomaly
AgentTypeEnum.RUPTURE  # Rupture
```

Damage types

```python
DmgTypeEnum.ELECTRIC
DmgTypeEnum.ETHER
DmgTypeEnum.PHYSICAL
DmgTypeEnum.FIRE
DmgTypeEnum.ICE
DmgTypeEnum.WIND
```

Rarity

```python
RareTypeEnum.S
RareTypeEnum.A
```

### 1.2 Register the agent

```python
class AgentEnum(Enum):
    MY_AGENT = Agent(
        'my_agent',                  # Globally unique agent_id in snake_case
        '中文名',                     # Chinese name shown in the game
        RareTypeEnum.S,
        AgentTypeEnum.ATTACK,
        DmgTypeEnum.FIRE,
        ['my_agent'],                # Avatar IDs in template_id_list
    )
```

Include every skin or UI-specific avatar in `template_id_list`.

```python
['my_agent', 'my_agent_skin_name']
```

`Agent.template_id` switches at runtime based on the skin configuration. Preserve that selection when adding a skin.

## 2. Add avatar templates

Avatar templates identify teammates, Chain Attacks, Quick Assists, and agents on other screens.

| Directory under `assets/template/battle/` | Purpose |
|---|---|
| `avatar_1_<template_id>/` | On-field avatar |
| `avatar_2_<template_id>/` | Off-field avatar |
| `avatar_chain_<template_id>/` | Chain Attack avatar |
| `avatar_quick_<template_id>/` | Quick Assist avatar |

Follow the layout of existing templates. A directory usually contains the following files, and its ID must match `Agent.template_id_list`.

```text
mask.png
raw.png
```

| Other template path | Purpose |
|---|---|
| `assets/template/hollow/avatar_<template_id>/` | Hollow screen avatar |
| `assets/template/predefined_team/avatar_<template_id>/` | Preset squad avatar |

Add the templates needed for each screen where recognition is required.

## 3. Define agent states

Put agent-specific resource bars, stacks, and special states in `Agent.state_list`.

```python
MY_AGENT = Agent(
    'my_agent',
    '中文名',
    RareTypeEnum.S,
    AgentTypeEnum.ATTACK,
    DmgTypeEnum.FIRE,
    ['my_agent'],
    state_list=[
        AgentStateDef(
            '中文名-资源名',
            AgentStateCheckWay.FOREGROUND_COLOR_RANGE_LENGTH,
            template_id='my_agent',
            hsv_color=(0, 255, 255),
            hsv_color_diff=(30, 80, 80),
            max_length=120,
        ),
    ],
)
```

### 3.1 Common `AgentStateDef` parameters

| Parameter | Meaning |
|---|---|
| `state_name` | Name registered with the Auto Battle state system. Prefix agent-specific names with the exact in-game agent name and a hyphen, as in `希格莉德-巡空枪势`. Reference the full prefixed name in Auto Battle YAML. |
| `check_way` | Detection method |
| `template_id` | Template under `assets/template/agent_state/<template_id>/` |
| `lower_color` / `upper_color` | RGB range |
| `hsv_color` / `hsv_color_diff` | HSV center and per-channel tolerances |
| `connect_cnt` | Connected-component or pixel-count threshold |
| `split_color_range` | Range that splits a resource bar containing gaps |
| `max_length` | Full bar length or maximum value |
| `min_value_trigger_state` | Minimum trigger value. Zero can clear or record a zero state. |
| `template_threshold` | Template matching threshold |
| `clear_on_zero` | Whether detecting zero clears the state |

### 3.2 Common detection methods

| `AgentStateCheckWay` | Purpose |
|---|---|
| `COLOR_RANGE_CONNECT` | Count connected components within an RGB or HSV range |
| `COLOR_RANGE_EXIST` | Check whether a color in a range is present |
| `FOREGROUND_COLOR_RANGE_LENGTH` | Measure the colored foreground bar |
| `FOREGROUND_GRAY_RANGE_LENGTH` | Measure the gray or white foreground bar |
| `BACKGROUND_GRAY_RANGE_LENGTH` | Infer bar length from background gray levels |
| `TEMPLATE_FOUND` | Check for a template match |
| `TEMPLATE_NOT_FOUND` | Check for an absent template match |
| `COLOR_CHANNEL_MAX_RANGE_EXIST` | Check whether a maximum channel value falls within a range |
| `COLOR_CHANNEL_EQUAL_RANGE_CONNECT` | Count connected pixel groups with equal values across all channels |

## 4. Add state templates

Put templates in `assets/template/agent_state/`. Without a squad position, use `template_id` directly. Agent-specific states pass `total` and `pos`. Use `template_id_3_<pos>` for three members and `template_id_2_2` for the second position of a two-member squad.

```text
assets/template/agent_state/my_agent_3_1/
assets/template/agent_state/my_agent_3_2/
assets/template/agent_state/my_agent_3_3/
assets/template/agent_state/my_agent_2_2/   # When the second slot in a two-member squad is needed
```

Each directory contains a configuration such as the following. Use the project's default 1080p coordinate space.

```yaml
sub_dir: agent_state
template_id: my_agent
template_name: 角色状态-中文名-资源名
template_shape: rectangle
auto_mask: true
point_list:
  - 100, 100
  - 220, 120
```

## 5. Add Auto Battle YAML

```text
config/
├── auto_battle_operation/       # Low-level combo operations
├── auto_battle_state_handler/   # Mid-level state decisions
└── auto_battle/                 # Top-level combat templates
```

1. Add the operation template at `config/auto_battle_operation/<角色名>-*.yml`.
2. Add the state template at `config/auto_battle_state_handler/<角色名>.yml`.
3. Register it with `config/auto_battle_state_handler/速切模板-全角色.yml`.
4. Integrate it with `轮换-合轴-全角色.yml` and `轮换-紧急-全角色.yml`.

Use `agent-auto-battle-config` for Auto Battle YAML syntax.

## 6. Recommended order

1. Register the agent in `AgentEnum`.
2. Add basic battle avatars so squad members can be recognized.
3. Run recognition or enter battle to confirm that it is stable.
4. Add `AgentStateDef` and `agent_state` templates for agent-specific resources.
5. Calibrate colors, regions, and thresholds with the Image Analysis or template tools.
6. Write operation and state templates.
7. Integrate the dispatcher and rotation templates.
8. Run Auto Battle to verify.

## 7. Troubleshooting

- **Agent missing from recognition.** Check `Agent.template_id_list`, the directories under `assets/template/battle/avatar_*_<template_id>/`, and whether `mask.png` covers background distractions. Check `avatar_chain_` and `avatar_quick_` separately and confirm which template ID an alternate skin uses.
- **State values are inaccurate.** Check the template directory and whether `point_list` bounds the active resource region. Check RGB versus HSV and whether `max_length` equals the full bar length or maximum value. An excessive `connect_cnt` may miss small icons. Check whether zero is needed for `min_value_trigger_state` to clear stale state.
- **Auto Battle skips the new behavior.** Check that `速切模板-全角色.yml` references the agent's state template, the agent state matches the exact generated `切换角色-<agent_name>`, and each `operation_template` resolves. If an agent-specific state never appears, check that `state_name` includes the `角色名-` prefix and matches its `states` and `interrupt_states` references character for character. Check for overly strict `states` or a higher-priority scene that preempts the branch.

### Verify a combat state at its decision boundary

For a resource threshold, capture the same Agent and layout just below and at or above the threshold. For a transition, capture frames immediately before and after it. Label the expected state and whether the Agent is active or in reserve. For a state that gates a switch or move, include a locked or unavailable sample and a fresh observation of the game result. Keep the presence of an Assist prompt, the selected Agent, and the confirmed Agent on field as separate signals.

## 8. Verification checklist

- [ ] The agent is registered in `src/zzz_od/game_data/agent.py`.
- [ ] `agent_id` is globally unique and uses snake_case.
- [ ] `AgentTypeEnum`, `DmgTypeEnum`, and `RareTypeEnum` are appropriate.
- [ ] `template_id_list` includes all relevant avatars and skins.
- [ ] Battle avatars cover actual squad positions.
- [ ] Chain Attack and Quick Assist avatars are present where needed.
- [ ] Every agent-specific `state_name` includes the agent-name prefix and exactly matches its Auto Battle YAML references.
- [ ] `AgentStateDef.template_id` matches its directories under `assets/template/agent_state/`.
- [ ] The Auto Battle YAML is integrated into the dispatcher and rotation templates.
- [ ] Run `uv run --env-file .env ruff check <file>` only for changed code files.
