import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from one_dragon.base.operation.guarded_trace_evidence import (
    accepted,
    snapshot,
    start_identity,
)


@pytest.fixture(autouse=True)
def evidence_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('one_dragon.base.operation.guarded_trace_evidence.time', SimpleNamespace(monotonic=lambda: 3.2))



def seal(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    info = path.stat()
    final = dict(rows[-1], event='stop_finalized', finalization_version=2, finalization='complete',
                 input_ready_ns=rows[0]['monotonic_ns'], input_cutoff_ns=rows[0]['started_ns'] + 1_000_000_000,
                 trace_device=info.st_dev, trace_inode=info.st_ino, trace_size=info.st_size,
                 trace_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    out = path.with_name(path.name + '.finalized')
    out.touch(mode=0o600)
    out.write_text(json.dumps(final) + '\n')


def proof(tmp_path: Path) -> tuple[Path, tuple[int, int, int], list[dict[str, Any]]]:
    path = tmp_path / 'trace'
    path.touch(mode=0o600)
    identity = snapshot(path)
    common = {'pid': 12, 'run_id': 'test-run', 'generation': 1, 'session_started': 1.0,
              'started_ns': 2_000_000_000,
              'start_permit_session': hashlib.sha256(b'fake-permit').hexdigest()}
    rows = [dict(common, event='start', monotonic_ns=2_000_000_001, committed_ns=2_000_000_000),
            dict(common, event='stop_issued', monotonic_ns=3_000_000_000,
                 requested_ns=2_900_000_000, stop_id='stop', stop_generation=2),
            dict(common, event='stop_complete', monotonic_ns=3_200_000_000,
                 stop_id='stop', stop_generation=2, handoff='absent', helper_ack='acknowledged',
                 evidence_version=2, physical_neutral='unverified',
                 releases={'required': 1, 'acknowledged': 1, 'complete': True, 'outcome': 'acknowledged'})]
    return path, identity, rows


@pytest.mark.parametrize('empty', [False, True])
def test_positive_proof_accepts_ack_or_documented_empty_and_early_user_stop(tmp_path: Path, empty: bool) -> None:
    path, identity, rows = proof(tmp_path)
    if empty:
        rows[-1].update(helper_ack='empty', releases={
            'required': 0, 'acknowledged': 0, 'complete': True, 'outcome': 'empty'})
    seal(path, rows)
    run = start_identity(path, identity, 12, 1, 3, 'fake-permit')
    assert run is not None
    assert accepted(path, identity, 12, 1, 3.1, .5, run)


@pytest.mark.parametrize('damage', ['pid', 'run', 'generation', 'session', 'permit', 'missing',
                                   'negative', 'late', 'duplicate', 'legacy', 'bool_count', 'wrong_ack'])
def test_incomplete_mismatched_or_late_proof_fails_closed(tmp_path: Path, damage: str) -> None:
    path, identity, rows = proof(tmp_path)
    done = rows[-1]
    if damage in ('pid', 'run', 'generation', 'session', 'permit'):
        key = {'pid': 'pid', 'run': 'run_id', 'generation': 'generation',
               'session': 'session_started', 'permit': 'start_permit_session'}[damage]
        done[key] = 'mismatch'
    elif damage == 'missing':
        del done['releases']
    elif damage == 'negative':
        done['releases']['acknowledged'] = 0
    elif damage == 'late':
        done['monotonic_ns'] = 4_000_000_000
    elif damage == 'duplicate':
        rows.append(dict(done))
    elif damage == 'legacy':
        done['helper_ack'] = 'not_asserted'
        del done['evidence_version']
    elif damage == 'bool_count':
        done['releases']['required'] = True
    elif damage == 'wrong_ack':
        done['helper_ack'] = 'CLOSED'
    seal(path, rows)
    run = start_identity(path, identity, 12, 1, 3, 'fake-permit')
    assert run is not None
    assert not accepted(path, identity, 12, 1, 3.1, .5, run)


@pytest.mark.parametrize('ready', [None, 3_000_000_000])
def test_software_cleanup_without_timely_native_readiness_is_not_positive(tmp_path: Path, ready: int | None) -> None:
    path, identity, rows = proof(tmp_path)
    seal(path, rows)
    finalized = path.with_name(path.name + '.finalized')
    row = json.loads(finalized.read_text())
    row['input_ready_ns'] = ready
    finalized.write_text(json.dumps(row) + '\n')
    assert not accepted(path, identity, 12, 1, 3.1, .5)
