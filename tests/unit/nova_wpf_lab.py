"""Standalone Windows acceptance lab. Run with python -B tests/unit/nova_wpf_lab.py.

Requires Windows x64, pywin32 and the .NET Framework WPF compiler. Two short-lived
apps are built from the fixed source below on a private, non-input desktop. The
production worker must deny mutation without focus. For the separate positive
scenario, a test adapter models foreground selection and reads/writes only the
two fixture processes through real UI Automation ValuePattern. This lab does
not test switching the user's active window, audio hardware, or Google.
"""

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from pathlib import Path

import win32api as api
import win32con as c
import win32event as ev
import win32gui as gui
import win32process as proc
import win32service as svc

if not __debug__:
    raise RuntimeError("This acceptance lab needs assertions enabled.")

FORM = r"""
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Automation;
using System.Windows.Interop;
using System.Windows.Threading;

public class DraftWindow {
    [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] static extern IntPtr GetThreadDesktop(uint id);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern bool GetUserObjectInformation(IntPtr h,int idx,System.Text.StringBuilder s,int n, out int used);
    [STAThread]
    public static int Main() {
        var side = Environment.GetEnvironmentVariable("NOVA_QA_SIDE");
        if (side!="Norte" && side!="Sur") return 1;
        try {
            var s=new System.Text.StringBuilder(256);
            int used;
            if (!GetUserObjectInformation(GetThreadDesktop(GetCurrentThreadId()),2,s,512,out used) ||
                    s.ToString()!=Environment.GetEnvironmentVariable("NOVA_QA_DESK") ||
                    !System.Text.RegularExpressions.Regex.IsMatch(s.ToString(),"^NovaQA[a-f0-9]{32}$"))
                throw new InvalidOperationException("Unexpected desktop");
            var win = new Window { Title="Notas "+side, Width=280, Height=140,
                WindowStartupLocation=WindowStartupLocation.Manual, Left=side=="Norte"?30:330, Top=50 };
            var box = new TextBox { Margin=new Thickness(20) };
            AutomationProperties.SetName(win,"Notas "+side);
            AutomationProperties.SetName(box,"Proyecto");
            win.Content=box;
            var timer=new DispatcherTimer {Interval=TimeSpan.FromMilliseconds(70)};
            var deadline=DateTime.UtcNow.AddSeconds(70);
            timer.Tick+=delegate {
                if (File.Exists("finish") || DateTime.UtcNow>deadline) {
                    File.WriteAllText(side+".value",box.Text);
                    timer.Stop();
                    win.Close();
                }
            };
            win.ContentRendered+=delegate {
                box.Focus();
                File.WriteAllText(side+".id",new WindowInteropHelper(win).Handle.ToString());
            };
            timer.Start();
            win.ShowDialog();
            return 0;
        } catch (Exception ex) {
            File.WriteAllText(side+".err", ex.Message);
            return 1;
        }
    }
}
"""


def compile_apps(root):
    net = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319"
    refs = [net / "System.Xaml.dll"] + [
        net / "WPF" / (x + ".dll")
        for x in ("PresentationCore", "PresentationFramework", "WindowsBase", "UIAutomationTypes")
    ]
    (root / "form.cs").write_text(FORM, encoding="utf-8")
    for side in ("Norte", "Sur"):
        cmd = [str(net / "csc.exe"), "/nologo", "/target:winexe", "/out:Notas" + side + ".exe"]
        subprocess.run(
            cmd + ["/r:" + str(f) for f in refs] + ["form.cs"],
            check=True,
            cwd=root,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=15,
        )


def current_desktop(tid=None):
    return svc.GetUserObjectInformation(svc.GetThreadDesktop(tid or api.GetCurrentThreadId()), 2)


CLIENT = r"""
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$pairs = Get-Content -Raw windows.json | ConvertFrom-Json
$cond = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ControlTypeProperty, [Windows.Automation.ControlType]::Edit)
[Console]::WriteLine('ready')
while ($line=[Console]::ReadLine()) {
    if ($line -eq 'close') {break}
    $q = $line | ConvertFrom-Json
    $side = $q.side
    if ($side -notin @('Norte','Sur')) {throw 'wrong side'}
    $valid = if ($side -eq 'Norte') {'Marfil'} else {'Azul'}
    if ($valid -cne $q.value) {throw 'wrong input'}
    $root=[Windows.Automation.AutomationElement]::FromHandle([intptr]::new([int64]$pairs.$side[0]))
    if ($root.Current.ProcessId -ne $pairs.$side[1] -or $root.Current.Name -cne ('Notas '+$side)) {throw 'wrong test window' }
    $els=$root.FindAll([Windows.Automation.TreeScope]::Descendants, $cond)
    if ($els.Count -ne 1) {throw 'missing unique editor'}
    $field=$els[0]
    $cur=$field.Current
    if ($cur.ProcessId -ne $pairs.$side[1] -or $cur.Name -cne 'Proyecto' -or !$cur.IsEnabled -or $cur.IsPassword -or $cur.IsOffscreen){throw 'unavailable field'}
    $vp = $field.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern)
    if ($vp.Current.IsReadOnly){throw 'not an editor'}
    $identity = $field.GetRuntimeId() -join ':'
    $before = $vp.Current.Value
    $revision = if ($before -ceq '') {'blank'} else {'written'}
    if ($q.action -ne 'inspect' -and $identity -cne $q.identity) {throw 'wrong identity'}
    if ($q.action -eq 'commit') {
        if ($revision -cne $q.revision -or $before -cne '') {throw 'changed text'}
        $vp.SetValue($valid)
    }
    $after = $vp.Current.Value
    $state = if ($after -ceq $valid) {'equal'} elseif ($after -ceq '') {'empty'} else {'other'}
    $result=@{ok=$true;state=$state;identity=$identity;revision=$revision;attempted=($q.action -eq 'commit')}
    [Console]::WriteLine(($result | ConvertTo-Json -Compress))
}
"""


def probe():
    import shutil
    from unittest.mock import patch

    desk = os.environ["NOVA_QA_DESK"]
    assert desk.startswith("NovaQA") and len(desk) == 38 and current_desktop() == desk
    hosts = json.loads(Path("windows.json").read_text())

    def validated(h):
        tid, pid = proc.GetWindowThreadProcessId(h)
        assert current_desktop(tid) == desk and [h, pid] in hosts.values()
        return h

    first, second = (validated(hosts[n][0]) for n in ("Norte", "Sur"))
    sides = {first: "Norte", second: "Sur"}
    import jarvis
    from jarvis.app import build_runtime
    from jarvis.core.contracts import TaskStatus, UserRequest
    from jarvis.core.desktop_turn import bind_turn
    from jarvis.perception.uia_worker import WORKER
    from jarvis.tools import visual_agent as v
    from jarvis.tools import windows_control as wc

    assert current_desktop() == desk
    windows = wc.list_interactive_windows(limit=100)
    for side, (h, pid) in hosts.items():
        assert [(item["hwnd"], item["pid"]) for item in windows if item["title"] == "Notas " + side] == [
            (h, pid)
        ]
    assert len({p for _, p in hosts.values()}) == 2
    print("two private WPF windows enumerated with matching title, PID and handle")
    assert gui.GetForegroundWindow() not in sides
    try:
        assert WORKER.warm()
        res = WORKER.query(
            first,
            800,
            600,
            0,
            0,
            5,
            timeout_s=3,
            edit={"action": "inspect", "value": "Marfil", "label": "Proyecto"},
        )
        print("production worker denied inactive root", res)
        assert res and res[0].get("reason") == "window_not_active" and not res[0]["ok"]
    finally:
        WORKER.close()
    ps = str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    cmd = [
        ps,
        "-NoProfile",
        "-NonInteractive",
        "-EncodedCommand",
        base64.b64encode(CLIENT.encode("utf-16-le")).decode(),
    ]
    with subprocess.Popen(
        cmd,
        creationflags=0x08000000,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        stderr=sys.stderr,
    ) as client:
        assert client.stdout.readline().strip() == "ready"
        focus = [first]
        actions = []

        def get_title():
            return gui.GetWindowText(validated(focus[0]))

        def transport(h, *args, edit=None, **kw):
            assert h == focus[0] and edit["label"] == "Proyecto"
            side = sides[validated(h)]
            actions.append((side, edit["action"]))
            client.stdin.write(json.dumps({**edit, "side": side}) + "\n")
            client.stdin.flush()
            reply = json.loads(client.stdout.readline())
            print("UIA", side, edit["action"], reply["state"])
            return [reply]

        def deny(*a, **kw):
            raise RuntimeError("device access denied")

        root = Path("run")
        shutil.copytree(Path(jarvis.__file__).resolve().parents[2] / "configs", root / "configs")
        rt = build_runtime(root.resolve(), offline=True)
        rt.capture.screen_enabled = True
        rt.voice.set_muted(True)
        try:
            goal = (
                "En la ventana «Notas Norte», escribe en el campo «Proyecto»: Marfil; "
                "en la ventana «Notas Sur», escribe en el campo «Proyecto»: Azul"
            )
            with (
                patch.object(WORKER, "query", transport),
                patch.object(rt.capture, "capture_screen", deny),
                patch.object(rt.capture, "capture_stream_jpeg", deny),
                patch.object(v._GlobalEscapeMonitor, "start", lambda self: None),
                patch.object(v, "_get_physical_cursor_pos", lambda: (100, 200)),
                patch.object(v, "_detect_physical_mouse_takeover", lambda *a, **kw: False),
                patch.object(v, "_detect_physical_keyboard_takeover", lambda **kw: False),
                patch.object(v, "_request_draft_focus", lambda h: focus.__setitem__(0, validated(h)) is None),
                patch.object(v, "get_foreground_hwnd", lambda: focus[0]),
                patch.object(v, "verify_foreground_hwnd", lambda h: h == focus[0]),
                patch.object(v, "get_foreground_window_title", get_title),
                bind_turn(rt.desktop_turns.begin()),
            ):
                task = rt.orchestrator.run_mission(UserRequest(text=goal, source="skydive_local"))
                print("result", task.status, task.response_text[:90])
                assert task.status == TaskStatus.SUCCEEDED and task.evidence[-1]["verified"] is True
                assert actions == [
                    ("Norte", "inspect"),
                    ("Sur", "inspect"),
                    ("Norte", "commit"),
                    ("Norte", "verify"),
                    ("Sur", "commit"),
                    ("Sur", "verify"),
                    ("Norte", "inspect"),
                    ("Sur", "inspect"),
                ]
        finally:
            rt.shutdown()
            if client.poll() is None:
                client.stdin.write("close\n")
                client.stdin.flush()
                client.wait(timeout=4)


def run():
    name = "NovaQA" + uuid.uuid4().hex
    handles = []
    rights = (
        c.DESKTOP_CREATEWINDOW
        | c.DESKTOP_READOBJECTS
        | c.DESKTOP_WRITEOBJECTS
        | c.DESKTOP_CREATEMENU
        | c.DESKTOP_ENUMERATE
    )
    desktop = svc.CreateDesktop(name, 0, rights, None)
    try:
        assert svc.GetUserObjectInformation(desktop, 2) == name and current_desktop() != name
        with tempfile.TemporaryDirectory(prefix="nova-wpf-") as tmp:
            root = Path(tmp)

            def spawn(args, side):
                start = proc.STARTUPINFO()
                start.lpDesktop = name
                # Exclude provider credentials and use a fresh profile, including for UIA.
                env = {
                    k: v
                    for k, v in os.environ.items()
                    if k.upper()
                    in {
                        "SYSTEMROOT",
                        "WINDIR",
                        "PATH",
                        "PATHEXT",
                        "COMSPEC",
                        "PSMODULEPATH",
                        "PROCESSOR_ARCHITECTURE",
                        "PROGRAMFILES",
                        "PROGRAMFILES(X86)",
                        "PROGRAMDATA",
                        "COMMONPROGRAMFILES",
                        "NUMBER_OF_PROCESSORS",
                        "OS",
                        "SYSTEMDRIVE",
                    }
                }
                profile = root / "profile"
                for child in ("Local", "Roaming"):
                    (profile / child).mkdir(parents=True, exist_ok=True)
                source = Path(__file__).resolve().parents[2] / "src"
                if not (source / "jarvis" / "app.py").is_file():
                    raise RuntimeError("Run the lab from the Nova Agent project.")
                env.update(
                    NOVA_QA_DESK=name,
                    NOVA_QA_SIDE=side,
                    HOME=str(profile),
                    USERPROFILE=str(profile),
                    APPDATA=str(profile / "Roaming"),
                    LOCALAPPDATA=str(profile / "Local"),
                    TEMP=tmp,
                    TMP=tmp,
                    QT_QPA_PLATFORM="offscreen",
                    PYTHONUTF8="1",
                    PYTHONDONTWRITEBYTECODE="1",
                    PYTHONPATH=os.pathsep.join([str(source), os.environ.get("PYTHONPATH", "")]),
                )
                p, thread, pid, _ = proc.CreateProcess(
                    None, subprocess.list2cmdline(args), None, None, False, 0x08000000, env, tmp, start
                )
                thread.Close()
                handles.append(p)
                return p, pid

            try:
                compile_apps(root)
                info = {}
                for side in ("Sur", "Norte"):
                    p, pid = spawn([str(root / ("Notas" + side + ".exe"))], side)
                    limit = time.monotonic() + 15
                    while (
                        not (root / (side + ".id")).exists()
                        and time.monotonic() < limit
                        and ev.WaitForSingleObject(p, 60) == 258
                    ):
                        pass
                    if (root / (side + ".err")).exists():
                        raise ValueError((root / (side + ".err")).read_text(encoding="utf-8")[:250])
                    info[side] = [int((root / (side + ".id")).read_text()), pid]
                (root / "windows.json").write_text(json.dumps(info))
                p, _ = spawn([sys.executable, "-B", str(Path(__file__).resolve()), "probe"], "driver")
                if ev.WaitForSingleObject(p, 38000) != 0:
                    raise TimeoutError("The private desktop lab did not finish.")
                print((root / "probe.log").read_text(encoding="utf8"))
                assert proc.GetExitCodeProcess(p) == 0
            finally:
                (root / "finish").touch()
                for p in handles:
                    if ev.WaitForSingleObject(p, 3000) != 0:
                        proc.TerminateProcess(p, 1)
                        ev.WaitForSingleObject(p, 1000)
                    p.Close()
                for side in ("Norte", "Sur"):
                    f = root / (side + ".value")
                    if f.is_file():
                        print(side, f.read_text(encoding="utf-8"))
            assert [(root / (side + ".value")).read_text(encoding="utf-8") for side in ("Norte", "Sur")] == [
                "Marfil",
                "Azul",
            ]
            print("WPF readback passed. Focus and UIA adapter simulated. No desktop switch.")
    finally:
        desktop.CloseDesktop()


if __name__ == "__main__":
    if sys.argv[1:] == ["probe"]:
        if not os.environ.get("NOVA_QA_DESK") or not Path("windows.json").is_file():
            raise SystemExit("Start the lab without arguments.")
        with open("probe.log", "w", encoding="utf-8") as file:
            sys.stdout = sys.stderr = file
            try:

                def offline(event, args):
                    if event in {"socket.connect", "os.startfile"}:
                        raise RuntimeError("Unexpected external I/O in the Windows lab")

                sys.addaudithook(offline)
                probe()
            except BaseException:
                traceback.print_exc()
                sys.exit(1)
    else:
        run()
