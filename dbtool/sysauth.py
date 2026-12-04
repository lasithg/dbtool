"""Operating-system user verification for servers/databases with
``security_level: advance``.

The OS decides how the user proves who they are — whatever is configured on the
machine:

* Windows: Windows Hello (PIN, fingerprint, face, security key; password where
  Hello allows it) via ``UserConsentVerifier``.
* macOS: LocalAuthentication (Touch ID, Apple Watch or the login password).
  Needs ``pyobjc-framework-LocalAuthentication``.
* Linux: polkit (``pkexec``), which uses the session's agent — password, or
  fingerprint where fprintd is set up.

dbtool never sees the secret; it only receives "verified" or a reason it was not.
"""

from __future__ import annotations

import base64
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

PROMPT_TIMEOUT = 120  # seconds the user has to answer the OS prompt


@dataclass
class AuthResult:
    ok: bool
    detail: str


class SystemAuthUnavailable(RuntimeError):
    """No usable OS verification on this machine."""


# --------------------------------------------------------------------- Windows
_WIN_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Security.Credentials.UI.UserConsentVerifier,Windows.Security.Credentials.UI,ContentType=WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$t) {
  $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op)); $task.Wait(); $task.Result
}
$U = [Windows.Security.Credentials.UI.UserConsentVerifier]
$avail = Await ($U::CheckAvailabilityAsync()) ([Windows.Security.Credentials.UI.UserConsentVerifierAvailability])
if ("$avail" -ne 'Available') { Write-Output "UNAVAILABLE:$avail"; exit 0 }
$R = [Windows.Security.Credentials.UI.UserConsentVerificationResult]
$res = $null
try {
  # Give the prompt an owner window: a near-invisible, topmost 1x1 window at the
  # centre of the monitor under the mouse, brought to the foreground. Windows
  # Hello then opens centred over it and focused (instead of in a screen corner
  # behind other windows, as it does for a windowless background process).
  Add-Type -AssemblyName System.Windows.Forms
  Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class DbtoolHello {
  [ComImport, Guid("39E050C3-4E74-441A-8DC0-B81104DF949C"), InterfaceType(ComInterfaceType.InterfaceIsIInspectable)]
  interface IUserConsentVerifierInterop {
    [return: MarshalAs(UnmanagedType.IInspectable)]
    object RequestVerificationForWindowAsync(IntPtr appWindow, [MarshalAs(UnmanagedType.HString)] string message, [In] ref Guid riid);
  }
  public static object Request(object factory, IntPtr hwnd, string message) {
    Guid iid = new Guid("FD596FFD-2318-558F-9DBE-D21DF43764A5"); // IAsyncOperation<UserConsentVerificationResult>
    return ((IUserConsentVerifierInterop)factory).RequestVerificationForWindowAsync(hwnd, message, ref iid);
  }
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte scan, uint flags, UIntPtr extra);
}
"@
  $factory = [System.Runtime.InteropServices.WindowsRuntime.WindowsRuntimeMarshal]::GetActivationFactory($U)
  $wa = [System.Windows.Forms.Screen]::FromPoint([System.Windows.Forms.Cursor]::Position).WorkingArea
  $form = New-Object System.Windows.Forms.Form
  $form.FormBorderStyle = 'None'; $form.ShowInTaskbar = $false; $form.TopMost = $true
  $form.StartPosition = 'Manual'; $form.Size = New-Object System.Drawing.Size(1, 1); $form.Opacity = 0.01
  $form.Location = New-Object System.Drawing.Point(($wa.X + [int]($wa.Width / 2)), ($wa.Y + [int]($wa.Height / 2)))
  $form.Show()
  # A synthetic Alt tap lets this background process take the foreground.
  [DbtoolHello]::keybd_event(0x12, 0, 0, [UIntPtr]::Zero); [DbtoolHello]::keybd_event(0x12, 0, 2, [UIntPtr]::Zero)
  [void][DbtoolHello]::SetForegroundWindow($form.Handle); $form.Activate()
  try {
    $op = [DbtoolHello]::Request($factory, $form.Handle, $env:DBTOOL_AUTH_MESSAGE)
    $task = $asTask.MakeGenericMethod($R).Invoke($null, @($op))
    while (-not $task.IsCompleted) { [System.Windows.Forms.Application]::DoEvents(); Start-Sleep -Milliseconds 50 }
    $res = $task.Result
  } finally { $form.Close() }
} catch {
  $res = $null
}
if ($null -eq $res) {
  # Fallback: the plain (unowned) prompt.
  $res = Await ($U::RequestVerificationAsync($env:DBTOOL_AUTH_MESSAGE)) $R
}
Write-Output "RESULT:$res"
"""

_WIN_REASONS = {
    "Canceled": "Verification was cancelled.",
    "RetriesExhausted": "Too many failed verification attempts.",
    "DeviceBusy": "The verification device is busy. Try again.",
    "DeviceNotPresent": "No verification device is available.",
    "NotConfiguredForUser": "Windows Hello is not set up for this user.",
    "DisabledByPolicy": "Windows Hello is disabled by policy.",
}


def _verify_windows(message: str) -> AuthResult:
    encoded = base64.b64encode(_WIN_SCRIPT.encode("utf-16-le")).decode("ascii")
    env = dict(os.environ, DBTOOL_AUTH_MESSAGE=message)
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", encoded],
            capture_output=True, text=True, timeout=PROMPT_TIMEOUT, env=env,
        )
    except subprocess.TimeoutExpired:
        return AuthResult(False, "Verification timed out.")
    except FileNotFoundError as exc:
        raise SystemAuthUnavailable("powershell.exe not found.") from exc
    out = (proc.stdout or "").strip().splitlines()
    line = out[-1] if out else ""
    if line.startswith("UNAVAILABLE:"):
        reason = line.split(":", 1)[1]
        raise SystemAuthUnavailable(
            _WIN_REASONS.get(reason, f"Windows Hello is not available ({reason}).")
            + " Set up a PIN, fingerprint or face in Settings > Accounts > Sign-in options."
        )
    if line.startswith("RESULT:"):
        res = line.split(":", 1)[1]
        if res == "Verified":
            return AuthResult(True, "Verified with Windows Hello.")
        return AuthResult(False, _WIN_REASONS.get(res, f"Verification failed ({res})."))
    err = (proc.stderr or "").strip().splitlines()
    raise SystemAuthUnavailable(
        "Windows verification could not run: " + (err[-1] if err else f"exit code {proc.returncode}")
    )


# ----------------------------------------------------------------------- macOS
def _verify_macos(message: str) -> AuthResult:
    try:
        import LocalAuthentication  # type: ignore  # pyobjc
    except ImportError as exc:
        raise SystemAuthUnavailable(
            "macOS verification needs pyobjc: pip install pyobjc-framework-LocalAuthentication"
        ) from exc
    ctx = LocalAuthentication.LAContext.alloc().init()
    policy = LocalAuthentication.LAPolicyDeviceOwnerAuthentication  # biometrics or password
    ok, err = ctx.canEvaluatePolicy_error_(policy, None)
    if not ok:
        raise SystemAuthUnavailable(f"macOS verification is not available: {err}")
    done = threading.Event()
    result = {}

    def reply(success, error):
        result["ok"], result["err"] = bool(success), error
        done.set()

    ctx.evaluatePolicy_localizedReason_reply_(policy, message, reply)
    if not done.wait(PROMPT_TIMEOUT):
        return AuthResult(False, "Verification timed out.")
    if result.get("ok"):
        return AuthResult(True, "Verified with macOS authentication.")
    return AuthResult(False, f"Verification failed: {result.get('err')}")


# ----------------------------------------------------------------------- Linux
def _verify_linux(message: str) -> AuthResult:  # noqa: ARG001 - polkit shows its own text
    try:
        proc = subprocess.run(["pkexec", "/bin/true"], capture_output=True, text=True,
                              timeout=PROMPT_TIMEOUT)
    except FileNotFoundError as exc:
        raise SystemAuthUnavailable("pkexec (polkit) is not installed.") from exc
    except subprocess.TimeoutExpired:
        return AuthResult(False, "Verification timed out.")
    if proc.returncode == 0:
        return AuthResult(True, "Verified with polkit.")
    if proc.returncode == 126:
        return AuthResult(False, "Verification was cancelled.")
    if proc.returncode == 127 and "agent" in (proc.stderr or "").lower():
        raise SystemAuthUnavailable("No polkit authentication agent is running in this session.")
    return AuthResult(False, "Verification failed.")


def _platform_verifier() -> Callable[[str], AuthResult]:
    if sys.platform.startswith("win"):
        return _verify_windows
    if sys.platform == "darwin":
        return _verify_macos
    return _verify_linux


# ------------------------------------------------------------------ gatekeeper
class SystemAuthenticator:
    """Serialises OS prompts so concurrent requests never stack dialogs.

    One user action in the UI can fire a few requests at once (e.g. selecting a
    database loads its details and tables). A success is remembered per scope —
    the caller's key, e.g. ``drop:prod`` — for ``reauth_seconds``
    (3600 by default); with 0 it still covers the same-click ``burst_seconds``.
    """

    def __init__(self, reauth_seconds: int = 3600, burst_seconds: int = 5,
                 verifier: Optional[Callable[[str], AuthResult]] = None) -> None:
        self.window = max(int(reauth_seconds), int(burst_seconds))
        self._verify = verifier or _platform_verifier()
        self._lock = threading.Lock()
        self._last_ok: dict = {}

    def verify(self, scope: str, message: str) -> AuthResult:
        with self._lock:
            last = self._last_ok.get(scope)
            if last and time.monotonic() - last < self.window:
                return AuthResult(True, "Recently verified.")
            result = self._verify(message)
            if result.ok:
                self._last_ok[scope] = time.monotonic()
            return result
