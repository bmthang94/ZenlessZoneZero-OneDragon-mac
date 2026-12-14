"""Verify structural invariants of the agent-first combo design and game mechanics docs."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DESIGN_DOC = ROOT / 'docs' / 'develop' / 'zzz' / 'combo_agent_first.md'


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
        # Every rectangular node label must be enclosed in double quotes.
        for label in re.findall(r'[A-Za-z0-9_]+\[(.*?)\]', block):
            assert label.startswith('"') and label.endswith('"'), label
