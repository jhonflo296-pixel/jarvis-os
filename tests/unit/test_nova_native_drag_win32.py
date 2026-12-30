from types import SimpleNamespace

from jarvis.tools.native_drag_supervisor import DragSpec
from jarvis.tools.native_drag_win32 import FIXTURE_TITLE, LEFTDOWN, MOVE_ABSOLUTE, NativeFixtureBackend


class FakeFlag:
    def __init__(self, value=False):
        self.value=value

    def is_set(self):
        return self.value


class FakeAPI:
    def __init__(self):
        self.point=(480,490)
        self.button=False
        self.current=100
        self.window_pid=200
        self.window_title=FIXTURE_TITLE
        self.keys=set()
        self.packets=[]
        self.hits=0
        self.recoveries=0
        self.block_hit=False

    def foreground(self): return self.current
    def pid(self, _hwnd): return self.window_pid
    def title(self, _hwnd): return self.window_title
    def position(self): return self.point
    def display(self): return (0,0,1000,800)
    def pressed(self,key): return self.button if key==1 else key in self.keys
    def root_at(self,point):
        assert not self.button, "no synchronous hit test during drag"
        self.hits+=1
        return 999 if self.block_hit and point==(500,450) else 100
    def approach(self,point):
        assert not self.button
        self.point=point
        return True
    def packet(self,flag,dx=0,dy=0):
        self.packets.append((flag,dx,dy))
        if flag==LEFTDOWN:
            self.button=True
        elif flag==MOVE_ABSOLUTE:
            self.point=(round(dx*999/65535),round(dy*799/65535))
        return True
    def recovery_up(self):
        self.recoveries+=1
        self.button=False


def make():
    spec=DragSpec(100,200,(480,490),(500,500),(500,400),FIXTURE_TITLE,(450,350,550,550))
    s=SimpleNamespace(granted=FakeFlag(True),cancel=FakeFlag(),driver_dead=FakeFlag(),down_attempted=FakeFlag())
    api=FakeAPI()
    return spec,s,api


def test_native_driver_guardian_role_separation_mocked():
    spec,s,api=make()
    driver=NativeFixtureBackend(spec,s,api=api,role="driver")
    guardian=NativeFixtureBackend(spec,s,api=api,role="guardian")
    assert driver.preflight() and driver.approach() and driver.down()
    for point in spec.path():
        assert driver.move(point) and driver.at(point)
    assert not driver.release()
    assert not guardian.release()
    s.driver_dead.value=s.down_attempted.value=True
    assert guardian.release() and not guardian.held()
    assert api.recoveries==1 and len(api.packets)==5
    assert not guardian.down() and not guardian.approach()


def test_native_preflight_rejects_wrong_root_identity_and_user_keys():
    for attribute,value in (("current",999),("window_pid",999),("window_title","other"),("keys",{17}),("button",True),("block_hit",True),("point",(10,10))):
        spec,s,api=make()
        setattr(api,attribute,value)
        backend=NativeFixtureBackend(spec,s,api=api,role="driver")
        assert not backend.preflight()
        assert not api.packets and api.recoveries==0


def test_native_does_not_move_after_focus_loss_or_cancel():
    spec,s,api=make()
    b=NativeFixtureBackend(spec,s,api=api,role="driver")
    assert b.preflight() and b.approach() and b.down()
    api.current=999
    assert not b.move(spec.path()[0])
    api.current=100
    s.cancel.value=True
    assert not b.move(spec.path()[0])
    assert len(api.packets)==1


def test_native_guardian_never_releases_existing_human_button():
    spec,s,api=make()
    api.button=True
    s.driver_dead.value=True
    g=NativeFixtureBackend(spec,s,api=api,role="guardian")
    assert not g.release() and api.button and api.recoveries==0


def test_native_entry_explicit_gate(monkeypatch):
    import jarvis.tools.native_drag_supervisor as supervisor
    calls=[]
    monkeypatch.setattr(supervisor,"_run",lambda *args: calls.append(args))
    spec,_s,_api=make()
    assert supervisor.run_native_fixture(spec,owned_pid=200)["ok"] is False
    assert supervisor.run_native_fixture(spec,owned_pid=999,allow_pointer=True)["ok"] is False
    bad=DragSpec(100,200,(480,490),(500,500),(500,400),"other",spec.bounds)
    assert supervisor.run_native_fixture(bad,owned_pid=200,allow_pointer=True)["ok"] is False
    assert not calls


def test_bound_entry_rejects_protected_title_and_outside_list(monkeypatch):
    import os

    import jarvis.tools.native_drag_supervisor as supervisor
    calls=[]
    monkeypatch.setattr(supervisor,"_run",lambda *args: calls.append(args))
    spec,_s,_api=make()
    cases=(
        DragSpec(100,200,spec.origin,spec.source,spec.dest,"Pagos de prueba",spec.bounds),
        DragSpec(100,200,(10,10),spec.source,spec.dest,"Documento de prueba",spec.bounds),
        DragSpec(100,os.getpid(),spec.origin,spec.source,spec.dest,"Documento de prueba",spec.bounds),
        DragSpec(100,200,None,spec.source,spec.dest,"Documento de prueba",spec.bounds),
    )
    for bad in cases:
        assert not supervisor.run_native_bound_drag(bad,allow_pointer=True)["ok"]
    assert not supervisor.run_native_bound_drag(spec)["ok"]
    assert not calls
