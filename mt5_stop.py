#!/usr/bin/env python3
"""Stop MT5 terminal64.exe, leftover metatester64.exe agents, and batch Python.

Also frees localhost:3000–3015 held by orphan tester agents so the next
Strategy Tester launch (or ``pnpm dev``) can bind them. On Linux, dashboard
Stop then runs ``wineserver -k`` and verifies the tester images are gone.

Windows uses ``taskkill`` / PowerShell. Linux (Wine sandbox) uses ``pkill`` /
``/proc`` via ``mt5_tester_runtime`` helpers.
"""

from __future__ import annotations

import subprocess
import sys

from mt5_tester_runtime import (
    force_kill_terminal64,
    free_local_tester_ports,
    mt5_tester_images_running,
)

PYTHON_SCRIPTS = ("mt5_batch_optimize",)


def _is_windows() -> bool:
    return sys.platform == "win32"


def shutdown_wineserver() -> None:
    """Ask Wine to tear down the prefix server after MT5 images are killed.

    No-op on Windows. Dashboard Stop uses this so ``wineserver`` does not keep
    burning CPU after ``terminal64.exe`` exits; mid-job ``force_kill_terminal64``
    intentionally leaves wineserver alone.
    """
    if _is_windows():
        return
    subprocess.run(
        ["wineserver", "-k"],
        check=False,
        capture_output=True,
        text=True,
    )


def _run_powershell(script: str) -> None:
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        check=False,
    )


def stop_python_batch_scripts() -> None:
    if not _is_windows():
        for name in PYTHON_SCRIPTS:
            subprocess.run(
                ["pkill", "-f", name],
                check=False,
                capture_output=True,
                text=True,
            )
        print("Stopped matching python batch scripts (if any)")
        return
    match = " -or ".join(
        f"$_.CommandLine -like '*{name}*'" for name in PYTHON_SCRIPTS
    )
    _run_powershell(
        "$procs = Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
        f"| Where-Object {{ {match} }}; "
        "if ($procs) { $procs | ForEach-Object { "
        "Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; "
        "Write-Host ('Stopped python pid ' + $_.ProcessId) } } "
        "else { Write-Host 'No MT5 python batch script running' }"
    )


def _stop_image(image_name: str) -> None:
    result = subprocess.run(
        ["taskkill", "/IM", image_name, "/F"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return
    output = f"{result.stdout}\n{result.stderr}".lower()
    if result.returncode == 128 or "not found" in output:
        print(f"No {image_name} process running")
        return
    message = (
        (result.stderr or result.stdout or "").strip()
        or f"taskkill {image_name} failed (code {result.returncode})"
    )
    print(message, file=sys.stderr)
    raise SystemExit(result.returncode)


def stop_terminal64() -> None:
    # Terminal first so it cannot respawn agents, then leftover testers.
    # Linux Wine: image kill → wineserver -k → re-kill stragglers → verify.
    if not _is_windows():
        force_kill_terminal64()
        shutdown_wineserver()
        # wineserver -k can leave PE processes briefly; sweep images again.
        force_kill_terminal64()
        remaining = mt5_tester_images_running()
        if remaining:
            listed = ", ".join(remaining)
            print(
                f"MT5 tester still running after stop: {listed}",
                file=sys.stderr,
            )
            raise SystemExit(1)
        print("Stopped terminal64.exe / metatester64.exe (Wine)")
        return
    # Always attempt both; re-raise the first failure after cleanup.
    first_error: BaseException | None = None
    for image_name in ("terminal64.exe", "metatester64.exe"):
        try:
            _stop_image(image_name)
        except SystemExit as exc:
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error


def free_tester_ports() -> None:
    """Reap MT5 listeners still holding localhost:3000–3015 after image kill."""
    killed = free_local_tester_ports()
    if killed:
        print(
            "Freed localhost tester port(s) held by pid(s): "
            + ", ".join(str(pid) for pid in killed)
        )
    else:
        print("localhost:3000–3015 clear of MT5 tester agents")


def main() -> int:
    stop_python_batch_scripts()
    stop_terminal64()
    free_tester_ports()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
