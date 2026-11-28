"""Windows desktop toast notifications via built-in Windows.UI.Notifications in PowerShell.

No external modules or dependencies required.
"""
from __future__ import annotations

import base64
import logging
import os
import subprocess
import sys

logger = logging.getLogger(__name__)

POWERSHELL_TOAST = """
param($t, $b)
$raw_t = if ($t) { $t } else { $args[0] }
$raw_b = if ($b) { $b } else { $args[1] }
$title = if ($raw_t) { [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($raw_t)) } else { "" }
$body = if ($raw_b) { [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($raw_b)) } else { "" }

[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null

$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$nodes = $template.GetElementsByTagName("text")
if ($nodes.Count -gt 0) { $nodes.Item(0).AppendChild($template.CreateTextNode($title)) | Out-Null }
if ($nodes.Count -gt 1) { $nodes.Item(1).AppendChild($template.CreateTextNode($body)) | Out-Null }

$toast = [Windows.UI.Notifications.ToastNotification]::new($template)
$appId = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
"""


def toast(title: str, body: str = "") -> None:
    """Show a Windows toast notification.

    No-op off Windows. Title and body are encoded in base64 and decoded inside PowerShell
    to prevent string interpolation issues. Errors are logged and swallowed.
    """
    if sys.platform != "win32":
        return
    try:
        t_b64 = base64.b64encode(str(title or "").encode("utf-8")).decode("ascii")
        b_b64 = base64.b64encode(str(body or "").encode("utf-8")).decode("ascii")
        cmd = ["powershell", "-NoProfile", "-Command", f"& {{ {POWERSHELL_TOAST} }}", t_b64, b_b64]
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        subprocess.run(cmd, capture_output=True, timeout=10, check=True, **kwargs)
    except Exception as exc:
        logger.warning("Toast notification failed: %s", exc)
