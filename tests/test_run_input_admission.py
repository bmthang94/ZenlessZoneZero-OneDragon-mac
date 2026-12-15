from concurrent.futures import Future, ThreadPoolExecutor
from threading import Barrier

from one_dragon.base.operation.run_input_admission import RunInputAdmission


def test_retirement_reservation_blocks_new_runs_until_explicit_completion() -> None:
    owner = RunInputAdmission()
    token = owner.start()
    lease = owner.acquire_lifetime(token)
    cleanup = owner.close(token, reserve_retirement=True)
    cleanup.finish()
    assert owner.reserve_configuration() is None
    assert owner.reserve_launch() is None
    lease.release()
    assert owner.reserve_launch() is None
    assert owner.begin_retirement(token)
    assert owner.start() is None
    owner.end_retirement(token)
    assert owner.start() is not None


def test_close_and_concurrent_admission_are_serialized() -> None:
    owner = RunInputAdmission()
    run = owner.start()
    assert run is not None
    barrier = Barrier(9)

    def admit() -> object:
        barrier.wait()
        return owner.acquire(run)

    with ThreadPoolExecutor(max_workers=8) as pool:
        tasks = [pool.submit(admit) for _ in range(8)]
        barrier.wait()
        cleanup = owner.close(run)
        assert cleanup is not None
        leases = [task.result(timeout=2) for task in tasks]
    assert owner.acquire(run) is None
    assert not owner.failed(run)
    assert owner.start() is None
    cleanup.finish()
    for lease in leases:
        if lease is not None:
            lease.release()
    assert owner.start() is not None


def test_duplicate_stop_cleanup_and_late_future() -> None:
    owner = RunInputAdmission()
    run = owner.start()
    lease = owner.acquire(run)
    future = Future()
    lease.until_done(future)
    lease.release()
    cleanup = owner.close(run)
    assert cleanup is not None
    assert not owner.close(run)
    cleanup.finish()
    assert owner.start() is None
    future.set_result(None)
    lease.release()
    next_run = owner.start()
    assert next_run is not None and next_run != run
    assert owner.acquire(run) is None
    lease.release(failed=True)
    cleanup.finish(failed=True)
    assert not owner.failed(next_run)
    assert owner.acquire(next_run) is not None


def test_failed_or_cancelled_worker_and_cleanup_are_retained() -> None:
    for mode in ('failed', 'cancelled', 'rejected', 'cleanup'):
        owner = RunInputAdmission()
        run = owner.start()
        lease = owner.acquire(run)
        future = Future()
        lease.until_done(future)
        cleanup = owner.close(run)
        assert cleanup is not None
        if mode == 'failed':
            future.set_exception(RuntimeError('failed'))
        elif mode == 'cancelled':
            future.cancel()
        elif mode == 'rejected':
            future.set_result(False)
        else:
            future.set_result(None)
        cleanup.finish(failed=mode == 'cleanup')
        assert owner.failed(run)
        assert owner.start() is not None
        assert owner.failed(run)


def test_failed_submission_releases_lease_and_retains_failure() -> None:
    owner = RunInputAdmission()
    run = owner.start()
    lease = owner.acquire(run)
    lease.release(failed=True)
    cleanup = owner.close(run)
    assert cleanup is not None
    cleanup.finish()
    assert owner.failed(run)
    assert owner.start() is not None
    assert owner.failed(run)


def test_failure_before_bound_future_finishes_is_not_lost() -> None:
    owner = RunInputAdmission()
    run = owner.start()
    lease = owner.acquire(run)
    future = Future()
    lease.until_done(future)
    lease.release(failed=True)
    cleanup = owner.close(run)
    assert cleanup is not None
    cleanup.finish()
    assert owner.failed(run)
    assert owner.start() is None
    future.set_result(None)
    assert owner.failed(run)
    assert owner.start() is not None


def test_configuration_reservation_blocks_start_and_stale_release() -> None:
    owner = RunInputAdmission()
    first = owner.reserve_configuration()
    assert first is not None
    assert owner.start() is None
    assert owner.reserve_configuration() is None
    first.release()
    second = owner.reserve_configuration()
    assert second is not None
    first.release()
    assert owner.start() is None
    second.release()
    assert owner.start() is not None


def test_closed_idle_waits_for_lifetime_and_admitted_work() -> None:
    from concurrent.futures import ThreadPoolExecutor

    owner = RunInputAdmission()
    token = owner.start()
    lifetime = owner.acquire_lifetime(token)
    work = owner.acquire(token)
    assert lifetime is not None and work is not None
    with ThreadPoolExecutor(max_workers=1) as executor:
        cleanup = owner.close(token)
        assert cleanup is not None
        idle = owner.wait_closed_idle(token, lambda callback: executor.submit(callback))
        cleanup.finish()
        assert not idle.done()
        work.release()
        assert not idle.done()
        lifetime.release()
        assert idle.result(timeout=2) is True


def test_preemption_idle_excludes_only_long_lived_scheduler() -> None:
    from concurrent.futures import ThreadPoolExecutor

    owner = RunInputAdmission()
    token = owner.start()
    lifetime = owner.acquire_lifetime(token)
    work = owner.acquire(token)
    assert lifetime is not None and work is not None
    assert owner.pause(token)
    with ThreadPoolExecutor(max_workers=1) as executor:
        idle = owner.wait_preemption_idle(token, lambda callback: executor.submit(callback))
        assert not idle.done()
        work.release()
        assert idle.result(timeout=2) is True
    lifetime.release()
    assert owner.resume(token)
