import json
import time
from types import SimpleNamespace

import pytest

from one_dragon.base.operation.guarded_watch_main import _state
from one_dragon.base.operation.guarded_trace_evidence import snapshot, start_identity


@pytest.mark.parametrize('pid,window', [(99, 34), (12, 99)])
def test_wrong_window_identity_is_rejected(monkeypatch, pid: int, window: int) -> None:
    payload = {'ok':True,'result':{'snapshot':{'app':{'pid':pid},'window':{'id':window},'treeText':''}}}
    monkeypatch.setattr('one_dragon.base.operation.guarded_watch_main._bounded_output',
                        lambda *args, **kwargs: json.dumps(payload))
    with pytest.raises(ValueError, match='identity'): _state('fake',12,34,.1)


def test_parser_rejects_wrong_permit_session(tmp_path) -> None:
    trace=tmp_path/'trace'; trace.touch(mode=0o600); identity=snapshot(str(trace)); now=time.monotonic_ns()
    row={'event':'start','pid':12,'run_id':'fake','generation':1,'session_started':1.0,
         'started_ns':now,'monotonic_ns':now,'start_permit_session':'session-a'}
    trace.write_text(json.dumps(row)+'\n')
    assert start_identity(str(trace),identity,12,(now-1)/1e9,(now+1000000)/1e9,'session-b') is None
