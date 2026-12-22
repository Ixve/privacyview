import ctypes
import hashlib
import json
import operator
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import winreg
import zlib
from itertools import cycle
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import pefile
import requests
import win32api

feed = "https://drivers.amd.com/drivers/installer/json/NewComponents.json"
headers = {"Referer": "https://www.amd.com/"}
gazePatch = "https://raw.githubusercontent.com/sinnafuls/gaze-patch/master/GazePatch.ps1"
deskCam = "https://api.github.com/repos/sinnafuls/rust-virtual-cam/releases/latest"
deskCamKey = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{6E095512-BE9A-4490-8A21-CF843DFCC74C}_is1"
cameraKey = r"SYSTEM\CurrentControlSet\Control\DeviceClasses\{e5323777-f976-4f5b-9b55-b94699c46e44}"
knownMask = b"ds^sk94223xjjdsf#$"
maskPattern = rb"\.Common\.Utils\.Template\.TemplateSettingsManager\0.{6}c([^\0]+)\0l(.{4})"
appSettings = {
    "Privacy View Enabled": False,
    "Effect Mode": "Blur",
    "Effect Blur Intensity": 50,
    "Effect Blur Fade": 50,
    "Effect Dim Intensity": 50,
    "Effect Dim Fade": 65,
    "Effect Shape": "Circular",
    "Effect Diameter": 50,
    "Effect Rectangle Width": 50,
    "Effect Rectangle Height": 50,
    "Presence Detection Enabled": False,
    "System Lock Timeout": 10,
    "Window Switching Enabled": False,
    "Window Switching Delay": 500,
    "GazePointerEnabled": True,
    "GazeFilteringEnabled": True,
    "MouseJumpEnabled": False,
    "MouseJumpMode": 1,
    "MouseJumpPreviousVisualizationMode": 2,
    "Camera Tilt": 0,
    "Camera Position": "top",
    "Power Mode": 3,
    "Graphics Device": "CPU",
    "DontShowAgainPrivacyInfo": True,
    "Hotkey Quick Recalibration": "Ctrl+Alt+C",
    "Hotkey Toggle Privacy View": "Ctrl+Alt+B",
    "Hotkey OpenTray": "Ctrl+Alt+T",
}
patches = {
    b"?is_valid_amd_hw_platform@external_vendor@eyeware@@YA_NXZ": b"\xb0\x01\xc3",
    b"?is_amd_oem_platform@external_vendor@eyeware@@YA_NXZ": b"\x32\xc0\xc3",
}

frozen = getattr(sys, "frozen", False)
script = Path(sys.executable if frozen else __file__).resolve()
icon = script if frozen else script.with_name("privacyview.ico")
if not ctypes.windll.shell32.IsUserAnAdmin():
    os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, f'"{script}"', None, 1)
    sys.exit()

options = [
    ("hardware", "Use synthus's hardware support patch", None),
    ("gaze", "Use sinnaful's gaze-patch", None),
    ("deskCam", "Use sinnaful's DeskCam", None),
    ("deskCamBoot", "Start on computer boot", "deskCam"),
    ("deskCamDesktop", "Create DeskCam Desktop shortcut", "deskCam"),
    ("deskCamMenu", "Create DeskCam Start Menu shortcut", "deskCam"),
    ("settings", 'Automatically set up "Privacy View" / "Gaze Highlighter"', None),
    ("boot", 'Automatically start "AMD Privacy View" with computer', None),
    ("desktop", 'Create "AMD Privacy View" Desktop shortcut', None),
    ("menu", 'Create "AMD Privacy View" Start Menu shortcut', None),
]

shortcutScript = """
$ErrorActionPreference = 'Stop'
$link = Join-Path ([Environment]::GetFolderPath($env:PLACE)) "$env:TITLE.lnk"
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
$s.TargetPath = $env:TARGET
$s.WorkingDirectory = $env:FOLDER
$s.Save()
"""
powershell = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass"]
flags = {"check": True, "capture_output": True, "text": True, "creationflags": subprocess.CREATE_NO_WINDOW}


def sameBuild(file):
    new = file.read_bytes()
    old = Path(f"{file}.bak").read_bytes()
    return len(new) == len(old) and sum(map(operator.ne, new, old)) < 64


def getApp(out):
    if (out / "AMDPrivacyView.exe").exists():
        return "already there"

    with tempfile.TemporaryDirectory(prefix="privacyview-") as tmp:
        status.set("Downloading AMD Privacy View")
        r = requests.get(feed, headers=headers, timeout=30)
        r.raise_for_status()
        app = r.json()["SmartBlur"]
        url = app["path"].replace("www2.ati.com", "drivers.amd.com")
        msi = Path(tmp, "privacyview.msi")
        with requests.get(url, headers=headers, stream=True, timeout=30) as r:
            r.raise_for_status()
            size = int(r.headers["Content-Length"])
            done = crc = 0
            with open(msi, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
                    done += len(chunk)
                    crc = zlib.crc32(chunk, crc)
                    progress.set(done * 100 / size)
        if crc != int(app["CRC"], 16):
            raise ValueError("checksum mismatch")

        status.set("Extracting AMD Privacy View")
        subprocess.run(f'msiexec /a "{msi}" /qn TARGETDIR="{tmp}\\files"', **flags)
        src = next(Path(tmp, "files").rglob("AMDPrivacyView.exe")).parent
        part = out.with_name(out.name + ".part")
        status.set("Copying AMD Privacy View")
        try:
            shutil.copytree(src, part, dirs_exist_ok=True)
            part.rename(out)
        finally:
            shutil.rmtree(part, ignore_errors=True)


def patchHardware(dll):
    backup = Path(f"{dll}.bak")
    old = dll.read_bytes()
    data = bytearray(old)
    pe = pefile.PE(data=old)
    rvas = {e.name: e.address for e in pe.DIRECTORY_ENTRY_EXPORT.symbols}
    for name, code in patches.items():
        pos = pe.get_offset_from_rva(rvas[name])
        data[pos:pos + len(code)] = code
    if data == old:
        return "already patched"
    if not backup.exists() or not sameBuild(dll):
        shutil.copy2(dll, backup)
    dll.write_bytes(data)


def patchGaze(exe):
    backup = Path(f"{exe}.bak")
    if backup.exists() and not sameBuild(exe):
        backup.unlink()
    r = requests.get(gazePatch, timeout=30)
    r.raise_for_status()
    with tempfile.TemporaryDirectory(prefix="privacyview-") as tmp:
        patch = Path(tmp, "GazePatch.ps1")
        patch.write_bytes(r.content)
        result = subprocess.run([*powershell, "-File", patch, "-Path", exe], **flags)
    if "Already patched" in result.stdout:
        return "already patched"


def getDeskCam(picked):
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, deskCamKey) as key:
            version = winreg.QueryValueEx(key, "DisplayVersion")[0]
    except FileNotFoundError:
        version = None

    r = requests.get(deskCam, timeout=30)
    r.raise_for_status()
    release = r.json()
    latest = release["tag_name"].lstrip("v")
    if version != latest:
        asset = next(a for a in release["assets"] if a["name"].startswith("DeskCam-Setup"))
        r = requests.get(asset["browser_download_url"], timeout=60)
        r.raise_for_status()
        if "sha256:" + hashlib.sha256(r.content).hexdigest() != asset["digest"]:
            raise ValueError("checksum mismatch")
        with tempfile.TemporaryDirectory(prefix="privacyview-") as tmp:
            setup = Path(tmp, "setup.exe")
            setup.write_bytes(r.content)
            icon = "desktopicon" if "deskCamDesktop" in picked else ""
            tasks = [] if version else [f"/TASKS={icon}"]
            log = f"/LOG={tmp}\\setup.log"
            subprocess.run([setup, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", log, *tasks], **flags)
        if not version and "deskCamMenu" not in picked:
            Path(os.environ["ProgramData"], "Microsoft/Windows/Start Menu/Programs/DeskCam.lnk").unlink(missing_ok=True)

    cam = Path(os.environ["ProgramW6432"], "DeskCam", "deskcam.exe")
    if "deskCamBoot" in picked:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            winreg.SetValueEx(key, "DeskCam", 0, winreg.REG_SZ, f'"{cam}"')
    if "deskCamDesktop" in picked:
        addLink("CommonDesktopDirectory", "DeskCam", cam)
    if "deskCamMenu" in picked:
        addLink("CommonPrograms", "DeskCam", cam)
    subprocess.Popen(["explorer", cam])
    return f"{latest} already installed" if version == latest else f"{latest} installed"


def findCamera():
    try:
        cameras = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, cameraKey)
    except FileNotFoundError:
        return None
    with cameras:
        for i in range(winreg.QueryInfoKey(cameras)[0]):
            device = winreg.EnumKey(cameras, i)
            try:
                with winreg.OpenKey(cameras, device) as key:
                    refs = [winreg.EnumKey(key, n) for n in range(winreg.QueryInfoKey(key)[0])]
            except PermissionError:
                continue
            for ref in refs:
                try:
                    with winreg.OpenKey(cameras, rf"{device}\{ref}\Device Parameters") as key:
                        name = winreg.QueryValueEx(key, "FriendlyName")[0]
                except OSError:
                    continue
                if name.startswith("DeskCam"):
                    return name, "\\\\?\\" + device[4:] + "\\" + ref[1:]


def addSettings(exe, picked):
    code = exe.read_bytes()
    match = re.search(maskPattern, code, re.DOTALL)
    if match and len(match[1]) == int.from_bytes(match[2], "little"):
        mask = match[1]
    elif knownMask in code:
        mask = knownMask
    else:
        raise ValueError("this Privacy View version stores its settings differently, nothing was changed")
    file = Path(os.environ["APPDATA"], "AMD Privacy View", "settings.bin")
    settings = {}
    if file.exists():
        try:
            settings = json.loads(bytes(a ^ b for a, b in zip(file.read_bytes(), cycle(mask))))
        except ValueError:
            raise ValueError("could not read your current Privacy View settings, nothing was changed")
    settings.update(appSettings)

    monitor = win32api.GetMonitorInfo(win32api.MonitorFromPoint((0, 0)))["Device"]
    settings["MainScreenUid"] = win32api.EnumDisplayDevices(monitor, 0).DeviceID
    if "deskCam" in picked or not settings.get("CameraUid"):
        camera = findCamera()
        for _ in range(10):
            if camera or "deskCam" not in picked:
                break
            time.sleep(1)
            camera = findCamera()
        if camera:
            settings["Camera Name"], settings["CameraUid"] = camera

    data = json.dumps(settings, indent=2).encode()
    file.parent.mkdir(exist_ok=True)
    file.write_bytes(bytes(a ^ b for a, b in zip(data, cycle(mask))))
    result = "done"
    if mask != knownMask:
        result += f", this version uses a new mask: {mask.decode(errors='replace')}"
    if not settings.get("CameraUid"):
        result += ", but no camera found, pick one in the app and turn Gaze Highlighter on"
    return result


def addLink(place, title, target):
    env = {"PLACE": place, "TITLE": title, "TARGET": str(target), "FOLDER": str(target.parent)}
    subprocess.run([*powershell, "-Command", shortcutScript], env={**os.environ, **env}, **flags)


def restore(file):
    backup = Path(f"{file}.bak")
    if not backup.exists():
        return "nothing to restore"
    if not sameBuild(file):
        return "backup is from another version, left alone"
    backup.replace(file)
    return "restored"


def run(exe, steps):
    for left in Path(tempfile.gettempdir()).glob("privacyview-*"):
        shutil.rmtree(left, ignore_errors=True)
    report = []
    failed = False
    for name, step, *args in steps:
        if step in (patchHardware, patchGaze, addSettings, addLink) and not exe.exists():
            report.append(f"{name}: skipped, AMD Privacy View is missing")
            continue
        for attempt in range(4):
            if attempt:
                status.set(f"{name} failed, retry {attempt} of 3")
                time.sleep(2)
            status.set(name)
            try:
                report.append(f"{name}: {step(*args) or 'done'}")
                break
            except subprocess.CalledProcessError as e:
                error = e.stderr.split("\nAt ")[0].strip() or e.stdout.strip() or f"exit code {e.returncode}"
            except Exception as e:
                error = str(e)
        else:
            failed = True
            report.append(f"{name}: failed, {error}")
    root.after(0, finish, "\n\n".join(report), failed)


def pick():
    chosen = filedialog.askdirectory(title="Installation folder", initialdir=Path(folder.get()).parent)
    if chosen:
        path = Path(chosen)
        folder.set(path if (path / "AMDPrivacyView.exe").exists() else path / "AMDPrivacyView")


def start(undo):
    out = Path(folder.get())
    exe = out / "AMDPrivacyView.exe"
    dll = out / "eyeware" / "external_vendor.pyd"
    parents = {name: parent for name, _, parent in options}
    picked = {name for name, var in ticks.items() if var.get() and (not parents[name] or ticks[parents[name]].get())}
    problem = None
    if exe.exists():
        if undo or picked & {"hardware", "gaze", "settings"}:
            try:
                open(exe, "r+b").close()
            except PermissionError:
                problem = "AMD Privacy View is running, close it first"
    elif undo:
        problem = f"No AMD Privacy View in {out}"
    elif out.exists():
        problem = f"{out} exists but has no AMDPrivacyView.exe, move or delete it first"
    else:
        needs = {}
        for path, size in [(Path(tempfile.gettempdir()), 1.1), (out, 0.8)]:
            needs[path.anchor] = needs.get(path.anchor, 0) + size
        for drive, size in needs.items():
            free = shutil.disk_usage(drive).free / (1 << 30)
            if free < size:
                problem = f"{drive} needs {size:.1f} GB free, it has {free:.1f} GB"
    if problem:
        messagebox.showerror("AMD Privacy View", problem)
        return

    if undo:
        steps = [(file.name, restore, file) for file in (exe, dll)]
    else:
        steps = [("AMD Privacy View", getApp, out)]
        if "hardware" in picked:
            steps.append(("Hardware support patch", patchHardware, dll))
        if "gaze" in picked:
            steps.append(("gaze-patch", patchGaze, exe))
        if "deskCam" in picked:
            steps.append(("DeskCam", getDeskCam, picked))
        if "settings" in picked:
            steps.append(("Settings", addSettings, exe, picked))
        if "boot" in picked:
            steps.append(("Start with computer", addLink, "Startup", "AMD Privacy View", exe))
        if "desktop" in picked:
            steps.append(("Desktop shortcut", addLink, "Desktop", "AMD Privacy View", exe))
        if "menu" in picked:
            steps.append(("Start Menu shortcut", addLink, "Programs", "AMD Privacy View", exe))
    for b in buttons:
        b.state(["disabled"])
    root.protocol("WM_DELETE_WINDOW", lambda: None)
    threading.Thread(target=run, args=(exe, steps), daemon=True).start()


def finish(report, failed):
    for b in buttons:
        b.state(["!disabled"])
    root.protocol("WM_DELETE_WINDOW", root.destroy)
    status.set("Finished with errors" if failed else "Done")
    show = messagebox.showwarning if failed else messagebox.showinfo
    show("AMD Privacy View", report)


root = tk.Tk()
root.title("privacyview@pcx")
root.resizable(False, False)
if icon.exists():
    root.iconbitmap(default=str(icon))
body = ttk.Frame(root, padding=16)
body.pack(fill="both")

native = [Path(os.environ["ProgramW6432"], "AMD", name) for name in ("AMD Privacy View", "AMDPrivacyView")]
found = next((path for path in native if (path / "AMDPrivacyView.exe").exists()), None)
folder = tk.StringVar(root, found or script.with_name("AMDPrivacyView"))
ttk.Label(body, text="Installation folder").pack(anchor="w")
row = ttk.Frame(body)
row.pack(fill="x", pady=(4, 12))
browse = ttk.Button(row, text="Browse", command=pick)
browse.pack(side="right", padx=(8, 0))
ttk.Entry(row, textvariable=folder, state="readonly").pack(side="left", fill="x", expand=True)

ticks = {}
groups = {}
for name, text, parent in options:
    ticks[name] = tk.BooleanVar(root)
    if parent:
        ttk.Checkbutton(groups[parent], text=text, variable=ticks[name]).pack(anchor="w")
        continue
    box = ttk.Frame(body)
    box.pack(anchor="w", pady=(12 if name == "boot" else 0, 0))
    check = ttk.Checkbutton(box, text=text, variable=ticks[name])
    check.pack(anchor="w")
    if name in [p for _, _, p in options]:
        groups[name] = ttk.Frame(box)
        check["command"] = lambda name=name: (
            groups[name].pack(anchor="w", padx=(24, 0)) if ticks[name].get() else groups[name].pack_forget()
        )

status = tk.StringVar(root, "Found your AMD Privacy View install" if found else "Ready")
progress = tk.DoubleVar(root)
ttk.Progressbar(body, variable=progress, length=360).pack(fill="x", pady=(16, 4))
ttk.Label(body, textvariable=status).pack(anchor="w")
install = ttk.Button(body, text="Install", command=lambda: start(False))
install.pack(side="right", pady=(8, 0))
undo = ttk.Button(body, text="Restore patches", command=lambda: start(True))
undo.pack(side="right", padx=(0, 8), pady=(8, 0))
buttons = [browse, install, undo]
root.mainloop()
