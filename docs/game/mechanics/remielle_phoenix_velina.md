---
mechanics_name: Remielle, Phoenix, and Velina Combat Mechanics
involves_screens: [战斗画面]
last_updated: 2026-12-14
---

# Remielle, Phoenix, and Velina Combat Mechanics

This document records the combat mechanics, resource gauges, skill interactions, Mindscape effects, and HUD observability boundaries for the three-Anomaly squad **Remielle Dan (`蕾米埃尔`)**, **Phoenix (`菲欧妮`)**, and **Velina Airgid (`维琳娜`)**.

See [combat.md](../gameplay/combat.md) for general Attribute Anomaly, Disorder, Lumiflux, and Wind rules, and [战斗画面.md](../screens/战斗画面.md) for HUD gauge regions.

---

## 1. Squad Synergy Overview

All three characters are S-Rank Anomaly agents whose kits amplify each other's Attribute Anomalies without relying on traditional Disorder overwriting:

1. **Remielle (`蕾米埃尔`, Lumiflux Anomaly)** applies **Lumiflux Buildup** while off-field in **Phase Flow (`移相合流`)**. Whenever Phoenix or Velina triggers an Attribute Anomaly on a target carrying Lumiflux Buildup, **Refringe** boosts that Anomaly's damage (with an extra `+10%` Refringe Coefficient for running 3 Anomaly agents) and stores 1 **Voidflare (`虚曜`)** on Remielle (up to 3).
2. **Phoenix (`菲欧妮`, Fire Anomaly)** applies **Sear** whenever any squad member deals Anomaly DMG, allowing Anomaly DMG (including Vortex, Abloom, and Luminize) to critically hit, and spends **Pyre (`燔焰`)** on **Purifying Flame** to trigger **Abloom** against an already afflicted enemy.
3. **Velina (`维琳娜`, Wind Anomaly)** builds **Windbloom (`风华`)** to summon a **Sweeping Cyclone** via **Eye of the Storm (`飓风之眼`)**, shredding Wind Anomaly Buildup RES (and Fire Anomaly Buildup RES via **Chromatic Tint** when Fire + Wind **Contamination** is active) while opening a **reverse Quick Assist** back to the previous slot (**Phoenix** in `[蕾米埃尔, 菲欧妮, 维琳娜]`). Because Wind + Lumiflux alone do not supply a second non-Wind element for Wind Contamination and Vortex (`乱流`), Phoenix's Fire Burn (`灼烧`) is what enables Velina's Vortex and Chromatic Tint in this trio (see [combat.md](../gameplay/combat.md)).

---

## 2. Remielle Dan (`蕾米埃尔`)

### Resources and HUD Mapping

| Resource | In-Game Cap | OneDragon HUD Signal | HUD Scale & Detection | Notes |
| --- | --- | --- | --- | --- |
| **Floating Radiance (`浮晖`)** | `120` pts | `蕾米埃尔-浮晖` | `0..100` (`FOREGROUND_COLOR_RANGE_LENGTH`, `max_length=100`) | HUD detector reports bar fill percentage (`90..100` = full `120`-pt bar). |
| **Voidflare (`虚曜`)** | `3` pips | `蕾米埃尔-虚曜` | `count` `0..?` (`COLOR_RANGE_CONNECT`, kit cap `3`) | Connected-blob count (`connect_cnt=1` pixel area threshold, not a cap). Snapshots the 3 most recent Refringed Anomalies. |

### Key Skills and State Transitions

- **Lumiflux Buildup & Refringe**: Remielle's Basic 4, EX Special, and off-field Phase Flow attacks apply Lumiflux Buildup Points rather than a standard Anomaly bar. When a teammate triggers an Attribute Anomaly on a target with Lumiflux Buildup, 1 point is consumed to trigger **Refringe** and grant `1` **Voidflare** (max `3`).
- **Luminize Non-Consuming Triggers**:
  - **Ultimate (`Dazzling Curtain Call`)** and **Entry Assist (`Assist: Flower & Feather Dance`)** trigger **Luminize** using all stored Voidflares **without clearing Voidflare**. Casting Ultimate while holding `1..3` Voidflares therefore doubles the value of those pips before spending them.
- **Luminize Consuming Finisher (`Basic Attack: Rainbow's End` / `Fleeting Grace`)**:
  - Activated by **continuous Hold Basic (~`2.0` s)** while holding `1..3` Voidflare.
  - Deals Lumiflux DMG, triggers Luminize, **clears all stored Voidflare**, and restores a large amount of **Floating Radiance** (bringing the bar to full `90..100`% HUD fill).
- **Stance Shift & Phase Flow (`移相合流`)**:
  - When Floating Radiance is full (`120` pts / `90..100`% HUD), **continuous Hold Special (~`2.0` s)** enters **Stance Shift**; switching out from Stance Shift enters **Phase Flow** and **clears any unspent Voidflare** (so Voidflare must always be spent before Stance Shift).
  - **Entry Lock during Phase Flow**: While Phase Flow is active (`蕾米埃尔-浮晖 > 0`), normal switch-in is locked until Remielle triggers Refringe **3 times** in that Phase Flow cycle (which unlocks normal switch-in and arms `Assist: Flower & Feather Dance`, observable on HUD as `蕾米埃尔-虚曜 == 3` with `蕾米埃尔-浮晖` depleted below ~`75`%) **or** Phase Flow finishes (`蕾米埃尔-浮晖 == 0`).

### Mindscape Effects Relevant to Rotations

- **M1 (*Naive Oath*)**: Grants **3 special Voidflares immediately on battle entry** (180 s ICD in Investigation Zone), ignores 50% All-Attribute RES on Luminize, grants `200` Decibels on `Assist: Flower & Feather Dance` (18 s ICD), and increases teammates' Attribute Anomaly DMG by `10%` during Phase Flow. Because M1+ starts at `3` Voidflare, the opener immediately holds Basic (`2.0` s) -> holds Special (`2.0` s) -> swaps to Phoenix without needing a Basic string first.
- **M2 (*Fall Into the Noise*)**: Increases Refringe Coefficient by `+20%`, grants `15%` DEF ignore on Anomaly DMG against Prismatic enemies (lingering 8 s), and increases automatic off-field Lumiflux Buildup attack frequency during Phase Flow (shortening the time teammates need to generate 3 Voidflares).
- **M4 (*The Long Goodbye*)**: Once per Phase Flow entry, consuming the 3 entry special Voidflares immediately refills 3 special Voidflares a second time (an M4+ combo would need a second Voidflare spend check before Stance Shift).

---

## 3. Phoenix (`菲欧妮`)

### Resources and HUD Mapping

| Resource | In-Game Cap | OneDragon HUD Signal | HUD Scale & Detection | Notes |
| --- | --- | --- | --- | --- |
| **Pyre (`燔焰`)** | `120` pts | `菲欧妮-燔焰` | `0..120` (`FOREGROUND_COLOR_RANGE_LENGTH`, `max_length=120`) | `>= 90` enables `Purifying Flame`. |
| **Ascension (`升变`)** | `1` pt | `菲欧妮-升变` | `count` `0..?` (`COLOR_RANGE_CONNECT`, kit cap `1`) | Connected-blob count (`connect_cnt=4` pixel area threshold, not a cap; `>= 1` indicates Ascension is stocked). |

### Key Skills and State Transitions

- **Core Passive (*Nirvana* — Sear)**: Any squad Anomaly DMG inflicts **Sear** for `20` s, enabling Anomaly DMG to critically hit (`30%` base CRIT Rate + `0.7%` per initial Anomaly Mastery above `155` up to `255`; `25%` base CRIT DMG).
- **Combustion Attacks**: Basic 3, Basic 4, Meltdown, all three EX Specials, Chain Attack, and Ultimate are Combustion Attacks with elevated Anti-Interrupt that generate **Pyre** on hit (`+5` Pyre on Perfect Block, 10 s ICD).
- **Held Finisher (`Basic Attack: Purifying Flame`)**:
  - Requires and consumes **`90` Pyre** (`菲欧妮-燔焰` in `90..120`), activated via **continuous Hold Basic (~`1.5` s)** with invulnerability frames.
  - When its finishing hit lands on an enemy afflicted by an Attribute Anomaly (`目标-异常-灼烧`, `目标-异常-风蚀`, `目标-异常-风化`, etc.), it triggers **1 instance of Abloom** with `+40%` bonus CRIT DMG. Holding Pyre until an anomaly icon is present on the target avoids wasting the Abloom proc.
- **Three-Part EX Cycle (`Dazzling Flare -> Falling Sun -> Blazing Slash`)**:
  1. **EX1 (`Dazzling Flare`, 40 Energy)**: Enters *Wither and Bloom* (`20` s), replacing the next EX1 with EX2.
  2. **EX2 (`Falling Sun`, 40 Energy)**: Grants `1` point of **Ascension (`升变`)**. Requires ~`1.0` s after EX1 before tapping Special again so the second input registers after EX1's active frames.
  3. **EX3 (`Blazing Slash`, 0 Energy)**: Consumes `1` Ascension (`菲欧妮-升变 >= 1`). Because Ascension caps at `1`, `Blazing Slash` should always be used before starting another EX1 -> EX2 pair.
- **Ultimate (`Soul-Searching Blaze`)**: High-multiplier Fire Combustion Attack that also triggers **Abloom** against anomaly-afflicted targets.

---

## 4. Velina Airgid (`维琳娜`)

### Resources and HUD Mapping

| Resource | In-Game Cap | OneDragon HUD Signal | HUD Scale & Detection | Notes |
| --- | --- | --- | --- | --- |
| **Windbloom (`风华`)** | `135` pts | `维琳娜-风华` | `0..135` (`FOREGROUND_COLOR_RANGE_LENGTH`, `max_length=135`) | `+45` on battle entry (180 s ICD in Investigation Zone); `+45` per EX stage; `>= 90` enables `Eye of the Storm`. |
| **Windbite** | `2` pts | *Not exposed on HUD detector* | Unobserved | Built on Wind Vortex (3 s ICD); automatically consumed on the next Vortex at 2 pts. |

### Key Skills and State Transitions

- **Core Passive (*Breeze in Bloom*)**: Converts initial Energy Regen above `1.2` into up to `+35%` DMG and `+84` Anomaly Mastery (capped at `2.88` initial Energy Regen). Grants `45` Windbloom upon entering combat.
- **Two-Stage EX Windbloom Builders**:
  - **EX1 (`Wind Shear - Purifying Rise`)**: Restores `+45` Windbloom (used when `维琳娜-风华` is `0..44`).
  - **EX2 (`Wind Shear - Triple Deathblow`)**: Restores `+45` Windbloom (used when `维琳娜-风华` is `45..89`), bringing Windbloom to `>= 90` (up to `135`). Because Velina can enter combat or return from a Chain Attack already holding `>= 45` Windbloom, the `45..89` builder must be usable directly without requiring the `0..44` builder on the same visit.
- **Held Finisher & Reverse Quick Assist (`EX Special: Wind Shear - Eye of the Storm` / `飓风之眼`)**:
  - Requires **`>= 90` Windbloom** (`维琳娜-风华` in `90..135`), activated by **continuous Hold Basic (~`2.5` s)** (or Hold Special).
  - Summons a **Sweeping Cyclone** that reduces enemy Wind Anomaly Buildup RES by `7%` for `35` s; if the enemy is under **Contamination** (Wind combined with Fire/Electric/Ice/Ether), **Chromatic Tint** converts the cyclone and also reduces that attribute's Anomaly Buildup RES by `7%` for `35` s.
  - **Reverse Quick Assist**: Releasing `Eye of the Storm` opens a Quick Assist prompt targeting the **previous** squad slot (`后台-2` in OneDragon's `[front, next, prev]` indexing — i.e., **Phoenix** when the squad order is `[蕾米埃尔, 菲欧妮, 维琳娜]`).
- **Ultimate**: Heavy hit triggers **Abloom** against enemies suffering a Wind Anomaly; best cast before `Eye of the Storm` rather than during the 3 s reverse Quick Assist window after releasing the hold.

---

## 5. HUD Observability Limits & Automation Caveats

1. **Unobserved Internal Buffs**: Remielle's exact Lumiflux Buildup Point count on the enemy, Phoenix's `20` s *Sear* and *Wither and Bloom* timers, Velina's `0..2` *Windbite* stacks, and *Contamination* aura state have no dedicated OneDragon HUD detectors. Rotations rely on `蕾米埃尔-虚曜`, `蕾米埃尔-浮晖`, `菲欧妮-燔焰`, `菲欧妮-升变`, `维琳娜-风华`, `special_ready`, `ultimate_ready`, and `目标-异常-*` OCR tags instead.
2. **PlayCover Touch Swap Constraint**: Touch UI exposes only a single **Next** switch button (`按键-切换角色-下一个`), advancing `Remielle -> Phoenix -> Velina -> Remielle`. Moving backwards (`Velina -> Phoenix`) is only possible via Velina's `Eye of the Storm` reverse Quick Assist prompt or a Chain Attack prompt.
3. **PlayCover Special Readiness Nuance**: On PlayCover touch layouts, per-agent Special readiness pixel checks are primarily calibrated around Velina's EX readiness (`special_published` in `OD_PLAYCOVER_TRACE=1`), while Remielle's Phase Flow shift and held finishers are gated directly by `蕾米埃尔-虚曜` and `蕾米埃尔-浮晖`.

---

## 6. Sources

1. **Remielle Combat Rules & Kit**:
   - Official in-game tutorial transcript (*Character Intro: Remielle*): <https://zzz.gachabase.net/tutorials/combat-rules/415819/character-intro-remielle/beta/3.2.0/17749587>
   - Prydwen Zenless Zone Zero — *Remielle Core Passive & Skills*: <https://www.prydwen.gg/zenless/characters/remielle>
   - Gachabase — *Covenant of Dayat: Remielle Dan Guide* (Refringe & Luminize mechanics): <https://zzz.gachabase.net/guides/1/covenant-of-dayat-remielle-dan-guide>
   - ZZZLore — *Remielle Mindscape Cinema (M1–M6)*: <https://www.zzzlore.com/agents/remielle/mindscapes>
2. **Phoenix Combat Rules & Kit**:
   - Official in-game tutorial transcript (*Character Intro: Phoenix*): <https://zzz.gachabase.net/tutorials/combat-rules/416419/character-intro-phoenix/release/3.3.0/19696643>
   - Icy Veins — *Phoenix Skills, Core Passive Nirvana, and Mindscapes*: <https://www.icy-veins.com/zenless-zone-zero/phoenix-profile-skills-mindscapes>
   - Games.gg — *Phoenix Resource Management (Pyre, Ascension, EX1–EX3)*: <https://games.gg/zenless-zone-zero/guides/phoenix-build-guide/>
3. **Velina Combat Rules & Kit**:
   - Official in-game tutorial transcript (*Character Intro: Velina*): <https://zzz.honeyhunterworld.com/40156191-tutorial/?lang=EN>
   - Icy Veins — *Velina Core Passive Breeze in Bloom, Windbloom, Windbite, and Chromatic Tint*: <https://www.icy-veins.com/zenless-zone-zero/velina-profile-skills-mindscapes>
   - Prydwen Zenless Zone Zero — *Velina Overview & Resources*: <https://www.prydwen.gg/zenless/characters/velina>
4. **Repository HUD & Live Calibration Evidence**:
   - `src/zzz_od/game_data/agent.py` (`AgentEnum.REMIELLE`, `AgentEnum.PHOENIX`, `AgentEnum.VELINA` gauge definitions)
   - `docs/game/gameplay/combat.md` and `docs/game/screens/战斗画面.md`
