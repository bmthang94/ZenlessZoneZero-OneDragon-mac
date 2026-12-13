from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest
from pygit2 import Signature, init_repository

from one_dragon.envs import update_service
from one_dragon.envs.env_config import EnvConfig
from one_dragon.envs.git_service import GitService
from one_dragon.envs.project_config import ProjectConfig
from one_dragon.envs.repo_config import RepoConfig, RepositoryItem
from one_dragon.envs.update_service import UpdateService


def test_launcher_tag_lookup_preserves_fetch_and_push_urls(tmp_path: Path) -> None:
    source_dir = tmp_path / 'source'
    source = init_repository(str(source_dir), bare=True)
    author = Signature('Local test', 'local-test@example.invalid')
    commit = source.create_commit(
        'HEAD', author, author, 'Local fixture', source.TreeBuilder().write(), [],
    )
    source.references.create('refs/tags/1.2.3', commit)
    source.references.create('refs/tags/1.3.0b1', commit)

    checkout_dir = tmp_path / 'checkout'
    checkout = init_repository(str(checkout_dir), bare=True)
    owner_url = (tmp_path / 'owner').as_uri()
    owner_push = (tmp_path / 'push').as_uri()
    checkout.remotes.create('origin', owner_url)
    checkout.remotes.set_push_url('origin', owner_push)
    primary = RepositoryItem('source', 'Local fixture', source_dir.as_uri(), False)
    repo_config = cast('RepoConfig', SimpleNamespace(
        primary_repository=primary, repositories=[primary], find_repository=lambda _: None,
    ))
    env = cast('EnvConfig', SimpleNamespace(
        repository_url='auto', last_repository_url='', git_remote='origin',
        is_personal_proxy=False,
    ))
    service = GitService(env, repo_config, repo_dir=str(checkout_dir))

    assert service.get_latest_tag() == ('1.2.3', '1.3.0b1')
    assert checkout.remotes['origin'].url == owner_url
    assert checkout.remotes['origin'].push_url == owner_push
    assert list(checkout.remotes.names()) == ['origin']


@pytest.mark.parametrize(('platform', 'queries_tags'), [('darwin', False), ('win32', True)])
def test_startup_checks_only_supported_launcher_releases(
    monkeypatch: pytest.MonkeyPatch, platform: str, queries_tags: bool,
) -> None:
    monkeypatch.setattr(update_service, 'sys', SimpleNamespace(platform=platform))
    monkeypatch.setattr(UpdateService, 'detect_running_launcher_type', staticmethod(lambda: None))
    git = Mock()
    git.get_latest_tag.return_value = ('1.2.3', '')
    service = UpdateService(cast('ProjectConfig', None), cast('EnvConfig', None), git)

    assert service.is_launcher_update_available() is queries_tags
    assert git.get_latest_tag.call_count == int(queries_tags)
