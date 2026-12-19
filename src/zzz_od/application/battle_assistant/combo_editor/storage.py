"""Read native Auto Battle documents and publish validated copies without replacement."""

from __future__ import annotations

import fcntl
import hashlib
import os
import subprocess
import sys
import tempfile
import unicodedata
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

import yaml

from one_dragon.utils import os_utils, yaml_utils

if TYPE_CHECKING:
    from one_dragon.base.conditional_operation.state_handler import StateHandler
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
    from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
    from zzz_od.context.zzz_context import ZContext

_PRESETS = 'auto_battle'
_TEMPLATES = {
    'state_template': 'auto_battle_state_handler',
    'operation_template': 'auto_battle_operation',
}
_SUFFIXES = ('.merged.yml', '.sample.yml', '.yml')
_OPERATIONAL_FIELDS = {
    'team_list',
    'check_dodge_interval',
    'check_agent_interval',
    'check_chain_interval',
    'check_quick_interval',
    'check_end_interval',
    'target_lock_interval',
    'abnormal_status_interval',
    'auto_lock_interval',
    'auto_turn_interval',
    'fallback_attack_enabled',
}
_DOCUMENT_FIELDS = _OPERATIONAL_FIELDS | {
    'author',
    'homepage',
    'thanks',
    'version',
    'introduction',
    'combo_editor',
    'scenes',
}


@dataclass(frozen=True)
class PresetSources:
    """Filenames for the current mode and the two editable alternatives."""

    use_merged_file: bool
    source_file: str | None
    merged_file: str | None

    @property
    def active_file(self) -> str | None:
        return (self.merged_file if self.use_merged_file else None) or self.source_file


class SourceChoiceRequired(ValueError):
    """The caller must show the available files before retrying with a choice."""

    def __init__(self, sources: PresetSources, message: str) -> None:
        super().__init__(message)
        self.sources: PresetSources = sources


class Draft(dict[str, Any]):
    """Carry provenance across edits without adding fields to the native mapping."""

    def __init__(
        self,
        data: dict[str, Any],
        name: str,
        sources: PresetSources,
        files: dict[Path, bytes],
        documents: tuple[Path, ...],
    ) -> None:
        super().__init__(data)
        self.name: str = name
        self.sources: PresetSources = sources
        self.filename: str = documents[0].name
        self.files: dict[Path, bytes] = files
        self.documents: tuple[Path, ...] = documents
        self.original: bytes = files[documents[0]]

    def copy(self) -> Draft:
        return Draft(self, self.name, self.sources, self.files, self.documents)

    def check_source(self) -> None:
        files = _variants(self.name)
        for path in self.documents:
            if files.get(path) != self.files[path]:
                raise ValueError('The source changed. Reopen the preset before saving.')
            files.update(_templates(_parse(files[path])))
        if files != self.files:
            raise ValueError('The source changed. Reopen the preset before saving.')


def _key(name: str) -> str:
    return unicodedata.normalize('NFKC', name).casefold()


def _check_name(name: str) -> None:
    if isinstance(name, str):
        key = _key(name)
        if (
            key
            and key.strip() == key
            and key.isprintable()
            and not key.startswith('.')
            and not any(c in key for c in '/\\:*?"<>|')
            and not key.endswith(('.', '.merged', '.sample', '.yml', '.yaml'))
        ):
            return
    raise ValueError(
        'Enter a plain preset or template name without paths or file suffixes.'
    )


def _directory(folder: str) -> Path:
    config = Path(os_utils.get_work_dir()) / 'config'
    directory = config / folder
    if config.is_symlink() or directory.is_symlink():
        raise ValueError(
            f'Use a real configuration directory instead of a symlink: {directory}'
        )
    return directory


def _check_available(directory: Path, name: str, *, published: bool = False) -> None:
    candidates = {_key(name + suffix) for suffix in _SUFFIXES}
    for path in directory.iterdir():
        if published and path.name == f'{name}.yml' and not path.is_symlink():
            continue
        if _key(path.name) in candidates:
            raise ValueError(f'Preset {name!r} already exists. Choose another name.')


def _read(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Expected a regular preset or template file: {path.name}')
    return path.read_bytes()


class _DocumentLoader(yaml_utils.SafeLoader):
    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[str, Any]:
        # PyYAML normally overwrites an earlier operations list on duplicate keys.
        keys = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.value in keys:
                raise ValueError(
                    f'Use distinct YAML keys at line {key.start_mark.line + 1}.'
                )
            keys.add(key.value)
        return super().construct_mapping(node, deep=deep)


def _parse(content: bytes) -> dict[str, Any]:
    data = yaml.load(content.decode('utf-8'), Loader=_DocumentLoader)
    if not isinstance(data, dict):
        raise ValueError('Use a YAML mapping for the preset or template.')
    return data


def _templates(data: dict[str, Any]) -> dict[Path, bytes]:
    """Copy only reachable files. Nested native lookups ignore merged variants."""
    files: dict[Path, bytes] = {}
    seen: dict[int, object] = {}

    def visit(value: Any) -> None:
        if not isinstance(value, (dict, list)) or id(value) in seen:
            return
        seen[id(value)] = value
        if isinstance(value, list):
            for item in value:
                visit(item)
            return
        for key, item in value.items():
            if key in _TEMPLATES:
                _check_name(item)
                directory = _directory(_TEMPLATES[key])
                path = directory / f'{item}.yml'
                if not path.exists() and not path.is_symlink():
                    path = directory / f'{item}.sample.yml'
                if path not in files:
                    files[path] = _read(path)
                    visit(_parse(files[path]))
            else:
                visit(item)

    visit(data)
    return files


def _variants(name: str) -> dict[Path, bytes]:
    _check_name(name)
    directory = _directory(_PRESETS)
    files = {}
    for suffix in _SUFFIXES:
        path = directory / f'{name}{suffix}'
        if path.exists() or path.is_symlink():
            files[path] = _read(path)
    return files


def _behavior(name: str, data: dict[str, Any], merged: bool) -> dict[str, Any]:
    """Use native defaults without initializing or registering an operator."""
    from zzz_od.application.battle_assistant.combo_editor.rules import expand_preset
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
    from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

    _check_document(data)
    battle = AutoBattleContext(cast('ZContext', SimpleNamespace()))
    operator = AutoBattleOperator(battle, _PRESETS, name, read_from_merged=merged)
    if operator.get_template_name() != name:
        raise ValueError('The operator selected a fallback preset.')
    operator.load_other_info(data)
    return {
        'scenes': expand_preset(data)['scenes'],
        **{key: getattr(operator, key) for key in _OPERATIONAL_FIELDS},
    }


def load_draft(
    name: str,
    *,
    use_merged_file: bool = True,
    choice: Literal['active', 'source', 'merged'] | None = None,
) -> Draft:
    """Keep equivalent source references. Pass the current Auto Battle setting.

    On SourceChoiceRequired show the filenames and retry with an explicit choice.
    Use deepcopy to retain checks for every sibling and compared template.
    """
    try:
        files = _variants(name)
        if not files:
            raise ValueError(f'Preset {name!r} is missing. Refresh the preset list.')
        directory = _directory(_PRESETS)
        plain = directory / f'{name}.yml'
        source = plain if plain in files else directory / f'{name}.sample.yml'
        merged = directory / f'{name}.merged.yml'
        sources = PresetSources(
            use_merged_file,
            source.name if source in files else None,
            merged.name if merged in files else None,
        )
        options = {
            'active': sources.active_file,
            'source': sources.source_file,
            'merged': sources.merged_file,
        }
        filename = options.get('active' if choice is None else choice)
        if filename is None:
            raise SourceChoiceRequired(
                sources,
                f'{name!r} is unavailable in the requested mode. Choose an available file.',
            )

        if choice is None and source in files and merged in files:
            try:
                data = _parse(files[source])
                other = _parse(files[merged])
                files.update(_templates(data))
                if data != other:
                    files.update(_templates(other))
                    if _behavior(name, data, False) != _behavior(name, other, True):
                        raise ValueError('The expanded scenes or settings differ.')
            except (ValueError, OSError, yaml.YAMLError, RecursionError) as exc:
                raise SourceChoiceRequired(
                    sources, f'Choose {source.name} or {merged.name}. {exc}'
                ) from exc
            return Draft(data, name, sources, files, (source, merged))

        selected = directory / filename
        data = _parse(files[selected])
        files.update(_templates(data))
        return Draft(data, name, sources, files, (selected,))
    except (OSError, yaml.YAMLError, RecursionError) as exc:
        raise ValueError(
            f'Cannot open preset {name!r}. Check its YAML and files: {exc}'
        ) from exc


def _check_document(data: dict[str, Any]) -> None:
    for field in data:
        # Native presets keep reusable YAML anchors under t-* keys.
        if not isinstance(field, str) or (
            field not in _DOCUMENT_FIELDS and not field.startswith('t-')
        ):
            raise ValueError(
                f'Unsupported preset field {field!r}. Open this preset read-only.'
            )
    if 'combo_editor' in data:
        metadata = data['combo_editor']
        if (
            not isinstance(metadata, dict)
            or type(metadata.get('version')) is not int
            or metadata['version'] != 1
        ):
            raise ValueError(
                'Unsupported combo editor version. Open this preset read-only.'
            )


def _check_leaves(handlers: list[StateHandler]) -> None:
    if not handlers:
        raise ValueError('Add at least one handler to each scene.')
    for handler in handlers:
        if handler.sub_handlers:
            _check_leaves(handler.sub_handlers)
        elif not handler.op_list or any(op is None for op in handler.op_list):
            raise ValueError('Add a supported operation to each leaf.')


def _checked_operator(
    battle: AutoBattleContext, name: str, merged: bool, expected: dict[str, Any]
) -> AutoBattleOperator:
    from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator

    operator = AutoBattleOperator(battle, _PRESETS, name, read_from_merged=merged)
    try:
        if operator.get_template_name() != name:
            raise ValueError('The operator selected a fallback preset.')
        operator.init()
        if [scene.original_data for scene in operator.scenes] != expected['scenes']:
            raise ValueError(
                'The selected scenes differ. Check the active preset variant.'
            )
        if any(getattr(operator, key) != expected[key] for key in _OPERATIONAL_FIELDS):
            raise ValueError(
                'The selected settings differ. Check the active preset variant.'
            )
        for scene in operator.scenes:
            _check_leaves(scene.handlers)
        return operator
    except Exception:
        operator.dispose()
        raise


def _check_operators(name: str, expected: dict[str, Any]) -> None:
    from one_dragon.base.conditional_operation.loader import ConditionalOperatorLoader
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext

    behavior = _behavior(name, expected, False)
    if not behavior['scenes']:
        raise ValueError('Add at least one scene before saving.')
    for merged in (False, True):
        if (
            ConditionalOperatorLoader.load_yaml_config([_PRESETS], name, merged)
            != expected
        ):
            raise ValueError('The selected preset differs from the draft.')
        battle = AutoBattleContext(cast('ZContext', SimpleNamespace()))
        _checked_operator(battle, name, merged, behavior).dispose()


def verify_selection(ctx: ZContext, name: str, draft: dict[str, Any]) -> None:
    """Verify a saved plain preset before assigning its name in Battle Assistant.

    The next matching load repeats the checks against the same file snapshots.
    Keep the original Draft for template references. A plain mapping cannot
    establish which template bytes were validated. No battle is started here.
    """
    from zzz_od.application.battle_assistant.combo_editor.rules import validate_preset
    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext

    try:
        merged = ctx.battle_assistant_config.use_merged_file
        saved = load_draft(name, use_merged_file=merged, choice='source')
        if saved.filename != f'{name}.yml' or saved != draft:
            raise ValueError(
                'The saved preset changed. Reopen it and validate a new copy.'
            )
        for path, content in _templates(saved).items():
            if not isinstance(draft, Draft) or draft.files.get(path) != content:
                raise ValueError(
                    'A template changed or lacks a snapshot. Reopen the saved preset.'
                )
        validate_preset(saved)
        expected = _behavior(name, saved, False)
        active = saved
        if saved.sources.active_file != saved.filename:
            active = load_draft(name, use_merged_file=merged, choice='active')
            validate_preset(active)

        def load(battle: AutoBattleContext, current_mode: bool) -> AutoBattleOperator:
            if current_mode != merged:
                raise ValueError(
                    'Auto Battle mode changed. Select the saved preset again.'
                )
            saved.check_source()
            if active is not saved:
                active.check_source()
            return _checked_operator(battle, name, merged, expected)

        isolated = AutoBattleContext(cast('ZContext', SimpleNamespace()))
        preview = load(isolated, merged)
        from zzz_od.application.battle_assistant.auto_battle.managed_p3_scope import (
            is_guarded_p3_selection,
        )
        guarded_p3 = is_guarded_p3_selection(preview)
        preview.dispose()
        ctx.auto_battle_context.prepare_verified_selection(name, load, guarded_p3=guarded_p3)
    except (
        OSError,
        yaml.YAMLError,
        TypeError,
        KeyError,
        RuntimeError,
        AttributeError,
    ) as exc:
        raise ValueError(
            f'Cannot verify {name!r}. Reopen the saved preset: {exc}'
        ) from exc


def _validate_child(name: str) -> None:
    # This entry point runs only in a fresh Python process, before logging imports.
    os_utils.set_work_dir(Path.cwd())
    from zzz_od.application.battle_assistant.combo_editor.rules import validate_preset

    path = _directory(_PRESETS) / f'{name}.yml'
    for document in (Path('original'), path):
        if document.exists():
            data = _parse(_read(document))
            _check_document(data)
            data.pop('combo_editor', None)
            validate_preset(data)
    _check_operators(name, _parse(_read(path)))
    Path('validated').touch(exist_ok=False)


def _validate(
    name: str, content: bytes, files: dict[Path, bytes], original: bytes | None
) -> None:
    if os_utils.run_in_exe():
        raise ValueError(
            'Use the Python installation to validate and save this preset.'
        )
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp) / 'config'
        (root / _PRESETS).mkdir(parents=True)
        (root / _PRESETS / f'{name}.yml').write_bytes(content)
        if original is not None:
            (Path(temp) / 'original').write_bytes(original)
        for path, raw in files.items():
            folder = root / path.parent.name
            folder.mkdir(exist_ok=True)
            (folder / path.name).write_bytes(raw)
        result = subprocess.run(
            [sys.executable, '-m', __name__, name],
            cwd=temp,
            env={**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[4])},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if result.returncode or not (Path(temp) / 'validated').is_file():
            error = result.stderr.strip().splitlines()
            reason = (
                error[-1] if error else f'validator exited with {result.returncode}'
            )
            raise ValueError(f'Cannot validate {name!r}. Check the preset: {reason}')


def _verify_saved(name: str, data: dict[str, Any]) -> None:
    from one_dragon.base.conditional_operation.loader import ConditionalOperatorLoader
    from zzz_od.application.battle_assistant.auto_battle_config import (
        get_auto_battle_op_config_list,
    )

    if name not in {item.value for item in get_auto_battle_op_config_list(_PRESETS)}:
        raise ValueError(
            'Cannot select the new preset. Refresh and try a different name.'
        )
    for merged in (False, True):
        selected = ConditionalOperatorLoader.load_yaml_config([_PRESETS], name, merged)
        if selected != data:
            raise ValueError('The new preset was shadowed. Choose another name.')


def _publish(
    name: str,
    content: bytes,
    data: dict[str, Any],
    draft: dict[str, Any],
    files: dict[Path, bytes],
) -> None:
    directory = _directory(_PRESETS)
    target = f'{name}.yml'
    staging = f'.{uuid4().hex}.tmp'

    def check_dependencies() -> None:
        if isinstance(draft, Draft):
            draft.check_source()
        if _templates(data) != files:
            raise ValueError('A template changed. Reopen the preset before saving.')

    # Serialize normalized-name checks across editor processes. A hard link also
    # protects against unrelated writers creating the exact path during publication.
    folder = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)
        _check_available(directory, name)
        fd = os.open(
            staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder
        )
        owned = os.fstat(fd)

        def is_owned(filename: str) -> bool:
            try:
                return os.path.samestat(
                    owned, os.stat(filename, dir_fd=folder, follow_symlinks=False)
                )
            except FileNotFoundError:
                return False

        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            check_dependencies()
            if not is_owned(staging) or _read(directory / staging) != content:
                raise ValueError('Staged preset changed. Try saving again.')
            os.link(
                staging,
                target,
                src_dir_fd=folder,
                dst_dir_fd=folder,
                follow_symlinks=False,
            )
            try:
                _check_available(directory, name, published=True)
                _verify_saved(name, data)
                check_dependencies()
                if not is_owned(target):
                    raise ValueError(
                        'Another writer changed the saved file. Refresh the list.'
                    )
            except Exception:
                if is_owned(target) and _read(directory / target) == content:
                    os.unlink(target, dir_fd=folder)
                raise
        finally:
            if is_owned(staging):
                os.unlink(staging, dir_fd=folder)
    finally:
        os.close(folder)


def save_new(name: str, draft: dict[str, Any]) -> str:
    """Validate and exclusively publish one discoverable plain preset."""
    _check_name(name)
    if not isinstance(draft, dict):
        raise ValueError('Select a native preset mapping.')
    _check_document(draft)
    try:
        directory = _directory(_PRESETS)
        directory.mkdir(parents=True, exist_ok=True)
        _check_available(directory, name)
        content = yaml.safe_dump(
            dict(draft), allow_unicode=True, sort_keys=False
        ).encode()
        data = _parse(content)
        if data != draft:
            raise ValueError('Use values that round-trip through native YAML.')
        files = _templates(data)
        original = None
        validation_files = files.copy()
        if isinstance(draft, Draft):
            draft.check_source()
            original = draft.original
            validation_files.update(_templates(_parse(original)))
        _validate(name, content, validation_files, original)
        _publish(name, content, data, draft, files)
    except (OSError, subprocess.SubprocessError, yaml.YAMLError, RecursionError) as exc:
        raise ValueError(
            f'Cannot save {name!r}. Check the preset and file access: {exc}'
        ) from exc
    return name


@dataclass(frozen=True)
class InstallResult:
    """Outcome of publishing or replacing a plain preset via install_preset."""

    name: str
    path: str
    sha256: str
    replaced: bool
    backup_path: str | None = None


def _write_backup(backup_dir: Path, name: str, old_bytes: bytes) -> Path:
    if backup_dir.is_symlink():
        raise ValueError(f'Backup directory cannot be a symlink: {backup_dir}')
    for parent in (backup_dir, *backup_dir.parents):
        if parent.exists() and parent.is_symlink():
            raise ValueError(f'Backup path contains a symlink: {parent}')
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')
    digest8 = hashlib.sha256(old_bytes).hexdigest()[:8]
    dir_fd = os.open(backup_dir, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for attempt in range(100):
            suffix = '' if attempt == 0 else f'-{attempt}'
            filename = f'{name}.{stamp}-{digest8}{suffix}.yml.bak'
            try:
                fd = os.open(
                    filename,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=dir_fd,
                )
            except FileExistsError:
                continue
            with os.fdopen(fd, 'wb') as stream:
                stream.write(old_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            return backup_dir / filename
    finally:
        os.close(dir_fd)
    raise ValueError(f'Could not allocate a unique backup file in {backup_dir}.')


def _stage_bytes(folder: int, filename: str, payload: bytes) -> os.stat_result:
    fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
    owned = os.fstat(fd)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    return owned


def install_preset(
    name: str,
    draft: dict[str, Any],
    *,
    replace: bool = False,
    backup_dir: Path | None = None,
    check_touch: bool = True,
) -> InstallResult:
    """Validate and install a plain preset, creating a timestamped backup on --replace."""
    from zzz_od.application.battle_assistant.combo_editor.rules import validate_preset
    from zzz_od.application.battle_assistant.combo_editor.touch import (
        validate_touch_preset,
    )

    _check_name(name)
    if not isinstance(draft, dict):
        raise ValueError('Select a native preset mapping.')
    _check_document(draft)
    validate_preset(draft)
    if check_touch:
        validate_touch_preset(draft)

    try:
        directory = _directory(_PRESETS)
        directory.mkdir(parents=True, exist_ok=True)
        content = yaml.safe_dump(
            dict(draft), allow_unicode=True, sort_keys=False
        ).encode()
        data = _parse(content)
        if data != draft:
            raise ValueError('Use values that round-trip through native YAML.')
        files = _templates(data)
        _validate(name, content, files.copy(), None)

        target = f'{name}.yml'
        candidates = {_key(name + suffix) for suffix in _SUFFIXES}
        digest = hashlib.sha256(content).hexdigest()

        folder = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX)
            collisions = [
                entry.name
                for entry in directory.iterdir()
                if _key(entry.name) in candidates
            ]
            if not collisions:
                staging = f'.{uuid4().hex}.tmp'
                owned = _stage_bytes(folder, staging, content)
                try:
                    os.link(
                        staging,
                        target,
                        src_dir_fd=folder,
                        dst_dir_fd=folder,
                        follow_symlinks=False,
                    )
                    try:
                        _check_available(directory, name, published=True)
                        _verify_saved(name, data)
                        if not os.path.samestat(
                            owned,
                            os.stat(target, dir_fd=folder, follow_symlinks=False),
                        ):
                            raise ValueError(
                                'Another writer changed the saved file. Refresh the list.'
                            )
                    except Exception:
                        if _read(directory / target) == content:
                            os.unlink(target, dir_fd=folder)
                        raise
                finally:
                    with suppress(FileNotFoundError):
                        os.unlink(staging, dir_fd=folder)
                return InstallResult(
                    name=name,
                    path=str(directory / target),
                    sha256=digest,
                    replaced=False,
                    backup_path=None,
                )

            if not replace:
                raise ValueError(
                    f'Preset {name!r} already exists. Pass --replace to create a backup and overwrite it.'
                )
            if collisions != [target]:
                raise ValueError(
                    f'Preset {name!r} conflicts with existing variant(s) {sorted(collisions)!r}; '
                    'refusing to overwrite .sample/.merged or differently-cased files.'
                )
            old_bytes = _read(directory / target)
            resolved_backup_dir = (
                backup_dir
                if backup_dir is not None
                else Path(os_utils.get_work_dir()) / '.debug' / 'combo_backups'
            )
            backup_file = _write_backup(resolved_backup_dir, name, old_bytes)

            staging = f'.{uuid4().hex}.tmp'
            owned = _stage_bytes(folder, staging, content)
            try:
                os.replace(staging, target, src_dir_fd=folder, dst_dir_fd=folder)
            except Exception:
                with suppress(FileNotFoundError):
                    os.unlink(staging, dir_fd=folder)
                raise

            try:
                _check_available(directory, name, published=True)
                _verify_saved(name, data)
                if not os.path.samestat(
                    owned, os.stat(target, dir_fd=folder, follow_symlinks=False)
                ):
                    raise ValueError(
                        'Another writer changed the replaced file. Refresh the list.'
                    )
            except Exception:
                restore = f'.{uuid4().hex}.restore.tmp'
                _stage_bytes(folder, restore, old_bytes)
                os.replace(restore, target, src_dir_fd=folder, dst_dir_fd=folder)
                raise

            return InstallResult(
                name=name,
                path=str(directory / target),
                sha256=digest,
                replaced=True,
                backup_path=str(backup_file),
            )
        finally:
            os.close(folder)
    except (OSError, subprocess.SubprocessError, yaml.YAMLError, RecursionError) as exc:
        raise ValueError(
            f'Cannot install {name!r}. Check the preset and file access: {exc}'
        ) from exc


if __name__ == '__main__':
    _validate_child(sys.argv[1])
