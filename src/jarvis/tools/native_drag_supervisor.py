"""Process-isolated drag protocol. No native dispatch is exposed by this module.

The guardian is the driver's parent, so it can terminate and join the
specific child before releasing. Only the guardian releases after arm.
The product has no native entry point. Separate fixture QA can opt in
only with a known fixture identity; synthetic mode never imports Win32.
"""
from __future__ import annotations

import multiprocessing as mp
import time
from dataclasses import dataclass

from jarvis.tools.native_drag_lease import DragLease


@dataclass(frozen=True)
class DragSpec:
    hwnd: int
    pid: int
    origin: tuple[int, int]
    source: tuple[int, int]
    dest: tuple[int, int]
    title: str = ""
    bounds: tuple[int,int,int,int] | None = None

    def valid(self):
        pts = (self.origin, self.source, self.dest)
        if type(self.hwnd) is not int or type(self.pid) is not int or min(self.hwnd, self.pid) <= 0:
            return False
        if any(not isinstance(p,tuple) or len(p) != 2 or any(type(x) is not int or abs(x) > 100000 for x in p) for p in pts):
            return False
        return self.source[0] == self.dest[0] and 18 <= self.source[1] - self.dest[1] <= 400

    def path(self):
        x, y = self.source
        return [(x, round(y+(self.dest[1]-y)*i/4)) for i in range(1, 5)]


class _State:
    def __init__(self, ctx):
        self.ready = ctx.Event()
        self.request_arm = ctx.Event()
        self.granted = ctx.Event()
        self.cancel = ctx.Event()
        self.done = ctx.Event()
        self.heartbeat = ctx.RawValue("d", time.monotonic())
        self.arm_at = ctx.RawValue("d", 0)
        self.down_attempted = ctx.RawValue("i", 0)
        self.down_confirmed = ctx.RawValue("i", 0)
        self.complete = ctx.RawValue("i", 0)
        self.moves = ctx.RawValue("i", 0)
        self.reason = ctx.RawValue("i", 0)
        self.release_attempts = ctx.RawValue("i", 0)
        self.released = ctx.RawValue("i", 0)
        self.driver_dead = ctx.RawValue("i", 0)
        self.released_at = ctx.RawValue("d", 0)
        # Synthetic backend state.
        self.held = ctx.RawValue("i", 0)
        self.x = ctx.RawValue("i", 0)
        self.y = ctx.RawValue("i", 0)


class _FakeBackend:
    def __init__(self, spec, state, mode):
        self.spec, self.s, self.mode = spec, state, mode

    def preflight(self):
        return self.mode not in {"bad_preflight", "initial_button"} and not self.s.held.value

    def at(self, point):
        return (self.s.x.value,self.s.y.value) == point

    def focused_quiet(self):
        return not (self.mode == "focus_lost" and self.s.moves.value >= 1)

    def held(self):
        return bool(self.s.held.value)

    def approach(self):
        self.s.x.value,self.s.y.value = self.spec.source
        return True

    def down(self):
        if self.mode == "down_stall":
            time.sleep(8)
            return False
        self.s.held.value=1
        if self.mode == "down_uncertain":
            time.sleep(8)
            return False
        return True

    def move(self, point):
        if self.mode in {"move_stall", "parent_stall"}:
            time.sleep(8)
            return False
        self.s.x.value,self.s.y.value=point
        if self.mode == "driver_crash":
            raise SystemExit(9)
        return True

    def release(self):
        if self.mode == "release_false":
            return False
        self.s.held.value=0
        return True


def _backend(spec, s, mode, role):
    if mode in {"fixture_native","bound_native"}:
        from jarvis.tools.native_drag_win32 import NativeFixtureBackend
        return NativeFixtureBackend(spec,s,role=role,fixture_only=mode=="fixture_native")
    return _FakeBackend(spec,s,mode)


def _driver(spec, s, mode):
    backend = _backend(spec,s,mode,"driver")
    expected=spec.source

    def allowed(pressed):
        hb=s.heartbeat.value
        now=time.monotonic()
        return (not s.cancel.is_set() and s.granted.is_set()
                and 0 <= now-hb < 0.4
                and 0 <= now-s.arm_at.value < 1.65
                and backend.focused_quiet() and backend.at(expected)
                and backend.held() == pressed)

    if not s.ready.wait(2.0) or s.cancel.is_set() or not backend.preflight():
        return
    if not backend.approach() or not backend.at(expected) or not backend.focused_quiet():
        return
    s.request_arm.set()
    if not s.granted.wait(.5) or not allowed(False):
        return
    # Mark *before* the native down call, in case it blocks after enqueuing.
    s.down_attempted.value=1
    if not backend.down() or not backend.held():
        return
    s.down_confirmed.value=1
    for point in spec.path():
        if not allowed(True) or not backend.move(point):
            return
        expected=point
        s.moves.value+=1
        time.sleep(.045)
    if allowed(True):
        s.complete.value=1
    # Never release in driver: guardian releases after stopping this process.


def _guardian(spec, s, mode):
    ctx=mp.get_context("spawn")
    backend=_backend(spec,s,mode,"guardian")
    child=ctx.Process(target=_driver,args=(spec,s,mode),name="nova-local-drag-driver")
    lease=DragLease(time.monotonic())
    started_child=False
    try:
        child.start()
        started_child=True
        s.ready.set()
        started=time.monotonic()
        while child.is_alive():
            hb=s.heartbeat.value
            now=time.monotonic()
            if s.cancel.is_set() or hb>now or now-hb>=.4:
                s.reason.value=2
                lease.cancel()
                break
            if not lease.heartbeat(now):
                s.reason.value=3
                break
            if s.request_arm.is_set() and not s.granted.is_set():
                if not lease.arm(now):
                    s.reason.value=3
                    break
                s.arm_at.value=now
                s.granted.set()
            if lease.started is not None and not lease.check(now):
                s.reason.value=3
                break
            if now-started>=5:
                s.reason.value=4
                break
            time.sleep(.005)
    except BaseException:
        # No failure is allowed to bypass stopping the owned driver.
        s.reason.value=7
    finally:
        try:
            if started_child:
                if child.is_alive():
                    s.cancel.set()
                    child.terminate()
                child.join(.4)
                if child.is_alive():
                    child.kill()
                    child.join(.4)
                s.driver_dead.value=int(not child.is_alive())
            else:
                s.driver_dead.value=1
            if not s.driver_dead.value:
                s.reason.value=6
                return
            # The only writer is dead. For Win32 allow pending input to settle
            # before an independent up. Never touch a pre-existing human press.
            if mode in {"fixture_native","bound_native"} and s.down_attempted.value:
                time.sleep(.035)
            if s.down_attempted.value and backend.held():
                s.release_attempts.value+=1
                backend.release()
            s.released.value=int(not backend.held())
            if mode in {"fixture_native","bound_native"} and s.down_attempted.value and s.released.value:
                # Inspect stability, not just the native return code.
                for _ in range(4):
                    time.sleep(.015)
                    if backend.held():
                        s.released.value=0
                        break
            s.released_at.value=time.monotonic()
            if not s.released.value:
                s.reason.value=5
            elif s.reason.value==0:
                final_hb=s.heartbeat.value
                parent_valid=not s.cancel.is_set() and 0 <= time.monotonic()-final_hb < .4
                s.reason.value=1 if (parent_valid and s.complete.value and child.exitcode==0
                                     and lease.complete(s.released_at.value,independently_released=True)) else 4
        except BaseException:
            s.reason.value=8
        finally:
            s.done.set()


def run_synthetic(spec, mode="normal", cancel=lambda:False):
    """Real process integration, only fake button/cursor. No native input entry point."""
    if not spec.valid():
        return {"ok":False,"reason":"invalid_spec"}
    if mode not in {"normal","bad_preflight","initial_button","focus_lost","down_stall","down_uncertain","move_stall",
                    "driver_crash","release_false","parent_stall","cancel"}:
        return {"ok":False,"reason":"invalid_mode"}
    return _run(spec,mode,cancel)


def run_native_fixture(spec, *, owned_pid, allow_pointer=False, cancel=lambda:False):
    """Private QA only; not called by NOVA's product dispatcher."""
    import os

    from jarvis.tools.native_drag_win32 import FIXTURE_TITLE

    if (allow_pointer is not True or os.name!="nt" or not spec.valid() or spec.pid!=owned_pid
            or spec.title!=FIXTURE_TITLE or not isinstance(spec.bounds,tuple) or len(spec.bounds)!=4
            or not all(type(x) is int for x in spec.bounds)
            or not (spec.bounds[0]<spec.bounds[2] and spec.bounds[1]<spec.bounds[3])):
        return {"ok":False,"reason":"native_not_authorized_or_not_owned"}
    return _run(spec,"fixture_native",cancel)


def run_native_bound_drag(spec, *, allow_pointer=False, cancel=lambda:False):
    """Only called by the policy-gated exact ordinary Qt list handler."""
    import os

    from jarvis.tools.local_approved_action import ORDINARY_TITLE, PROTECTED_CONTEXT
    from jarvis.tools.local_controls import _PROTECTED

    if (allow_pointer is not True or os.name!="nt" or not spec.valid() or spec.pid==os.getpid()
            or not isinstance(spec.title,str) or len(spec.title)>80 or any(not c.isprintable() for c in spec.title) or not ORDINARY_TITLE.search(spec.title)
            or PROTECTED_CONTEXT.search(spec.title) or _PROTECTED.search(spec.title)
            or not isinstance(spec.bounds,tuple) or len(spec.bounds)!=4
            or not all(type(x) is int for x in spec.bounds)
            or not (spec.bounds[0]<spec.bounds[2] and spec.bounds[1]<spec.bounds[3])):
        return {"ok":False,"reason":"native_bound_scope_rejected"}
    left,top,right,bottom=spec.bounds
    if any(not (left<=pt[0]<right and top<=pt[1]<bottom) for pt in (spec.origin,spec.source,spec.dest,*spec.path())):
        return {"ok":False,"reason":"pointer_outside_list"}
    return _run(spec,"bound_native",cancel)


def _run(spec,mode,cancel):
    ctx=mp.get_context("spawn")
    s=_State(ctx)
    s.x.value,s.y.value=spec.origin
    if mode=="initial_button":
        s.held.value=1
    g=ctx.Process(target=_guardian,args=(spec,s,mode),name="nova-local-drag-guardian")
    g.start()
    start=time.monotonic()
    try:
        while g.is_alive() and time.monotonic()-start<8:
            if cancel() or (mode=="cancel" and s.down_confirmed.value):
                s.cancel.set()
            if not s.cancel.is_set() and not (mode=="parent_stall" and s.down_confirmed.value):
                s.heartbeat.value=time.monotonic()
            if s.done.wait(.015):
                break
        g.join(.7)
        return {"ok":bool(s.reason.value==1 and s.released.value and s.driver_dead.value and not g.is_alive()),
                "reason":s.reason.value,"armed":s.granted.is_set(),"down_attempted":bool(s.down_attempted.value),
                "down_confirmed":bool(s.down_confirmed.value),"moves":s.moves.value,
                "released":bool(s.released.value),"release_attempts":s.release_attempts.value,
                "driver_dead":bool(s.driver_dead.value),"guardian_done":not g.is_alive(),
                "arm_to_release_ms":round((s.released_at.value-s.arm_at.value)*1000,1) if s.arm_at.value and s.released_at.value else None}
    finally:
        s.cancel.set()
        if g.is_alive():
            # Native guardian may still own cleanup: do not kill it.
            g.join(1.5)
            if mode not in {"fixture_native","bound_native"} and g.is_alive():
                g.terminate()
                g.join(1)
