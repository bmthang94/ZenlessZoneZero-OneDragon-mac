"""Exercise real preset discovery, isolated validation and exclusive publication."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
import yaml

from one_dragon.base.conditional_operation.loader import ConditionalOperatorLoader
from one_dragon.utils import os_utils
from zzz_od.application.battle_assistant.auto_battle_config import (
    get_auto_battle_op_config_list,
)
from zzz_od.application.battle_assistant.combo_editor import storage
from zzz_od.application.battle_assistant.combo_editor.model import (
    Rule,
    Step,
    compile_preset,
)
from zzz_od.application.battle_assistant.combo_editor.storage import (
    load_draft,
    save_new,
)
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

if TYPE_CHECKING:
    from zzz_od.context.zzz_context import ZContext

SOURCE = 'Remielle M2 - Phoenix - Velina'


@pytest.fixture
def presets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(os_utils, 'get_work_dir', lambda: str(tmp_path))
    folder = tmp_path / 'config' / 'auto_battle'
    folder.mkdir(parents=True)
    return folder


def compiled() -> dict[str, Any]:
    team = ['remielle', 'velina']
    return compile_preset(
        team,
        {
            'Burst': [
                Step('quick_assist', condition='quick_assist_prompt'),
                Step('basic', 2),
                Step('special', 1),
            ]
        },
        [Rule(agent, 'Burst') for agent in team],
    )


def write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding='utf-8'
    )


def check_selection(name: str, expected: dict[str, Any]) -> None:
    names = [item.value for item in get_auto_battle_op_config_list('auto_battle')]
    assert names.count(name) == 1
    for merged in (True, False):
        loaded = ConditionalOperatorLoader.load_yaml_config(
            ['auto_battle'], name, merged
        )
        assert loaded == expected
        context = AutoBattleContext(cast('ZContext', SimpleNamespace()))
        op = AutoBattleOperator(context, 'auto_battle', name, read_from_merged=merged)
        try:
            assert op.get_template_name() == name
            op.init()
            assert [scene.original_data for scene in op.scenes] == expected['scenes']
            assert not op.is_running
        finally:
            op.dispose()


def test_compiled_reusable_steps_in_separate_process(
    presets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = compiled()
    original['combo_editor'] = {
        'version': 1,
        'combos': {'Burst': ['quick_assist', 'basic', 'special']},
    }
    run = subprocess.run
    roots = []

    def observe(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        root = Path(kwargs['cwd'])
        roots.append(root)
        assert root != presets.parents[1] and not list(presets.iterdir())
        assert (root / 'config/auto_battle/Reusable.yml').is_file()
        return run(*args, **kwargs)

    monkeypatch.setattr(subprocess, 'run', observe)
    assert save_new('Reusable', original) == 'Reusable'
    assert len(roots) == 1 and not roots[0].exists()
    assert Path(os_utils.get_work_dir()) == presets.parents[1]
    assert list(presets.iterdir()) == [presets / 'Reusable.yml']
    check_selection('Reusable', original)
    draft = load_draft('Reusable')
    assert draft == original
    first, second = draft['scenes'][0]['handlers']
    first['sub_handlers'][0]['operations'][1]['press'] = 1.5
    assert second['sub_handlers'][1]['operations'][0]['press'] == 1.5
    assert load_draft('Reusable') == original


def test_real_remielle_edit_preserves_sources(presets: Path) -> None:
    originals = {}
    for suffix in ('sample', 'merged'):
        path = presets / f'{SOURCE}.{suffix}.yml'
        shutil.copyfile(
            Path(__file__).resolve().parents[1] / 'config/auto_battle' / path.name, path
        )
        originals[path] = hashlib.sha256(path.read_bytes()).digest()
    source = load_draft(SOURCE)
    draft = deepcopy(source)
    draft['scenes'][2]['interval'] = 0.15
    assert save_new('Remielle edited', draft) == 'Remielle edited'
    assert load_draft('Remielle edited') == draft
    check_selection('Remielle edited', draft)
    assert source == load_draft(SOURCE) != draft
    assert {p: hashlib.sha256(p.read_bytes()).digest() for p in originals} == originals


def test_templates_remain_references_and_follow_native_precedence(
    presets: Path,
) -> None:
    draft = compiled()
    state = presets.parent / 'auto_battle_state_handler/Team.sample.yml'
    actions = presets.parent / 'auto_battle_operation/Burst.yml'
    write(actions, {'operations': [{'op_name': '按键-普通攻击', 'post_delay': 0.1}]})
    write(actions.with_suffix('.merged.yml'), {'operations': []})
    write(
        state,
        {
            'handlers': [
                {
                    'states': '[前台-蕾米埃尔]',
                    'operations': [{'operation_template': 'Burst'}],
                }
            ]
        },
    )
    draft['scenes'][0]['handlers'] = [{'state_template': 'Team'}]
    write(presets / 'Original.sample.yml', draft)
    write(presets / 'Original.merged.yml', compiled())
    imported = load_draft('Original')
    assert imported == draft
    assert save_new('Copy', imported) == 'Copy'
    assert load_draft('Copy') == draft
    loader = ConditionalOperatorLoader(
        ['auto_battle'],
        'Copy',
        ['auto_battle_operation'],
        ['auto_battle_state_handler'],
    )
    loader.load()
    assert loader.scenes[0].handlers[0].operations[0].op_name == '按键-普通攻击'
    write(state.with_name('Team.yml'), {'handlers': []})
    with pytest.raises(ValueError, match='source changed'):
        save_new('Stale', imported.copy())
    assert not (presets / 'Stale.yml').exists()


@pytest.mark.parametrize('suffix', ['.yml', '.sample.yml', '.merged.yml'])
def test_stale_source_and_normalized_collision(presets: Path, suffix: str) -> None:
    source = presets / f'Café{suffix}'
    write(source, compiled())
    draft = deepcopy(load_draft('Café'))
    with pytest.raises(ValueError, match='already exists'):
        save_new('CAFE\u0301', draft)
    source.write_bytes(source.read_bytes() + b'\n')
    with pytest.raises(ValueError, match='source changed'):
        save_new('Other', draft)
    assert list(presets.iterdir()) == [source]


@pytest.mark.parametrize(
    'name',
    [
        '',
        ' ',
        ' leading',
        'x ',
        '../out',
        '/out',
        'x\\out',
        '.hidden',
        'x.yml',
        'x.MERGED',
        'x.sample',
        'x\0',
        'a／b',
    ],
)
def test_invalid_names(presets: Path, name: str) -> None:
    with pytest.raises(ValueError, match='plain'):
        save_new(name, compiled())
    with pytest.raises(ValueError, match='plain'):
        load_draft(name)
    assert not list(presets.iterdir())


def test_symlinks_and_unsafe_references(presets: Path) -> None:
    outside = presets.parent / 'outside'
    outside.mkdir()
    link = presets / 'Danger.merged.yml'
    link.symlink_to(outside / 'missing')
    with pytest.raises(ValueError):
        load_draft('Danger')
    with pytest.raises(ValueError):
        save_new('danger', compiled())
    link.unlink()
    draft = compiled()
    draft['scenes'][0]['handlers'] = [{'state_template': '../outside'}]
    with pytest.raises(ValueError):
        save_new('Copy', draft)
    templates = presets.parent / 'auto_battle_state_handler'
    templates.symlink_to(outside)
    draft['scenes'][0]['handlers'] = [{'state_template': 'Team'}]
    with pytest.raises(ValueError, match='symlink'):
        save_new('Copy', draft)
    presets.rmdir()
    presets.symlink_to(outside)
    with pytest.raises(ValueError, match='symlink'):
        save_new('Copy', compiled())
    assert not list(outside.iterdir())


@pytest.mark.parametrize(
    'change', ['metadata', 'unknown', 'empty', 'missing', 'handler']
)
def test_invalid_draft_is_never_published(presets: Path, change: str) -> None:
    draft = compiled()
    handler = draft['scenes'][0]['handlers'][0]['sub_handlers'][0]
    if change == 'metadata':
        draft['combo_editor'] = {'version': 2}
    elif change == 'unknown':
        handler['operations'] = [{'op_name': '按键-unsupported'}]
    elif change == 'empty':
        handler['operations'] = []
    elif change == 'missing':
        handler['operations'] = [{'operation_template': 'Missing'}]
    else:
        handler['combo_editor'] = {'version': 1}
    with pytest.raises(ValueError):
        save_new('Invalid', draft)
    assert not list(presets.iterdir())


def test_unsupported_import_stays_read_only(presets: Path) -> None:
    original = compiled()
    original['scenes'][0]['handlers'][0]['unsupported'] = True
    write(presets / 'Original.yml', original)
    draft = load_draft('Original')
    del draft['scenes'][0]['handlers'][0]['unsupported']
    with pytest.raises(ValueError):
        save_new('Copy', draft)
    assert load_draft('Original') == original
    assert not (presets / 'Copy.yml').exists()


def test_concurrent_saves_have_one_winner(presets: Path) -> None:
    barrier = Barrier(2)

    def save(name: str) -> str:
        data = compiled()
        data['author'] = name
        barrier.wait(timeout=10)
        try:
            return save_new(name, data)
        except ValueError as exc:
            assert 'already exists' in str(exc)
            return ''

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = list(filter(None, pool.map(save, ['Race', 'RACE'])))
    assert len(winners) == 1
    assert load_draft(winners[0])['author'] == winners[0]
    assert list(presets.iterdir()) == [presets / f'{winners[0]}.yml']


@pytest.mark.parametrize('failure', ['write', 'link', 'reload', 'replacement'])
def test_cleanup_preserves_other_writers(
    presets: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    target = presets / 'New.yml'
    foreign = b'other writer'
    link = os.link

    def write_failure(fd: int) -> None:
        raise OSError('Disk full')

    def concurrent_link(*args: Any, **kwargs: Any) -> None:
        assert not get_auto_battle_op_config_list('auto_battle')
        target.write_bytes(foreign)
        link(*args, **kwargs)

    def reload_failure(name: str, data: dict[str, Any]) -> None:
        if failure == 'replacement':
            target.unlink()
            target.write_bytes(foreign)
        raise ValueError('Cannot select preset')

    if failure == 'write':
        monkeypatch.setattr(os, 'fsync', write_failure)
    elif failure == 'link':
        monkeypatch.setattr(os, 'link', concurrent_link)
    else:
        monkeypatch.setattr(storage, '_verify_saved', reload_failure)
    with pytest.raises(ValueError, match='Disk full|File exists|Cannot select'):
        save_new('New', compiled())
    if failure in ('link', 'replacement'):
        assert target.read_bytes() == foreign
        assert list(presets.iterdir()) == [target]
    else:
        assert not list(presets.iterdir())


def test_duplicate_yaml_keys_cannot_discard_operations(presets: Path) -> None:
    path = presets / 'Duplicate.yml'
    path.write_text('scenes: []\nscenes: []\n', encoding='utf-8')
    with pytest.raises(ValueError, match='distinct YAML keys'):
        load_draft('Duplicate')


def test_new_source_during_publish_cancels_copy(
    presets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = presets / 'Source.sample.yml'
    write(source, compiled())
    draft = load_draft('Source')
    link = os.link

    def concurrent_source(*args: Any, **kwargs: Any) -> None:
        link(*args, **kwargs)
        source.write_bytes(source.read_bytes() + b'\n')

    monkeypatch.setattr(os, 'link', concurrent_source)
    with pytest.raises(ValueError, match='source changed'):
        save_new('Edited', draft)
    assert list(presets.iterdir()) == [source]
