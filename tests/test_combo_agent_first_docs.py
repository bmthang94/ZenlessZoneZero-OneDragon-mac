"""Verify structural invariants of the agent-first combo design and game mechanics docs."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DESIGN_DOC = ROOT / 'docs' / 'develop' / 'zzz' / 'combo_agent_first.md'
MECHANICS_DOC = ROOT / 'docs' / 'game' / 'mechanics' / 'remielle_phoenix_velina.md'
COMBAT_DOC = ROOT / 'docs' / 'game' / 'gameplay' / 'combat.md'
BATTLE_SCREEN_DOC = ROOT / 'docs' / 'game' / 'screens' / '战斗画面.md'


def _frontmatter(path: Path) -> tuple[dict[str, object], str]:
    raw = path.read_text(encoding='utf-8')
    assert raw.startswith('---\n')
    _, rest = raw.split('---\n', 1)
    header, body = rest.split('\n---\n', 1)
    data = yaml.safe_load(header)
    assert isinstance(data, dict)
    return data, body


def test_design_doc_sections_and_cli_surface() -> None:
    content = DESIGN_DOC.read_text(encoding='utf-8')
    for heading in (
        '## Team Description Format (`schema_version: 1`)',
        '## Mapping to Native Scenes and Automatic Safeguards',
        '## Target Behaviour for the Next Rotation Version',
        '### Live Confirmation Required Before Making Yellow-Parry Default',
        '## CLI Surface',
        '## Known Limits',
    ):
        assert heading in content

    for command in ('signals --team', 'validate', 'generate', 'simulate', 'replay', 'install'):
        assert command in content


def test_design_doc_mermaid_follows_project_guidelines() -> None:
    content = DESIGN_DOC.read_text(encoding='utf-8')
    blocks = re.findall(r'```mermaid\n(.*?)```', content, flags=re.DOTALL)
    assert blocks
    for block in blocks:
        assert 'loop' not in block.lower()
        for label in re.findall(r'[A-Za-z0-9_]+\[(.*?)\]', block):
            assert label.startswith('"') and label.endswith('"'), label


def test_remielle_phoenix_velina_mechanics_doc_and_sources() -> None:
    meta, body = _frontmatter(MECHANICS_DOC)
    screen_meta, _ = _frontmatter(BATTLE_SCREEN_DOC)
    assert 'mechanics_name' in meta
    assert meta['involves_screens'] == [screen_meta['screen_name']]
    assert 'last_updated' in meta

    for term in (
        '蕾米埃尔-浮晖',
        '蕾米埃尔-虚曜',
        '菲欧妮-燔焰',
        '菲欧妮-升变',
        '维琳娜-风华',
        'Phase Flow',
        'Purifying Flame',
        'Eye of the Storm',
        'Mindscape',
        '## 6. Sources',
        'https://',
    ):
        assert term in body, term

    combat_text = COMBAT_DOC.read_text(encoding='utf-8')
    assert 'remielle_phoenix_velina.md' in combat_text
