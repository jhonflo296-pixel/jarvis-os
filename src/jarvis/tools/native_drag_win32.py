"""Private Win32 backend for process-isolated fixture QA, no Qt or model imports.
Not registered as a product tool. All native writes require the exact fixture.
"""
from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes

FIXTURE_TITLE = "NOVA-Lab QA automática: no tocar"
MOVE_ABSOLUTE = 0x0001 | 0x4000 | 0x8000
LEFTDOWN = 0x0002
LEFTUP = 0x0004
OTHER_KEYS = (2,4,5,6,8,13,16,17,18,27,32,91,92,*range(48,58),*range(65,91))


class _Mouse(ctypes.Structure):
    _fields_ = [("dx",wintypes.LONG),("dy",wintypes.LONG),("mouseData",wintypes.DWORD),
                ("dwFlags",wintypes.DWORD),("time",wintypes.DWORD),("dwExtraInfo",ctypes.c_size_t)]


class _Union(ctypes.Union):
    _fields_=[("mi",_Mouse)]


class _Input(ctypes.Structure):
    _fields_=[("type",wintypes.DWORD),("data",_Union)]


class _Win32:
    def __init__(self):
        if os.name!="nt":
            raise RuntimeError("Windows only")
        self.u=ctypes.WinDLL("user32",use_last_error=True)
        self._bind("GetForegroundWindow",[],wintypes.HWND)
        self._bind("GetWindowThreadProcessId",[wintypes.HWND,ctypes.POINTER(wintypes.DWORD)],wintypes.DWORD)
        self._bind("GetWindowTextW",[wintypes.HWND,wintypes.LPWSTR,ctypes.c_int],ctypes.c_int)
        self._bind("GetCursorPos",[ctypes.POINTER(wintypes.POINT)],wintypes.BOOL)
        self._bind("GetAsyncKeyState",[ctypes.c_int],ctypes.c_short)
        self._bind("WindowFromPoint",[wintypes.POINT],wintypes.HWND)
        self._bind("GetAncestor",[wintypes.HWND,wintypes.UINT],wintypes.HWND)
        self._bind("GetSystemMetrics",[ctypes.c_int],ctypes.c_int)
        self._bind("SendInput",[wintypes.UINT,ctypes.POINTER(_Input),ctypes.c_int],wintypes.UINT)
        self._bind("mouse_event",[wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,ctypes.c_size_t],None)
        self._bind("SetCursorPos",[ctypes.c_int,ctypes.c_int],wintypes.BOOL)
        try:
            self._bind("SetProcessDpiAwarenessContext",[ctypes.c_void_p],wintypes.BOOL)
            self.u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError,OSError):
            pass

    def _bind(self, name, args, result):
        fn=getattr(self.u,name)
        fn.argtypes=args
        fn.restype=result

    def foreground(self):
        return int(self.u.GetForegroundWindow() or 0)

    def pid(self, hwnd):
        p=wintypes.DWORD()
        return p.value if not self.u.GetWindowThreadProcessId(hwnd,ctypes.byref(p)) else int(p.value)

    def title(self, hwnd):
        b=ctypes.create_unicode_buffer(256)
        n=self.u.GetWindowTextW(hwnd,b,len(b))
        return b.value if n>0 else ""

    def position(self):
        pt=wintypes.POINT()
        return (int(pt.x),int(pt.y)) if self.u.GetCursorPos(ctypes.byref(pt)) else None

    def pressed(self,key):
        return bool(self.u.GetAsyncKeyState(key)&0x8000)

    def root_at(self,point):
        hit=self.u.WindowFromPoint(wintypes.POINT(*point))
        return int(self.u.GetAncestor(hit,2) or 0) if hit else 0

    def display(self):
        return tuple(int(self.u.GetSystemMetrics(n)) for n in (76,77,78,79))

    def approach(self,point):
        return bool(self.u.SetCursorPos(*point))

    def packet(self,flag,dx=0,dy=0):
        inp=_Input(type=0,data=_Union(mi=_Mouse(dx,dy,0,flag,0,0)))
        return self.u.SendInput(1,ctypes.byref(inp),ctypes.sizeof(_Input))==1

    def recovery_up(self):
        # Known separate-process recovery path: release only, never position.
        self.u.mouse_event(LEFTUP,0,0,0,0)


class NativeFixtureBackend:
    def __init__(self,spec,state,*,api=None,role,fixture_only=True):
        if role not in {"driver","guardian"}:
            raise ValueError("invalid role")
        self.spec,self.s,self.role=spec,state,role
        self.fixture_only=fixture_only
        self.api=api or _Win32()
        self.bounds=spec.bounds
        self.geometry=None

    def _inside(self,pt):
        if pt is None or self.bounds is None:
            return False
        left,top,right,bottom=self.bounds
        return left<=pt[0]<right and top<=pt[1]<bottom

    def at(self,point):
        p=self.api.position()
        return self._inside(p) and max(abs(p[i]-point[i]) for i in (0,1))<=3

    def held(self):
        return self.api.pressed(1)

    def focused_quiet(self):
        return (self.api.foreground()==self.spec.hwnd and self.api.pid(self.spec.hwnd)==self.spec.pid
                and not any(self.api.pressed(vk) for vk in OTHER_KEYS))

    def _identity(self):
        return (bool(self.spec.title) and (not self.fixture_only or self.spec.title==FIXTURE_TITLE)
                and self.api.title(self.spec.hwnd)==self.spec.title and self.focused_quiet())

    def preflight(self):
        if self.role!="driver" or not self._identity() or self.held() or not self.at(self.spec.origin):
            return False
        self.geometry=self.api.display()
        x,y,w,h=self.geometry
        if w<2 or h<2:
            return False
        src,dst=self.spec.source,self.spec.dest
        # Both approach and drag trajectories must stay inside the exact QA viewport.
        dense=[self.spec.origin,src,dst,*self.spec.path()]
        for a,b in ((self.spec.origin,src),(src,dst)):
            dense.extend((round(a[0]+(b[0]-a[0])*i/24),round(a[1]+(b[1]-a[1])*i/24)) for i in range(1,24))
        return all(self._inside(p) and x<=p[0]<x+w and y<=p[1]<y+h
                   and self.api.root_at(p)==self.spec.hwnd for p in dense)

    def approach(self):
        if self.role!="driver" or not self.geometry or self.held() or not self.at(self.spec.origin) or not self._identity():
            return False
        if not self._inside(self.spec.source) or self.api.root_at(self.spec.source)!=self.spec.hwnd:
            return False
        return self.api.approach(self.spec.source)

    def down(self):
        if (self.role!="driver" or not self.s.granted.is_set() or self.s.cancel.is_set() or self.held()
                or not self.at(self.spec.source) or not self._identity()
                or self.api.root_at(self.spec.source)!=self.spec.hwnd):
            return False
        if not self.api.packet(LEFTDOWN):
            return False
        limit=time.monotonic()+.045
        while not self.held() and time.monotonic()<limit:
            time.sleep(.003)
        return self.held()

    def move(self,point):
        # Never hit-test/inspect the native Qt window while button is held.
        if (self.role!="driver" or self.s.cancel.is_set() or not self.geometry or
                not self.focused_quiet() or not self.held() or not self._inside(point) or point not in self.spec.path()):
            return False
        x,y,w,h=self.geometry
        dx,dy=round((point[0]-x)*65535/(w-1)),round((point[1]-y)*65535/(h-1))
        return 0<=dx<=65535 and 0<=dy<=65535 and self.api.packet(MOVE_ABSOLUTE,dx,dy)

    def release(self):
        # Guardian is the one and only releaser, after verified driver death.
        if self.role!="guardian" or not self.s.driver_dead.value or not self.s.down_attempted.value:
            return False
        if not self.held():
            return True
        self.api.recovery_up()
        limit=time.monotonic()+.18
        while self.held() and time.monotonic()<limit:
            time.sleep(.005)
        return not self.held()
