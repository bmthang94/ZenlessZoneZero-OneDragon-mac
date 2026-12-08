---
name: zzz-od-dev-template-color
description: Use to sample RGB or HSV ranges for an existing OneDragon template mask, or to check whether its color range is too narrow or too broad.
metadata:
  version: "1.1.0"
---

# Sample Template Colors

## When to use it

Use this skill when an existing template already has a valid rectangle in `config.yml` and needs a color range. Use `zzz-od-dev-screen-onboarding` for new screen areas and `zzz-od-dev-cv-method` for a new detector. See [design.md](design.md) for the sampler's rationale.

## Collect a representative sample

1. Identify the template ID and asset subdirectory. Use `agent_state` for Agent resource and state templates.
2. With live capture authorized, show the target state and keep the game in the foreground. The sampler uses `ctx.controller.game_win.is_win_active` and skips captures whenever it is false. Captures taken in the background can contain the desktop or a black image and contaminate the sample.
3. Run the bundled sampler from the project root. Replace the example ID with the actual template ID.

```bash
uv run python skills/zzz-od-dev-template-color/collect_color.py remielle_voidflare_3_1 --sub-dir agent_state
```

The default `--duration` is 5 seconds. Extend it to cover a relevant animation or lighting change. A duration of zero samples until Ctrl+C. Read `hsv_color`, `hsv_color_diff`, and the RGB and S/V ranges in the output.

## Validate the range

- Sample the masked pixels across the target state's normal appearances. Check the template location and mask before interpreting an unexpected range.
- Use the full range of valid positive samples. OpenCV hue is circular over 0–179. Use the sampler's fitted center and tolerance when the hue crosses that seam.
- Compare against frames of the same area with the state absent, locked, or replaced by a similar prompt. If highlights or borders lower saturation enough to admit negatives, refine the mask or isolate the separating dimension, then replay the positive samples to check for misses.
- Deliver the range, sample conditions, and positive and negative replay results. A sampled range without validation is a candidate value.
