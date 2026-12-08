# zzz-od-dev-deciding-a-fix design notes

## Motivation

`superpowers:systematic-debugging` helps identify a reported bug's root cause. Choosing an intervention calls for a separate decision process. Common failures include accepting a fix proposed in an issue at face value, tracing the cause too shallowly to distinguish a temporary workaround from a lasting fix, and leaving assumptions about the intervention unverified. This skill uses root cause analysis, impact analysis, trade-off matrices, and hypothesis-driven verification to make the decision reviewable.

## Scope

- Start with an established failure mechanism and finish with a chosen and verified fix.
- Use `superpowers:systematic-debugging` to identify the failure mechanism and `superpowers:brainstorming` to design new features.

## Decisions and rationale

### Methodology-based skill

`zzz-od-dev-skill-guide` distinguishes corrective skills from methodology-based skills. This skill builds on established methods. The team uses different tools and models, so one baseline run has limited applicability. The GREEN application check is still required. Run a realistic scenario and check whether the skill produces a more systematic decision.

The author also ran a baseline on the pywin32 issue #2428. It informed the two required checks below. The reusable method belongs in `SKILL.md`, and this design record holds the case.

### Required checks from the baseline

1. **Verify prerequisites.** Without the skill, the agent rejected pinning pywin32 311 because it assumed the pin could not be enforced. An explicit `pywin32<312` constraint can enforce it, and the 311 wheel includes `pythonwin/mfc140u.dll`. Step 4 requires checking assumptions like these.
2. **Check upstream fix status.** The baseline missed that build 312 introduced a regression and that upstream had already fixed it for the pending build 313. It treated the pin as indefinite deferral. Step 1 traces the chain through the upstream fix status, and step 4 requires recording that status when weighing the options.

### Order of the five steps

Map the causal chain first because the upstream fix status informs whether an option is temporary or permanent. Assess impact next to screen out intervention points the team cannot change. Verify assumptions while comparing candidates, since each candidate has different prerequisites.

### How far to trace the cause

Trace the chain to the layer you have the authority and ability to change. In the pywin32 case, submitting an upstream `setup.py` fix was outside this project's control, and upstream had already fixed it.

## Original project layout

The shared source is `skills/zzz-od-dev-deciding-a-fix/`. The original Windows setup points `.claude/skills/zzz-od-dev-deciding-a-fix` to that source with an untracked junction created by `cmd /c mklink /J`, which requires no administrator privileges. This design record holds the rationale and case evidence, and `SKILL.md` provides the method.

## Conventions

The four conventions from `zzz-od-dev-skill-guide` are to include `design.md`, write `SKILL.md` as instructions, keep external skill references limited to the relevant Superpowers skills, and keep case details in `design.md`. The related Superpowers skills are systematic debugging and brainstorming.

## Case study: pywin32 issue #2428

The app closed on launch when importing `win32ui` raised `ImportError`. `win32ui.pyd` could not find `mfc140u.dll` because the pywin32 312 wheel omitted it. A condition in upstream `setup.py` was inverted in PR #2755. Commit `3cc74e0` fixed it, and build 313 was pending.

- **Intervention points.** Pin `pywin32<312` at the package level, since 311 ships the DLL. A code-level alternative was removing the `win32ui` import. A repository-wide search found only `pc_game_window.py` using it.
- **Evidence.** Comparing the 311 and 312 wheels confirmed that 311 contains `pythonwin/mfc140u.dll` and 312 omits it.
- **Upstream status.** The regression was already fixed upstream, with build 313 pending. That gave the pin a clear end condition.
- **Baseline comparison.** The agent without the skill rejected the pin as unenforceable and missed the upstream fix. The two required checks address both gaps.
