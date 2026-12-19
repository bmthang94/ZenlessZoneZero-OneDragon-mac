from threading import Event, Thread

import pytest

from one_dragon.base.operation.run_input_admission import (
    RunInputAdmission,
    RunInputRejected,
    acknowledge_managed_release,
    bind_run_cleanup,
    bind_run_input,
    reserve_managed_release,
)
from test_run_input_boundary import mouse_with_fake_pipe


@pytest.mark.parametrize('kind', ['mouse', 'key', 'modifier'])
def test_native_ok_proves_only_the_exact_owned_hold(kind: str) -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    down, up = {'mouse': (mouse.press, mouse.release),
                'key': (lambda: mouse.key_down(4), lambda: mouse.key_up(4)),
                'modifier': (lambda: mouse.modifier_down(2), lambda: mouse.modifier_up(2))}[kind]
    with bind_run_input(owner, token):
        down()
    cleanup = owner.close(token)
    with bind_run_cleanup(cleanup):
        up()
        with pytest.raises(RunInputRejected):
            up()
    cleanup.finish()
    assert len(writes) == 2
    assert owner.release_evidence(token, mouse) == {
        'required': 1, 'acknowledged': 1, 'complete': True, 'outcome': 'acknowledged',
    }
    assert not owner.release_evidence(token, object())['complete']
    with pytest.raises(RunInputRejected):
        acknowledge_managed_release(owner, token, mouse, 'mouse:1')


def test_empty_release_set_requires_completed_software_drain() -> None:
    owner = RunInputAdmission()
    token = owner.start()
    assert owner.release_evidence(token, None)['outcome'] == 'incomplete'
    cleanup = owner.close(token)
    cleanup.finish()
    assert owner.release_evidence(token, None) == {
        'required': 0, 'acknowledged': 0, 'complete': True, 'outcome': 'empty',
    }


@pytest.mark.parametrize('reply', ['ERROR rejected', 'CLOSED', 'timeout'])
def test_failed_or_missing_release_ack_cannot_prove_cleanup(reply: str) -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, _ = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    cleanup = owner.close(token)

    def read(timeout: float) -> str:
        if reply == 'timeout':
            raise TimeoutError('Fake ACK timeout')
        return reply

    mouse._read_line = read
    with bind_run_cleanup(cleanup), pytest.raises((RuntimeError, TimeoutError)):
        mouse.release()
    cleanup.finish()
    assert owner.release_evidence(token, mouse)['outcome'] == 'incomplete'
    assert owner.native_outcomes(token) == frozenset({'failed' if reply.startswith('ERROR ') else 'unknown'})
    assert owner.start() is None


def test_returned_release_without_native_ack_is_not_confirmation() -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, _ = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    cleanup = owner.close(token)
    with bind_run_cleanup(cleanup), pytest.raises(RunInputRejected, match='acknowledged'):
        with reserve_managed_release(owner, token, mouse, 'mouse:1'):
            pass
    cleanup.finish()
    assert owner.release_evidence(token, mouse)['acknowledged'] == 0


def test_release_keeps_ownership_while_ack_is_in_flight_after_close() -> None:
    owner = RunInputAdmission()
    token = owner.start()
    mouse, writes = mouse_with_fake_pipe()
    mouse.enroll_run_input(owner, token)
    with bind_run_input(owner, token):
        mouse.press()
    cleanup = owner.close(token)
    entered, proceed = Event(), Event()

    def read(timeout: float) -> str:
        entered.set()
        assert proceed.wait(3)
        return 'OK'

    mouse._read_line = read

    def release() -> None:
        with bind_run_cleanup(cleanup):
            mouse.release()

    worker = Thread(target=release)
    worker.start()
    try:
        assert entered.wait(2)
        cleanup.finish()
        assert not owner.release_evidence(token, mouse)['complete']
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive()
    assert owner.release_evidence(token, mouse)['complete']
    assert writes == ['press 1 0\n', 'release 1 0\n']
