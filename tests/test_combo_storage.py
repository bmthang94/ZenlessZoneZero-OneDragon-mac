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
from one_dragon.base.conditional_operation.operation_executor import OperationExecutor
from one_dragon.base.conditional_operation.state_recorder import StateRecord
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
    from collections.abc import Iterator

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
    with pytest.raises(storage.SourceChoiceRequired):
        load_draft('Original')
    imported = load_draft('Original', choice='source')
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


def single_action(action: str) -> dict[str, Any]:
    return compile_preset(
        ['remielle'], {'Hit': [Step(action)]}, [Rule('remielle', 'Hit')]
    )


@pytest.mark.parametrize('merged', [False, True])
@pytest.mark.parametrize('suffix', ['.yml', '.sample.yml'])
def test_divergent_variants_require_choice(
    presets: Path, merged: bool, suffix: str
) -> None:
    source = single_action('basic')
    combined = single_action('special')
    write(presets / 'X.sample.yml', combined)
    write(presets / f'X{suffix}', source)
    write(presets / 'X.merged.yml', combined)
    originals = {path: path.read_bytes() for path in presets.iterdir()}
    with pytest.raises(ValueError, match='differ'):
        load_draft('X')
    with pytest.raises(storage.SourceChoiceRequired) as error:
        load_draft('X', use_merged_file=merged)
    info = error.value.sources
    assert info.use_merged_file is merged
    assert info.source_file == f'X{suffix}'
    assert info.merged_file == 'X.merged.yml'
    assert info.active_file == (info.merged_file if merged else info.source_file)
    draft = load_draft('X', use_merged_file=merged, choice='active')
    assert draft.sources == info
    assert draft.filename == info.active_file
    assert draft == ConditionalOperatorLoader.load_yaml_config(
        ['auto_battle'], 'X', merged
    )
    assert load_draft('X', use_merged_file=merged, choice='source') == source
    assert load_draft('X', use_merged_file=merged, choice='merged') == combined
    save_new('Copy', deepcopy(draft))
    check_selection('Copy', combined if merged else source)
    assert all(path.read_bytes() == content for path, content in originals.items())
    sibling = info.source_file if merged else info.merged_file
    (presets / sibling).write_bytes(b'{}')
    with pytest.raises(ValueError, match='source changed'):
        save_new('Stale', draft.copy())


def test_equivalent_templates_keep_references_and_track_dependencies(
    presets: Path,
) -> None:
    source = single_action('basic')
    combined = deepcopy(source)
    combined.update(author='Different', check_agent_interval=0.5)
    handler = source['scenes'][0]['handlers'][0]
    template = presets.parent / 'auto_battle_operation/Hit.sample.yml'
    write(template, {'operations': handler['operations']})
    handler['operations'] = [{'operation_template': 'Hit'}]
    write(presets / 'X.sample.yml', source)
    write(presets / 'X.merged.yml', combined)
    draft = load_draft('X')
    assert draft == source
    assert draft.filename == 'X.sample.yml'
    assert draft.sources.active_file == 'X.merged.yml'
    assert load_draft('X', choice='active') == combined
    write(template.with_name('Hit.yml'), {'operations': [{'op_name': '按键-特殊攻击'}]})
    with pytest.raises(ValueError, match='source changed'):
        save_new('Stale', draft)
    with pytest.raises(storage.SourceChoiceRequired):
        load_draft('X')


@pytest.mark.parametrize(
    'key,value',
    [
        ('fallback_attack_enabled', True),
        ('auto_turn_interval', 1),
        ('check_agent_interval', 0.25),
        ('team_list', [['蕾米埃尔', '维琳娜']]),
    ],
)
def test_operational_difference_requires_choice(
    presets: Path, key: str, value: Any
) -> None:
    data = single_action('basic')
    write(presets / 'X.yml', data)
    write(presets / 'X.merged.yml', {**data, key: value})
    with pytest.raises(ValueError, match='differ'):
        load_draft('X')


def test_merged_only_never_imports_fallback(presets: Path) -> None:
    data = single_action('basic')
    write(presets / 'X.merged.yml', data)
    write(presets / '全配队通用.yml', single_action('special'))
    assert load_draft('X') == data
    for choice in (None, 'active', 'source'):
        with pytest.raises(storage.SourceChoiceRequired) as error:
            load_draft('X', use_merged_file=False, choice=choice)
        assert error.value.sources.active_file is None
        assert error.value.sources.source_file is None
        assert error.value.sources.merged_file == 'X.merged.yml'
    assert load_draft('X', use_merged_file=False, choice='merged') == data


@pytest.fixture
def selection_context(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[ZContext, list[str]]]:
    ctx = SimpleNamespace(battle_assistant_config=SimpleNamespace(use_merged_file=True))
    battle = AutoBattleContext(cast('ZContext', ctx))
    ctx.auto_battle_context = battle
    # Skip model loading and updates to shared detector intervals.
    for detector in (battle.dodge_context, battle.target_context):
        monkeypatch.setattr(detector, 'init_auto_op', lambda auto_op: None)
    calls: list[str] = []
    battle.normal_attack = lambda **_: calls.append('basic')
    battle.special_attack = lambda **_: calls.append('special')
    try:
        yield cast('ZContext', ctx), calls
    finally:
        for operator in list(battle.state_record_service.op_list):
            operator.dispose()


def dispatch(ctx: ZContext, name: str) -> AutoBattleOperator:
    battle = ctx.auto_battle_context
    battle.init_auto_op(name, sub_dir='auto_battle')
    op = battle.auto_op
    assert op is not None
    now = 1_800_000_000.0
    battle.state_record_service.update_state(StateRecord('前台-蕾米埃尔', now))
    match = op.normal_scene.match_execution(now)
    assert OperationExecutor(match.op_list, now).run_async().result(timeout=3)
    return op


@pytest.mark.parametrize('merged', [True, False])
def test_same_context_dispatch_after_missing_preset_is_saved(
    presets: Path, selection_context: tuple[ZContext, list[str]], merged: bool
) -> None:
    write(presets / '全配队通用.yml', single_action('special'))
    ctx, calls = selection_context
    ctx.battle_assistant_config.use_merged_file = merged
    fallback = dispatch(ctx, 'New')
    assert fallback.get_template_name() == '全配队通用'
    save_new('New', single_action('basic'))
    assert ctx.auto_battle_context.auto_op is fallback
    actual = dispatch(ctx, 'New')
    assert actual.get_template_name() == 'New'
    assert calls == ['special', 'basic']
    if merged:
        assert dispatch(ctx, 'New') is actual
        assert dispatch(ctx, '全配队通用') is fallback


def test_explicit_choice_validates_the_selected_original(presets: Path) -> None:
    source = single_action('basic')
    combined = single_action('special')
    combined['scenes'][0]['handlers'][0]['unsupported'] = True
    write(presets / 'X.yml', source)
    write(presets / 'X.merged.yml', combined)
    draft = load_draft('X', choice='active').copy()
    assert draft.filename == 'X.merged.yml'
    del draft['scenes'][0]['handlers'][0]['unsupported']
    with pytest.raises(ValueError, match='unsupported'):
        save_new('Invalid', draft)
    assert not (presets / 'Invalid.yml').exists()
    editable = load_draft('X', choice='source')
    save_new('Copy', editable)
    assert load_draft('Copy') == source


def test_source_mode_tracks_new_merged_sibling(presets: Path) -> None:
    write(presets / 'X.yml', single_action('basic'))
    draft = load_draft('X', use_merged_file=False)
    assert draft.sources.active_file == draft.filename == 'X.yml'
    assert draft.sources.merged_file is None
    with pytest.raises(storage.SourceChoiceRequired):
        load_draft('X', choice='merged')
    write(presets / 'X.merged.yml', single_action('special'))
    with pytest.raises(ValueError, match='source changed'):
        save_new('Stale', draft)


@pytest.mark.parametrize('merged', [True, False])
def test_verified_selection_replaces_only_the_republished_name(
    presets: Path, selection_context: tuple[ZContext, list[str]], merged: bool
) -> None:
    ctx, calls = selection_context
    battle = ctx.auto_battle_context
    ctx.battle_assistant_config.use_merged_file = merged
    write(presets / 'Other.yml', single_action('special'))
    unrelated = dispatch(ctx, 'Other')
    path = presets / 'X.yml'
    write(path, single_action('special'))
    old = dispatch(ctx, 'X')
    path.unlink()
    expected = single_action('basic')
    expected['check_quick_interval'] = 0.25
    save_new('X', expected)
    content = path.read_bytes()
    assert storage.verify_selection(ctx, 'X', expected) is None
    assert battle.auto_op is old
    assert calls == ['special', 'special']
    actual = dispatch(ctx, 'X')
    assert actual.get_template_name() == 'X'
    assert actual.check_quick_interval == 0.25
    assert calls[-1] == 'basic'
    assert path.read_bytes() == content
    if merged:
        assert old not in battle.state_record_service.op_list
        assert dispatch(ctx, 'X') is actual
        assert dispatch(ctx, 'Other') is unrelated


@pytest.mark.parametrize('change', ['missing', 'actions', 'settings', 'shadow'])
def test_selection_rejects_changes_before_and_after_verification(
    presets: Path, selection_context: tuple[ZContext, list[str]], change: str
) -> None:
    ctx, calls = selection_context
    expected = single_action('basic')
    path = presets / 'X.yml'
    write(path, expected)
    write(presets / '全配队通用.yml', expected)
    storage.verify_selection(ctx, 'X', expected)
    if change == 'missing':
        path.unlink()
    elif change == 'actions':
        write(path, single_action('special'))
    elif change == 'settings':
        write(path, {**expected, 'auto_lock_interval': 2})
    else:
        write(presets / 'X.merged.yml', {**expected, 'fallback_attack_enabled': True})
    with pytest.raises(ValueError):
        ctx.auto_battle_context.init_auto_op('X')
    with pytest.raises(ValueError):
        storage.verify_selection(ctx, 'X', expected)
    assert not calls
    assert not ctx.auto_battle_context.state_record_service.op_list


def test_selection_checks_current_mode_and_rechecks_mode_at_load(
    presets: Path, selection_context: tuple[ZContext, list[str]]
) -> None:
    ctx, calls = selection_context
    expected = single_action('basic')
    write(presets / 'X.yml', expected)
    write(presets / 'X.merged.yml', single_action('special'))
    ctx.battle_assistant_config.use_merged_file = False
    storage.verify_selection(ctx, 'X', expected)
    ctx.battle_assistant_config.use_merged_file = True
    with pytest.raises(ValueError, match='mode'):
        ctx.auto_battle_context.init_auto_op('X')
    assert not calls
    ctx.battle_assistant_config.use_merged_file = False
    storage.verify_selection(ctx, 'X', expected)
    dispatch(ctx, 'X')
    assert calls == ['basic']


def test_selection_does_not_replace_a_running_operator(
    presets: Path,
    selection_context: tuple[ZContext, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, calls = selection_context
    expected = single_action('basic')
    write(presets / 'X.yml', expected)
    old = dispatch(ctx, 'X')
    storage.verify_selection(ctx, 'X', expected)
    monkeypatch.setattr(old, 'is_running', True)
    with pytest.raises(ValueError, match='Stop'):
        storage.verify_selection(ctx, 'X', expected)
    with pytest.raises(ValueError, match='Stop'):
        ctx.auto_battle_context.init_auto_op('X')
    assert ctx.auto_battle_context.auto_op is old and old.is_running
    assert calls == ['basic']


def test_selection_checks_saved_template_actions(
    presets: Path, selection_context: tuple[ZContext, list[str]]
) -> None:
    ctx, calls = selection_context
    source = single_action('basic')
    handler = source['scenes'][0]['handlers'][0]
    template = presets.parent / 'auto_battle_operation/Hit.yml'
    write(template, {'operations': handler['operations']})
    handler['operations'] = [{'operation_template': 'Hit'}]
    write(presets / 'Source.yml', source)
    draft = load_draft('Source')
    save_new('X', draft)
    storage.verify_selection(ctx, 'X', draft)
    dispatch(ctx, 'X')
    assert calls == ['basic']
    write(template, {'operations': [{'op_name': '按键-特殊攻击'}]})
    with pytest.raises(ValueError, match='template'):
        storage.verify_selection(ctx, 'X', draft)


def test_equivalent_merged_selection_preserves_unrelated_cache_and_rechecks_template(
    presets: Path, selection_context: tuple[ZContext, list[str]]
) -> None:
    ctx, calls = selection_context
    expected = single_action('basic')
    write(presets / 'X.yml', expected)
    write(presets / 'Other.yml', single_action('special'))
    unrelated = dispatch(ctx, 'Other')
    active = deepcopy(expected)
    active['check_agent_interval'] = 0.5
    handler = active['scenes'][0]['handlers'][0]
    template = presets.parent / 'auto_battle_operation/Hit.yml'
    write(template, {'operations': handler['operations']})
    handler['operations'] = [{'operation_template': 'Hit'}]
    write(presets / 'X.merged.yml', active)
    storage.verify_selection(ctx, 'X', expected)
    assert dispatch(ctx, 'Other') is unrelated
    write(template, {'operations': [{'op_name': '按键-特殊攻击'}]})
    with pytest.raises(ValueError, match='changed'):
        ctx.auto_battle_context.init_auto_op('X')
    with pytest.raises(ValueError, match='scenes differ'):
        storage.verify_selection(ctx, 'X', expected)
    assert ctx.auto_battle_context.state_record_service.op_list == {unrelated}
    assert calls == ['special', 'special']
