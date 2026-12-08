---
name: zzz-od-dev-skill-guide
description: Use when creating or editing a OneDragon project skill or deciding where it belongs, what files it needs, or how to write SKILL.md. Applies to skill authoring and maintenance.
---

# Authoring OneDragon Project Skills

Use `zzz-od-dev-` for development workflows and `zzz-od-` for usage skills. The project keeps shared sources in root `skills/`. Follow these four conventions when creating or editing a skill.

## 1. Record design decisions in `design.md`

Record the motivation, scope, limits, reasons for important decisions, and placement. Explain the reasoning so future maintainers can change the skill without losing its original intent.

Keep `design.md` as a maintainer record. Put execution instructions, commands, parameters, and interfaces in `SKILL.md` or a separate resource bundled with the skill, such as `api_reference.md` or a script. The agent should be able to execute the workflow without reading the design history.

## 2. Write instructions for the agent

Use imperative sentences with observable criteria. State the order of operations and the conditions that change what the agent should do. Keep the frontmatter `description` focused on when the skill applies, so agents open the body for the actual instructions.

## 3. Keep resources self-contained

- Use fully qualified names when referring to another skill, for example `superpowers:receiving-code-review`.
- For independently distributed skills, keep required knowledge in `SKILL.md` or resources shipped with the skill. The target environment may lack outside files.
- For in-project development skills, reference stable assets the agent must operate on, such as `screen_info`, application source, or `docs/game`. Bundled resources such as `convert_to_webp.py` are also safe to reference. Keep volatile implementation file references, line numbers, and documentation cited solely to justify a rule in the design record.
- Name a framework interface exactly when it is part of an instruction. Ask whether the agent could still carry out the instruction without the name and whether the interface is stable. If the name is required and foundational, keep it, for example `@operation_node`, `save_screenshot`, or `analyze_screen`. Put incidental examples and unstable names such as test APIs in `design.md`. Exact names make future renames detectable by searching the project.

## 4. Write reusable methods and criteria

In `SKILL.md` and any supporting files loaded into the agent's working context, write methods, principles, and selection criteria. Put game-specific keys, coordinates, steps, and mechanisms in the game documentation. Foundational interface names are governed by rule 3.

Place concrete cases and lessons in `design.md`. Convert an incident to a rule such as choosing A when X holds and B when Y holds, so the agent does not mistake an incidental detail for a general requirement. Include the smallest syntactic example when a required field or command parameter needs one.

## Project layout

- Shared source lives in `skills/<dev-name>/`. The `zzz-od-` namespace prevents collisions with plugin and personal skills.
- The Windows project convention uses an untracked junction from `.claude/skills/<dev-name>` to the shared source. Create one locally with `cmd /c mklink /J .claude\skills\<dev-name> skills\<dev-name>`. Junctions can be created without administrator privileges on Windows.
- On this fork, keep the Chinese shared source in `skills/`. Track English copies in `.agents/skills/` and use tracked relative symlinks in `.claude/skills/` and `.codex/skills/`. Check which copy a tool loads before editing.
- A skill consists of `SKILL.md`, `design.md`, and any necessary supporting files inside its directory.

## Authoring workflow

1. Define scope and limits. Refer to relevant `superpowers:*` or `zzz-od-dev-*` skills where they already cover the same work.
2. Write `SKILL.md` with `name`, a trigger-focused `description`, and executable instructions.
3. Write `design.md` with the motivation, scope, decisions, reasons, and placement.
4. Check the four conventions and read the body as instructions to make sure each step is actionable.
5. Connect it to the appropriate agent skill directory and verify that the agent can discover it after any required reload.
6. For authorized commits, version the shared source under `skills/<dev-name>/` and version the English copy with its agent symlinks when available. Leave AgentKit skills (`ak-*`) local.

## Relationship to `superpowers:writing-skills`

Use `superpowers:writing-skills` for general structure, frontmatter, trigger design, token efficiency, and cross-references. Apply this skill for OneDragon's four conventions and layout.

### RED and GREEN validation

- **Corrective skills** change a default behavior that fails. Run a baseline pressure test (RED), then write the smallest correction that addresses the demonstrated failure.
- **Methodology-based skills** combine established methods into a repeatable process. RED is optional because a single baseline may not generalize across the team's tools and models. `zzz-od-dev-deciding-a-fix`, which applies root cause and impact analysis, is an example.
- **Both types require GREEN validation.** Run a representative scenario with the skill and verify that it produces better decisions or a more systematic result. Classify the skill by whether its rules correct observed default behavior or apply a method already justified by its field.
