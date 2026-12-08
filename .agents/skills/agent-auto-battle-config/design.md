# Auto Battle configuration design notes

## Scope

This skill defines how to write YAML operations, handlers, and template references. Individual agent combat decisions belong in their templates.

## Merge workflow

Runtime loads `.merged.yml`, and maintainers edit `sample.yml`. Regeneration with `new-config` keeps source and runtime output in sync across all Auto Battle directories. Include the generated files in authorized commits because the runtime depends on them.

## Cinematics and stun timing

A cinematic can pause the game's stun timer while `自定义-失衡时间` continues to follow wall-clock time. Compensate via `seconds_add` using the measured cinematic duration, or downstream rules can treat the stun as over too early. This case belongs next to the countdown syntax.

## Holds and concurrent input

Other concurrent Auto Battle actions may release a held input. The pattern repeats the press every 0.5 seconds and sends an explicit release at the end.

## Long actions and interrupts

A hold or combo may need to continue until resources run out or a buff takes effect. Earlier guidance mentioned `interrupt_states` as a field but left its semantics unclear. This led to missing interrupts or stop conditions that were only tested by branch selection after the action completed. `states` controls whether execution can begin. `interrupt_states` can stop an active action, including at the parent level. An on-field agent holding Basic Attack until a resource is low and then rotating is an existing example.

## Stop branches belong with their shared parent

Early guidance to flatten every stop condition repeated the same agent, boss, or activity condition and prevented shared parent-level interrupts. `match_execution` produces equivalent actions and conditions when a flat tree repeats the same logic. Prefer a common parent with `sub_handlers`, stage-specific interrupts, and shared interrupts inherited from the parent.

## Timestamp offsets

`设置状态` with `seconds: N` records the current time plus `N`. `[状态名, a, b]` tests the current time minus that timestamp. Use positive `seconds: N` and `[状态名, -N, 0]` for the `N` seconds immediately after setting the state. An earlier example mistakenly set `seconds: -N`, putting the trigger in the past. Another case used `seconds: 2` with the implicit `[0, 1]` window, which matched only in seconds two through three and let an entering agent fall through to an exit branch immediately.

## Planned rotation and urgent entry

The global files for `轮换-合轴` and `轮换-紧急` govern different timing. The old skill listed their filenames without explaining the difference, leading to missing integrations or reversed conditions. Planned entry can be enabled once resources are sufficient. Urgent entry can require both sufficient resources and a specific key skill.
