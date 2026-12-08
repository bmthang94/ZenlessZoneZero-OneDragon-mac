---
name: new-config
description: Use to build OneDragon runtime configuration from edited source YAML, compile translations, or regenerate the module manifest. For Auto Battle, choose the smallest build covering all consumers affected by the source change.
metadata:
  version: "1.1.0"
  author: OneDragon-Anything
  tags: "zzz, config, template, automation, powershell"
---

# Build OneDragon Configuration

## When to use it

Use this skill to regenerate runtime artifacts. For state and handler semantics, use `agent-auto-battle-config`. For new Agent definitions and templates, use `zzz-od-dev-character`.

## Auto Battle YAML

1. Edit the `.sample.yml` source under `config/auto_battle/`, `config/auto_battle_state_handler/`, or `config/auto_battle_operation/`. Keep serialized operation names, state names, and identifiers exact.
2. Determine which presets use the changed source. For one affected preset, follow the `AutoBattleOperator` pattern in `src/zzz_od/auto_battle/build_utils.py`: construct the operator for that preset with `read_from_merged=False`, call `load()`, and call `save_as_one_file()` only after confirming the operator's template name matches the intended preset. An unresolved preset can fall back to a default. Use the repository's configured Python environment and run from the project root.
3. For a shared template change, regenerate all dependent presets. When a full build is appropriate, use the project script below. Inspect the generated diff so unrelated preset changes stay out of the delivery.
4. Verify that both source and merged paths load the intended preset with equivalent scene and operation configuration. Confirm that the runtime uses the expected artifact. Include related source and generated files together when committing is authorized.

## Existing build helpers

Run from the repository root. These commands use the shared script paths, which resolve the repository from their own location.

| Task | Command |
|---|---|
| Regenerate all Auto Battle merged YAML on Windows | `powershell -File skills/new-config/new-config.ps1` |
| Regenerate all Auto Battle merged YAML on macOS | `PYTHONPATH=src uv run python src/zzz_od/auto_battle/build_utils.py` |
| Compile PO translations | `powershell -File skills/new-config/compile-po.ps1` |
| Generate the module manifest | `powershell -File skills/new-config/generate-manifest.ps1` |

Add `-DryRun` to a PowerShell helper to check its resolved paths and environment without running the build.
