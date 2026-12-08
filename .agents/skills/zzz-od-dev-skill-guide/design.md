# zzz-od-dev-skill-guide design notes

## Motivation

OneDragon skills are deployed across agent environments whose files and runtime setup vary. `superpowers:writing-skills` gives general, TDD-oriented guidance but does not address the project's deployment and self-containment requirements. A skill delivers these conventions automatically when someone is authoring a skill. Documentation depends on the author remembering to open it.

## Rationale for the four conventions

1. **Maintain `design.md`.** Record why a decision was made so later maintainers can reason about it. Keep operating instructions in the skill or other bundled resources. During PR #2300 review, screen onboarding buried its converter command in `design.md`, and an agent skipped it and wrote a duplicate. `zzz-od-miyoushe` likewise deferred endpoints, parameters, and expiry logic to its design notes when this decision was recorded.
2. **Give the agent executable instructions.** Imperatives work in the agent's execution context. Keep `description` focused on triggering, since writing-skills discovery tests found that agents can follow a workflow written there without opening the body.
3. **Match references to distribution.** A separately distributed skill cannot assume arbitrary docs or source files exist. An in-project development skill can refer to stable assets it reads or changes, including `screen_info`, application source, and `docs/game`. Volatile implementation references and documentation cited only as evidence belong in design notes. Name referenced skills with their namespace.
4. **Write methods and keep concrete cases in design notes.** Agents can generalize incidental case details into rules. Put decision criteria in the instructions and examples in the maintainer record.

## Placement decisions

Root `skills/` serves as the shared source for multiple agent tools. The `zzz-od-dev-` prefix distinguishes development workflows from tool-provided skills. On Windows, local junctions avoid the privilege requirement of symlinks, and the mappings under `.claude/` are Git-ignored. The team uses Superpowers, so the shared authoring guide can reference `superpowers:writing-skills`. The local English mappings are a separate installation convention requested for this checkout.

## Relationship to writing-skills

The general skill covers structure, frontmatter, skill discovery, token usage, and cross-references. The OneDragon guide adds the four project conventions and source placement. Corrective skills require a RED baseline. Methodology-based skills may omit it. Both require executable instructions and a GREEN scenario. `zzz-od-dev-deciding-a-fix` uses root cause analysis, impact analysis, and a trade-off matrix as established methods.

## Consistency and status

The guide has a design record, imperative instructions, and reusable criteria. It uses named skill references and keeps concrete incident evidence here. The team adopted Superpowers and tracked the shared source as `zzz-od-dev-skill-guide`.

## Foundational interface names (July 2026)

The original rule about stable operational references also applied to interfaces that form part of the instruction, but the examples listed only asset and source paths. During PR #2575 review, CodeRabbit applied the rule about avoiding concrete examples to `@operation_node`, `@node_from`, `analyze_screen`, `is_debug`, and `save_screenshot` in the debugging skill. All five passed the intended test. Each tells the agent what to search for, call, or account for, and each is stable.

The guide now asks whether removing the name makes the action unclear and whether the name is stable. Keep exact names for stable required interfaces so a repository search catches renames. Move volatile examples such as specific test APIs or line numbers to design notes.
