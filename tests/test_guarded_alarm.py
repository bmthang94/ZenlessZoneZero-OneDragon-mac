from pathlib import Path
from subprocess import CalledProcessError

import pytest

from one_dragon.base.operation import guarded_alarm


def test_alarm_receipt_is_published_only_after_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    receipt = tmp_path / 'receipt'
    delivered: list[str] = []

    def deliver(argv: list[str], **kwargs: object) -> None:
        assert not receipt.exists()
        delivered.extend(argv)

    monkeypatch.setattr(guarded_alarm.subprocess, 'run', deliver)
    assert guarded_alarm.deliver_alarm('fake-alarm', receipt)
    assert receipt.is_file()
    assert guarded_alarm.deliver_alarm('fake-alarm', receipt)
    assert delivered == ['fake-alarm']


def test_alarm_failure_never_leaves_a_suppressing_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    receipt = tmp_path / 'receipt'

    def failed(*args: object, **kwargs: object) -> None:
        raise CalledProcessError(1, 'fake-alarm')

    monkeypatch.setattr(guarded_alarm.subprocess, 'run', failed)
    assert not guarded_alarm.deliver_alarm('fake-alarm', receipt)
    assert not receipt.exists()
