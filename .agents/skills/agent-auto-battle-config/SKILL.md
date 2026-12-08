---
name: agent-auto-battle-config
description: Use when writing or editing OneDragon Auto Battle YAML for Zenless Zone Zero. Covers operations, state expressions, scene priority, interruptions, and reusable templates.
metadata:
  version: "1.1.0"
  author: OneDragon-Anything
  tags: "zzz, auto-battle, yaml, script, automation"
---

# Writing OneDragon Auto Battle YAML

## When to use it

Use this skill to define or change a preset's decisions and actions. Hand off runtime failure diagnosis to the project debugging skill and artifact generation to new-config.

## 1. Operations

`operations` is an ordered list of atomic actions.

### 1.1 Operation syntax

`op_name` selects the input action. Use these exact operation names.

```
  Combat: 按键-闪避, 按键-普通攻击, 按键-特殊攻击, 按键-终结技, 按键-快速支援
  Agent switching: 按键-切换角色-下一个, 按键-切换角色-上一个, 按键-切换角色 (requires agent_name)
  Chain Attacks:   按键-连携技-左, 按键-连携技-右, 按键-连携技-取消
  Movement:     按键-移动-前, 按键-移动-后, 按键-移动-左, 按键-移动-右
  Other:     按键-锁定敌人
```

**Tap** is the default and sends a press followed by a release.

```yaml
operations:
  - op_name: "按键-普通攻击"
```

**Press** sends only the key-down event. Use it to start or refresh a hold.

```yaml
operations:
  - op_name: "按键-特殊攻击-按下"
```

**Release** sends only the key-up event. Use it to end a hold or prevent a stuck input.

```yaml
operations:
  - op_name: "按键-特殊攻击-松开"
```

### 1.2 Combine actions

- `repeat` is the number of executions of the same action.
- `post_delay` is the delay in seconds after an action. Use explicit waits to time holds and omit `post_delay` after a hold.
- `op_name: "等待秒数"` inserts an explicit pause.

Allow at least 0.1 seconds between consecutive inputs with `post_delay` or `等待秒数`, following the game's input timing constraint.

Two Basic Attacks, a half-second pause, then a Special Attack

```yaml
operations:
  - op_name: "按键-普通攻击"
    repeat: 2
    post_delay: 0.1
  - op_name: "等待秒数"
    seconds: 0.5
  - op_name: "按键-特殊攻击"
```

A 1.5-second Special Attack hold

```yaml
operations:
  - op_name: "按键-特殊攻击-按下"
  - op_name: "等待秒数"
    seconds: 0.5
  - op_name: "按键-特殊攻击-按下"
  - op_name: "等待秒数"
    seconds: 0.5
  - op_name: "按键-特殊攻击-按下"
  - op_name: "等待秒数"
    seconds: 0.5
  - op_name: "按键-特殊攻击-松开"
```

For the desktop key path, use the repeated-press pattern above where the backend needs refreshes. On PlayCover, prefer a timed operation (such as a supported `press` duration on the hold action) that owns one continuous down/up pair and releases on interruption. Verify this through the actual operation and controller. Repeated press calls can select a different input path or fail to express a continuous touch.

## 2. States

`states` defines the conditions for choosing an operation list.

### 2.1 State expressions

The general form is `[state_name, min_age, max_age]{min_value, max_value}`. Use the time and value forms separately as shown below.

- **Time window.** `[状态名, 2, 10]` matches a state triggered 2 to 10 seconds ago. `[状态名, -5, -1]` matches a trigger scheduled 1 to 5 seconds in the future.
- **Value range.** `[耀嘉音-能量]{0, 120}` checks whether Astra Yao's energy is between 0 and 120. Use `{min_value, max_value}` by itself after the state name. Avoid combining a time window and value range in one energy check, such as `[能量值, 0, 999]{50, 120}`.
- **Exact value.** `[敌人数量]{3}` matches an enemy count of three.
- **Boolean operators.** Use `&` (AND), `|` (OR), `!` (NOT), and parentheses. For example, `([状态A] | [状态B]) & ![状态C]`.

### 2.2 Set and clear custom states

Use `设置状态` and `清除状态` to pass signals between parts of a script.

Set a state with `AtomicSetState`.

```yaml
- op_name: "设置状态"
  state: "状态名"
  seconds: 5.0
  seconds_add: 2.0
  value: 100
  add: 50
```

`seconds` offsets the trigger timestamp from the current time and defaults to zero. `[状态名, a, b]` matches when the current time minus the trigger timestamp falls within `[a, b]`.

Clear states with `AtomicClearState`.

```yaml
- op_name: "清除状态"
  state_list: ["状态1", "状态2"]
```

### 2.3 Build the handler tree

`handlers` are matched in order like IF, ELIF, and ELSE branches.

```yaml
- states: "[条件A] & ![条件C]"
  debug_name: "Briefly describe the purpose of this branch"
  interrupt_states: "[紧急条件]"
  operations:
    # ... Run actions ...
```

Anby's skill selection

```yaml
handlers:
  - states: "[前台-安比]"
    sub_handlers:
      - states: "[安比-能量]{80, 120} & [安比-终结技可用]"
        operations:
          - op_name: "按键-终结技"
      - states: "[安比-特殊技可用]"
        operations:
          - op_name: "按键-特殊攻击"
      - states: ""
        operations:
          - op_name: "按键-普通攻击"
```

### Verify transitions and bound waiting

Represent action dispatch and game confirmation separately. Advance a switch-dependent branch only after fresh HUD evidence identifies the intended Agent on field. Scope timed waits to the triggering attempt and give them an exit when the prompt or deadline expires. Where combat and the active Agent are confirmed, route expiry to an appropriate normal action. Replay a missing prompt, a wrong Agent, and a successful confirmation through the real operator.

### 2.4 Build a countdown from the trigger timestamp

- Use positive `seconds: N` to place the state trigger `N` seconds into the future.
- Use `seconds_add: -M` to extend a countdown by `M` seconds.
- If a cinematic pauses the in-game stun timer, compensate the script's wall-clock timer with `state: "自定义-失衡时间"` and `seconds_add: -<measured cinematic duration>`.
- Check the active countdown with `[状态名, -N, 0]`. Its future trigger is zero to `N` seconds away.

### 2.5 Interrupt long-running actions

Use this pattern to hold an input until a resource runs out or keep executing a combo until a buff activates.

- `states` determines whether the action can start.
- `interrupt_states` determines whether it must stop while it is running. On a match, the operation stops and the handler tree is matched again.
- The engine does not reevaluate sibling branches while an operation is running. Without an interrupt, it only responds after the current action completes.
- Declare the shared agent, boss, or activity condition once in the parent. Put each stage in its own `sub_handlers` entry. Combining the parent and child condition in each top-level handler yields the same `match_execution` result when the conditions and interrupts are equivalent, but duplicates the shared condition and prevents inheritance.
- Give each stage its own `interrupt_states`. Put the action to take after the interruption in another child of the same parent.
- Put shared interruptions such as removal of the prerequisite state, agent switching, or leaving the field on the parent. Each child inherits them and combines them with its own interruptions.

## 3. Scenes

### 3.1 Build a scene

A script's `scenes` list contains entries with `triggers` for activation, `priority` for precedence (larger is higher), and `handlers` for decisions.

### 3.2 Activation and preemption

A detected or updated state wakes the corresponding scene. While it runs, triggers at equal or lower priority are blocked. Higher-priority triggers remain active and can preempt it immediately.

## 4. Templates

### 4.1 Template layers

1. Combat templates in `config/auto_battle/*.yml` define top-level strategy, scenes, and priorities.
2. State templates in `config/auto_battle_state_handler/*.yml` define decision trees.
3. Operation templates in `config/auto_battle_operation/*.yml` define atomic action sequences.

A template can reference its own layer and lower layers.

### 4.2 References

Use `state_template: "模板名"` to call a state template and `operation_template: "模板名"` to call an operation template.

### 4.4 Generate runtime configuration

Edit source `sample.yml` files. Use `new-config` to regenerate the affected merged presets and verify that source and runtime configuration load equivalently.

## 5. Global settings

| Field | Purpose |
|---|---|
| `check_dodge_interval` | Dodge recognition interval in seconds |
| `check_agent_interval` | Agent state detection interval in seconds |
| `check_chain_interval` | Chain Attack detection interval in seconds |
| `check_quick_interval` | Quick Assist detection interval in seconds |
| `auto_lock_interval` | Automatic target-lock interval. `-1` disables it. |
| `auto_turn_interval` | Automatic camera-turn interval |

## 6. All-squad template design

`全配队通用` uses modular, event-driven layers for strategy, state-based decisions, and atomic actions.

```
config/
├── auto_battle/                # Top-level strategy (combat templates)
│   └── 全配队通用.yml
├── auto_battle_state_handler/  # Mid-level decisions (state templates)
│   ├── 速切模板-全角色.yml
│   └── ...
└── auto_battle_operation/      # Low-level actions (operation templates)
    └── ...
```

### 6.3 Add an agent

1. Create the agent's operation template in `config/auto_battle_operation/`.
2. Create its state template in `config/auto_battle_state_handler/`.
3. Reference it from the dispatcher `速切模板-全角色.yml`.
4. Integrate both `轮换-合轴-全角色.yml` and `轮换-紧急-全角色.yml`.

### 6.4 Planned rotation and urgent entry

- `轮换-合轴-全角色.yml` handles planned swaps. The preceding sequence sets `自定义-合轴时间` when it is time to rotate. An agent's entry condition can generally be as simple as having enough resources.
- `轮换-紧急-全角色.yml` handles urgent swaps outside the rotation, such as refreshing a buff, recovering from a bad situation, or exploiting a window where both a resource and a key skill are ready. Use stricter entry conditions.

Write each condition for its own timing and purpose.

## 7. Reference scripts

- Hoshimi Miyabi (`星见雅`) shows complex form changes, resource management, and nested combos.
- Promeia (`普罗米娅`) shows a typical on-field loop, Chain Attacks, and holds.
