from jarvis.tools.native_drag_lease import DragLease


def test_lease_is_one_use_and_cannot_restart():
    lease = DragLease(1.0)
    assert lease.arm(1.1)
    assert lease.heartbeat(1.2)
    assert lease.complete(1.3, independently_released=True)
    assert not lease.arm(1.4)
    assert not lease.heartbeat(1.4)


def test_heartbeat_expiry_cannot_be_revived():
    lease = DragLease(1.0)
    assert lease.arm(1.05)
    assert not lease.check(1.5)
    assert lease.needs_release
    assert not lease.heartbeat(1.51)
    assert not lease.complete(1.52, independently_released=True)


def test_hard_deadline_ignores_fresh_heartbeats():
    lease = DragLease(1.0)
    assert lease.arm(1.05)
    for now in (1.2, 1.5, 1.8, 2.1, 2.4, 2.65):
        assert lease.heartbeat(now)
    assert not lease.check(2.71)
    assert lease.needs_release


def test_no_success_without_independent_button_release():
    lease = DragLease(1.0)
    assert lease.arm(1.05)
    assert not lease.complete(1.1, independently_released=False)
    assert lease.needs_release


def test_cancel_before_arm_never_needs_recovery():
    lease = DragLease(1.0)
    lease.cancel()
    assert not lease.arm(1.05)
    assert not lease.needs_release
