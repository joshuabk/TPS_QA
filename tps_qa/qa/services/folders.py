"""The standard "choose a folder" window of the operating system, for the Import page.

The app runs on the same computer as the browser, so the app itself can open the
normal Windows folder window and read the chosen folder straight from disk. Nothing
is uploaded through the browser. The window is opened by a short helper process,
because a window toolkit must not be started inside the web server's own threads.
"""
import os
import subprocess
import sys

_PICKER = r"""
import sys, tkinter
from tkinter import filedialog
root = tkinter.Tk()
root.withdraw()
root.attributes("-topmost", True)      # in front of the browser
root.update()
path = filedialog.askdirectory(parent=root, title="Choose the folder with the TPS exports",
                               initialdir=sys.argv[1] or None, mustexist=True)
root.destroy()
sys.stdout.buffer.write((path or "").encode("utf-8"))
"""


class PickerUnavailable(Exception):
    pass


_POWERSHELL = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "Add-Type -AssemblyName System.Windows.Forms;"
    "$f=New-Object System.Windows.Forms.FolderBrowserDialog;"
    "$f.Description='Choose the folder with the TPS exports';"
    "if($env:TPSQA_START){$f.SelectedPath=$env:TPSQA_START};"
    "$o=New-Object System.Windows.Forms.Form -Property @{TopMost=$true};"
    "if($f.ShowDialog($o) -eq 'OK'){[Console]::Out.Write($f.SelectedPath)}"
)


def _run(cmd, env=None):
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=900, env=env)
    except subprocess.TimeoutExpired:
        return ""
    except OSError as e:
        raise PickerUnavailable(str(e))
    if r.returncode != 0:
        last = (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["unknown error"])[-1]
        raise PickerUnavailable(last)
    return r.stdout.decode("utf-8", "replace").strip()


def choose_folder(initial=""):
    """Open the folder window and return the chosen path, or "" if the user cancelled."""
    try:
        return _run([sys.executable, "-c", _PICKER, initial or ""])
    except PickerUnavailable:
        if os.name != "nt":
            raise
    # Windows without the tkinter part of Python: use the folder window through PowerShell
    env = dict(os.environ, TPSQA_START=initial or "")
    return _run(["powershell", "-NoProfile", "-STA", "-Command", _POWERSHELL], env=env)
