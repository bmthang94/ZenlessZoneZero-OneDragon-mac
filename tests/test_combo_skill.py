"""Verify structure, discoverability symlinks, and separation rules for zzz-od-dev-combo-creation."""

from __future__ import annotations

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SKILL_NAME = 'zzz-od-dev-combo-creation'
ROOT_SKILL_DIR = ROOT / 'skills' / SKILL_NAME
AGENTS_SKILL_DIR = ROOT / '.agents' / 'skills' / SKILL_NAME
CLAUDE_LINK = ROOT / '.claude' / 'skills' / SKILL_NAME
CODEX_LINK = ROOT / '.codex' / 'skills' / SKILL_NAME


def _parse_frontmatter(markdown: str) -> tuple[dict[str, object], str]:
    assert markdown.startswith('---\n')
    _, rest = markdown.split('---\n', 1)
    raw_meta, body = rest.split('\n---\n', 1)
    meta = yaml.safe_load(raw_meta)
    assert isinstance(meta, dict)
    return meta, body


def test_skill_files_copies_and_relative_symlinks_match() -> None:
    for filename in ('SKILL.md', 'design.md'):
        src = ROOT_SKILL_DIR / filename
        dst = AGENTS_SKILL_DIR / filename
        assert src.is_file() and not src.is_symlink()
        assert dst.is_file() and not dst.is_symlink()
        assert src.read_text(encoding='utf-8') == dst.read_text(encoding='utf-8')

    for link in (CLAUDE_LINK, CODEX_LINK):
        assert link.is_symlink()
        target = os.readlink(link)
        assert not os.path.isabs(target)
        assert link.resolve() == AGENTS_SKILL_DIR.resolve()


def test_skill_frontmatter_workflow_and_lessons_without_character_hardcoding() -> None:
    text = (ROOT_SKILL_DIR / 'SKILL.md').read_text(encoding='utf-8')
    meta, body = _parse_frontmatter(text)
    assert meta['name'] == SKILL_NAME
    desc = str(meta['description'])
    assert desc.startswith('Use when')

    for required in (
        'signals --team',
        'docs/game/mechanics/',
        'docs/develop/zzz/combo_agent_first.md',
        'generate',
        'validate',
        'simulate',
        'replay',
        'verify_spend',
        'hold_protection',
        'assist_window',
        'swap_retry_seconds',
    ):
        assert required in body, required

    # Method in SKILL.md, character-specific Chinese gauges in docs/game.
    for character_gauge in ('蕾米埃尔-虚曜', '蕾米埃尔-浮晖', '菲欧妮-燔焰', '维琳娜-风华'):
        assert character_gauge not in body

    design_text = (ROOT_SKILL_DIR / 'design.md').read_text(encoding='utf-8')
    for heading in (
        '## Motivation and Scope',
        '## Placement and Fork Discovery',
        '## Separation of Method, Schema, and Game Mechanics',
        '## Why Live Trace Checks Require Post-Input HUD Evidence',
    ):
        assert heading in design_text
