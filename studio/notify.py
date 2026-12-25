"""A Windows notification from Loose Cut itself: works with the dashboard's tab closed."""
from __future__ import annotations

import base64
import logging
import os
import subprocess
import sys
from xml.sax.saxutils import escape, quoteattr

log = logging.getLogger("notify")

APP = "LooseCut"
HOME = "http://localhost:8790/#posting"
# the text travels in an environment variable, never as part of the command
SCRIPT = """$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml($env:LOOSECUT_TOAST)
$n = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('LooseCut')
$n.Show((New-Object Windows.UI.Notifications.ToastNotification $x))
Start-Sleep -Milliseconds 800
if ("$($n.Setting)" -ne 'Enabled') { [Console]::Error.Write("Windows has them switched off: $($n.Setting)"); exit 1 }
"""


def toast_xml(title: str, body: str) -> str:
    """Stays on screen until it's clicked or closed; a click opens the Posting page."""
    return (f'<toast scenario="reminder" activationType="protocol" launch={quoteattr(HOME)}><visual><binding template="ToastGeneric">'
            f"<text>{escape(title)}</text><text>{escape(body)}</text></binding></visual><actions>"
            f'<action content="Open Loose Cut" activationType="protocol" arguments={quoteattr(HOME)}/>'
            '<action content="Dismiss" activationType="system" arguments="dismiss"/></actions></toast>')


def _register() -> None:
    """Windows only shows notifications of programs it knows by name."""
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{APP}") as k:
        winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, "Loose Cut")


def send(title: str, body: str) -> str:
    """Show it. Returns "" or what went wrong; never raises, posting goes on without it."""
    if sys.platform != "win32":
        return "Notifications only work on Windows"
    try:
        _register()
        r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", base64.b64encode(SCRIPT.encode("utf-16-le")).decode()],
                           env={**os.environ, "LOOSECUT_TOAST": toast_xml(title, body)}, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, errors="replace", timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
        problem = "" if r.returncode == 0 else (r.stderr.strip()[:300] or "Windows didn't show it")
    except (OSError, subprocess.SubprocessError) as e:
        problem = str(e)[:300]
    if problem:
        log.warning("notification not shown: %s", problem)
    return problem
