"""Shared MT5 Strategy Tester launch helpers (ini, reports, managed terminal)."""

from __future__ import annotations

import csv
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPORT_SUFFIXES = (".htm", ".html", ".xml")
# MT5 truncates Report= values around 181-183 chars (181 OK, 183 drops chars).
MT5_REPORT_PATH_MAX_LEN = 180
_TERMINAL_EXIT_WAIT_SEC = 60.0
_TERMINAL_EXIT_POLL_SEC = 0.5
# After killing leftover agents, wait for 127.0.0.1:3000+ to be reusable.
_AGENT_PORT_SETTLE_SEC = 1.0
_TERMINAL_IMAGE = "terminal64.exe"
_TESTER_AGENT_IMAGE = "metatester64.exe"
# MT5 local agents bind 127.0.0.1:3000 (same default as Next.js `pnpm dev`).
LOCAL_TESTER_AGENT_PORT = 3000
# Local agents may occupy a contiguous span (3000–3015).
LOCAL_TESTER_AGENT_PORT_SPAN = 16
_ALLOWED_ON_TESTER_PORT = frozenset({"metatester64.exe", "terminal64.exe"})
# Win32 ShowWindow: maximize and activate so the operator can watch tick download / tester.
SW_SHOWMAXIMIZED = 3

_managed_terminal: subprocess.Popen[Any] | None = None
_WINE_DRIVE_Z = "Z:"
_SS_PID_PATTERN = re.compile(r"pid=(\d+)", re.IGNORECASE)
_SS_USERS_PATTERN = re.compile(r'users:\(\("([^"]+)",pid=(\d+)', re.IGNORECASE)


def _is_windows() -> bool:
    return sys.platform == "win32"


def to_wine_path(path: Path | str) -> str:
    """Map a host path to a Wine ``Z:\\…`` path (default drive mapping).

    Pure helper for unit tests; does not invoke ``winepath``. Absolute Windows
    paths (``C:\\…``) are returned unchanged with backslashes. POSIX absolute
    paths are string-mapped (never through ``Path``) so Windows hosts can unit
    test Linux sandbox path translation without ``/opt`` becoming ``C:\\opt``.
    """
    text = str(path).strip()
    if not text:
        return _WINE_DRIVE_Z + "\\"
    if re.match(r"^[A-Za-z]:[\\/]", text):
        return text.replace("/", "\\")
    if text.upper().startswith("Z:"):
        return text.replace("/", "\\")
    # POSIX absolute (including paths written with backslashes in tests).
    if text.startswith("/") or text.startswith("\\"):
        posix = text.replace("\\", "/")
        while "//" in posix:
            posix = posix.replace("//", "/")
        return _WINE_DRIVE_Z + posix.replace("/", "\\")
    resolved = Path(text).expanduser().resolve()
    posix = resolved.as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    return _WINE_DRIVE_Z + posix.replace("/", "\\")


def wrap_wine_cmd(cmd: list[str]) -> list[str]:
    """Prefix ``wine`` and translate ``/config:`` / ``/compile:`` / ``/log:`` paths.

    No-op on Windows. On Linux, leaves already-wine-wrapped commands alone.
    The executable path stays a host path (Wine opens it directly).
    """
    if _is_windows() or not cmd:
        return list(cmd)
    out = list(cmd)
    first_name = out[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if first_name in {"wine", "wine64", "wine-stable"}:
        return out
    translated: list[str] = []
    for arg in out:
        lower = arg.lower()
        matched = False
        for prefix in ("/config:", "/compile:", "/log:", "/include:"):
            if lower.startswith(prefix):
                raw = arg[len(prefix) :].strip().strip('"')
                arg = f"{arg[: len(prefix)]}{to_wine_path(raw)}"
                matched = True
                break
        translated.append(arg if matched else arg)
    return ["wine", *translated]


def listening_pids_from_ss(output: str, port: int) -> list[int]:
    """Parse PIDs listening on ``port`` from ``ss -ltnp`` output."""
    return listening_pids_from_ss_ports(output, {port}).get(port, [])


def listening_pids_from_ss_ports(
    output: str,
    ports: set[int] | frozenset[int],
) -> dict[int, list[int]]:
    """Parse LISTEN PIDs for each port in ``ports`` from ``ss -ltnp`` output.

    Handles both ``127.0.0.1:3000`` and ``*:3000`` / ``[::]:3000`` local addresses,
    and optional ``users:(("name",pid=N,fd=M))`` process annotations.
    """
    by_port: dict[int, list[int]] = {port: [] for port in ports}
    for raw in output.splitlines():
        line = raw.strip()
        if not line or "LISTEN" not in line.upper():
            continue
        local_port: int | None = None
        # Prefer the first host:port token after the state columns.
        for token in line.split():
            parsed = _local_addr_port(token)
            if parsed is not None:
                local_port = parsed
                break
        if local_port is None or local_port not in by_port:
            continue
        pids: list[int] = []
        users = _SS_USERS_PATTERN.search(line)
        if users:
            pids.append(int(users.group(2)))
        else:
            for match in _SS_PID_PATTERN.finditer(line):
                pids.append(int(match.group(1)))
        for pid in pids:
            if pid not in by_port[local_port]:
                by_port[local_port].append(pid)
    return by_port


def image_from_cmdline(raw: bytes) -> str | None:
    """Return the basename of argv[0] from a ``/proc/.../cmdline`` blob.

    Matches the Wine *executable*, never a Python process whose arguments
    merely mention ``terminal64.exe`` / ``metatester64.exe``.
    """
    if not raw:
        return None
    # cmdline is NUL-separated; argv[0] is the first segment.
    argv0 = raw.split(b"\x00", 1)[0]
    if not argv0:
        return None
    text = argv0.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    # Wine may use ``Z:\…\terminal64.exe`` or ``/opt/…/terminal64.exe``.
    name = text.replace("\\", "/").rsplit("/", 1)[-1]
    return name or None


def _linux_pids_for_image(image_name: str) -> list[int]:
    """Return PIDs whose argv[0] basename equals ``image_name`` (case-insensitive)."""
    needle = image_name.lower()
    pids: list[int] = []
    try:
        proc_root = Path("/proc")
        entries = list(proc_root.iterdir())
    except OSError:
        return []
    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        cmdline = entry / "cmdline"
        try:
            raw = cmdline.read_bytes()
        except OSError:
            continue
        image = image_from_cmdline(raw)
        if image is None or image.lower() != needle:
            continue
        pid = int(name)
        if pid not in pids:
            pids.append(pid)
    return pids


def _is_mt5_image(name: str | None) -> bool:
    """True for terminal/tester image names, including Wine-truncated ``metatester64.e``."""
    if not name:
        return False
    image_l = name.lower()
    if image_l in _ALLOWED_ON_TESTER_PORT:
        return True
    return any(
        image_l.startswith(allowed.removesuffix(".exe"))
        for allowed in _ALLOWED_ON_TESTER_PORT
    )


def _linux_rss_mb_for_image(image_name: str) -> float:
    total_kb = 0
    found = False
    for pid in _linux_pids_for_image(image_name):
        status = Path(f"/proc/{pid}/status")
        if not status.is_file():
            continue
        try:
            text = status.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            raise RuntimeError("Cannot monitor MT5 tester memory") from error
        for line in text.splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) < 2:
                    raise RuntimeError("Cannot parse MT5 tester memory usage")
                total_kb += int(parts[1])
                found = True
                break
    if not found and _linux_pids_for_image(image_name):
        raise RuntimeError("Cannot parse MT5 tester memory usage")
    return total_kb / 1024.0


def mt5_tester_memory_mb() -> float:
    """Working set of local MT5 tester agents; fail closed if it cannot be read."""
    if not _is_windows():
        try:
            return _linux_rss_mb_for_image(_TESTER_AGENT_IMAGE)
        except RuntimeError:
            raise
        except OSError as error:
            raise RuntimeError("Cannot monitor MT5 tester memory") from error
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq metatester64.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError("Cannot monitor MT5 tester memory") from error
    if result.returncode != 0:
        raise RuntimeError(f"Cannot monitor MT5 tester memory: {result.stderr.strip()}")
    total_kb = 0
    for row in csv.reader(result.stdout.splitlines()):
        if len(row) >= 5 and row[0].lower() == "metatester64.exe":
            memory_kb = re.sub(r"[^0-9]", "", row[4])
            if not memory_kb:
                raise RuntimeError("Cannot parse MT5 tester memory usage")
            total_kb += int(memory_kb)
    return total_kb / 1024.0


def format_set_param_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return ""
    return str(v)


_TESTER_INI_KEYS = (
    "Expert",
    "ExpertParameters",
    "Symbol",
    "Period",
    "Login",
    "Model",
    "ExecutionMode",
    "Optimization",
    "OptimizationCriterion",
    "FromDate",
    "ToDate",
    "ForwardMode",
    "ForwardDate",
    "Report",
    "ReplaceReport",
    "ShutdownTerminal",
    "Deposit",
    "Currency",
    "Leverage",
    "UseLocal",
    "UseRemote",
    "UseCloud",
    "Visual",
    "Port",
)
_STARTUP_INI_KEYS = (
    "Script",
    "ScriptParameters",
    "Symbol",
    "Period",
    "Template",
    "Expert",
    "ExpertParameters",
    "ShutdownTerminal",
)
_COMMON_INI_KEYS = (
    "Login",
    "Password",
    "Server",
    "ProxyEnable",
    "KeepPrivate",
    "NewsEnable",
)

# Docker entrypoint writes this before unsetting MT5_PASSWORD from the worker env.
DEFAULT_COMMON_AUTH_INI = Path("/dev/shm/mt5_common_auth.ini")
TESTER_RAM_DIR = Path("/dev/shm")


def resolve_tester_common_auth() -> dict[str, str] | None:
    """Credentials for a ``[Common]`` block alongside ``[Tester]``.

    Wine/portable MT5 ignores ``[Tester] Login=`` unless the same ``/config``
    also authorizes the account via ``[Common] Login/Password/Server``. Prefer
    the memory-backed ini from the Docker entrypoint; fall back to ``MT5_*``
    env (native workers or ``docker exec``).
    """
    shm = Path(
        os.environ.get("MT5_COMMON_AUTH_INI", str(DEFAULT_COMMON_AUTH_INI))
    )
    if shm.is_file():
        parsed = _parse_common_auth_ini(shm)
        if parsed is not None:
            return parsed
    login = os.environ.get("MT5_LOGIN", "").strip()
    password = os.environ.get("MT5_PASSWORD", "").strip()
    server = os.environ.get("MT5_SERVER", "").strip()
    if not (login and password and server):
        return None
    return {
        "Login": login,
        "Password": password,
        "Server": server,
        "ProxyEnable": "0",
        "KeepPrivate": "1",
        "NewsEnable": "0",
    }


def _parse_common_auth_ini(path: Path) -> dict[str, str] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    values: dict[str, str] = {}
    in_common = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(";") or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_common = line[1:-1].strip().lower() == "common"
            continue
        if not in_common or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key in _COMMON_INI_KEYS:
            values[key] = value.strip()
    login = values.get("Login", "").strip()
    password = values.get("Password", "").strip()
    server = values.get("Server", "").strip()
    if not (login and password and server):
        return None
    return {
        "Login": login,
        "Password": password,
        "Server": server,
        "ProxyEnable": values.get("ProxyEnable", "0") or "0",
        "KeepPrivate": values.get("KeepPrivate", "1") or "1",
        "NewsEnable": values.get("NewsEnable", "0") or "0",
    }


def scrub_ini_secrets(path: Path) -> None:
    """Remove ``Password=`` lines from a persisted native tester ini after exit."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    scrubbed = "\n".join(
        line for line in text.splitlines() if not line.startswith("Password=")
    )
    if scrubbed != text.rstrip("\n"):
        path.write_text(scrubbed + "\n", encoding="utf-8")


def prepare_tester_ini(
    path: Path, cfg: dict[str, Any], *, common: dict[str, Any] | None = None
) -> Path:
    """Write a diagnostic ini and return the path MT5 should actually launch.

    Under Wine, keep the authenticated copy in /dev/shm until MT5 exits. The
    persisted job ini never contains Password=, even if the worker is killed.
    Native Windows keeps its existing write-then-scrub behavior.
    """
    if common and not _is_windows():
        if not TESTER_RAM_DIR.is_dir():
            raise RuntimeError(f"Memory-backed tester config directory missing: {TESTER_RAM_DIR}")
        public_common = {key: value for key, value in common.items() if key != "Password"}
        write_ini(path, cfg, common=public_common)
        fd, temp_name = tempfile.mkstemp(
            prefix="mt5-tester-", suffix=".ini", dir=TESTER_RAM_DIR
        )
        os.close(fd)
        launch_path = Path(temp_name)
        try:
            write_ini(launch_path, cfg, common=common)
        except BaseException:
            launch_path.unlink(missing_ok=True)
            raise
        return launch_path
    write_ini(path, cfg, common=common)
    return path


def cleanup_tester_ini(path: Path, launch_path: Path) -> None:
    """Remove the launch copy and scrub a native Windows diagnostic ini."""
    try:
        if launch_path != path:
            launch_path.unlink(missing_ok=True)
    finally:
        scrub_ini_secrets(path)


def write_ini(
    path: Path,
    cfg: dict[str, Any],
    *,
    startup: dict[str, Any] | None = None,
    common: dict[str, Any] | None = None,
) -> None:
    """Write a terminal ``/config`` ini.

    When ``startup`` is ``None`` and ``common`` is ``None``, output is a
    ``[Tester]`` section only (legacy byte-identical). When ``startup`` is set
    and ``cfg`` is empty, only ``[StartUp]`` is written (script prefetch
    launches). ``common`` adds a leading ``[Common]`` block (broker auth for
    Strategy Tester under Wine).
    """
    lines: list[str] = []
    if common:
        lines.append("[Common]")
        for key in _COMMON_INI_KEYS:
            value = common.get(key)
            if value not in (None, ""):
                lines.append(f"{key}={value}")
    if startup is None or cfg:
        if lines:
            lines.append("")
        lines.append("[Tester]")
        for key in _TESTER_INI_KEYS:
            value = cfg.get(key)
            if value not in (None, ""):
                lines.append(f"{key}={value}")
    if startup is not None:
        if lines:
            lines.append("")
        lines.append("[StartUp]")
        for key in _STARTUP_INI_KEYS:
            value = startup.get(key)
            if value not in (None, ""):
                lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def compile_mql5(*, source_path: Path, editor: Path, log_path: Path) -> Path:
    """Compile ``source_path`` with MetaEditor; return the fresh ``.ex5`` path."""
    compiled_path = source_path.with_suffix(".ex5")
    compiled_path.unlink(missing_ok=True)
    log_path.unlink(missing_ok=True)
    if not editor.is_file():
        raise FileNotFoundError(f"MetaEditor not found beside terminal: {editor}")
    started_at = time.time()
    compile_cmd = wrap_wine_cmd(
        [str(editor), f"/compile:{source_path}", f"/log:{log_path}"]
    )
    subprocess.run(
        compile_cmd,
        cwd=str(editor.parent),
        timeout=180,
        check=False,
    )
    if not log_path.is_file():
        raise RuntimeError(f"MetaEditor did not produce a compile log: {log_path}")
    log_bytes = log_path.read_bytes()
    log = log_bytes.decode(
        "utf-16" if log_bytes.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig",
        errors="replace",
    )
    if (
        "Result: 0 errors" not in log
        or not compiled_path.is_file()
        or compiled_path.stat().st_mtime + 2.0 < started_at
    ):
        raise RuntimeError(f"MQL5 compilation failed: {log_path}")
    return compiled_path


def _image_running(image_name: str) -> bool:
    if not _is_windows():
        return bool(_linux_pids_for_image(image_name))
    result = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/NH"],
        capture_output=True,
        text=True,
        check=False,
    )
    return image_name.lower() in (result.stdout or "").lower()


def _terminal_process_running() -> bool:
    return _image_running(_TERMINAL_IMAGE)


def _tester_stack_running() -> bool:
    return _image_running(_TERMINAL_IMAGE) or _image_running(_TESTER_AGENT_IMAGE)


def _taskkill_image(image_name: str) -> None:
    if not _is_windows():
        # Kill only PIDs whose argv[0] is the image — never ``pkill -f``, which
        # would also match a Python process whose arguments mention the path.
        for pid in _linux_pids_for_image(image_name):
            _taskkill_pid(pid)
        return
    subprocess.run(
        ["taskkill", "/IM", image_name, "/F"],
        check=False,
        capture_output=True,
        text=True,
    )


def _taskkill_pid(pid: int) -> None:
    if pid <= 0:
        return
    if not _is_windows():
        try:
            os.kill(pid, 9)
        except (OSError, ProcessLookupError):
            pass
        return
    subprocess.run(
        ["taskkill", "/PID", str(pid), "/F"],
        check=False,
        capture_output=True,
        text=True,
    )


def local_tester_agent_ports() -> range:
    start = LOCAL_TESTER_AGENT_PORT
    return range(start, start + LOCAL_TESTER_AGENT_PORT_SPAN)


def listening_pids_from_netstat(output: str, port: int) -> list[int]:
    """Parse PIDs in LISTENING state on ``port`` from ``netstat -ano`` output."""
    return listening_pids_from_netstat_ports(output, {port}).get(port, [])


def listening_pids_from_netstat_ports(
    output: str,
    ports: set[int] | frozenset[int],
) -> dict[int, list[int]]:
    """Parse LISTENING PIDs for each port in ``ports`` from ``netstat -ano`` output."""
    by_port: dict[int, list[int]] = {port: [] for port in ports}
    for raw in output.splitlines():
        line = raw.strip()
        if "LISTENING" not in line.upper():
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        local = parts[1] if parts[0].upper() in {"TCP", "UDP"} else parts[0]
        port = _local_addr_port(local)
        if port is None or port not in by_port:
            continue
        try:
            pid = int(parts[-1])
        except ValueError:
            continue
        if pid not in by_port[port]:
            by_port[port].append(pid)
    return by_port


def _local_addr_port(addr: str) -> int | None:
    if addr.startswith("["):
        _host, sep, port_s = addr.rpartition("]:")
        if sep != "]:":
            return None
    else:
        _host, sep, port_s = addr.rpartition(":")
        if sep != ":":
            return None
    try:
        return int(port_s)
    except ValueError:
        return None


def _image_name_for_pid(pid: int) -> str | None:
    if pid <= 0:
        return None
    if not _is_windows():
        cmdline = Path(f"/proc/{pid}/cmdline")
        if cmdline.is_file():
            try:
                raw = cmdline.read_bytes()
            except OSError:
                raw = b""
            image = image_from_cmdline(raw)
            if image:
                # Normalize known MT5 images to the canonical names used elsewhere.
                lower = image.lower()
                for known in (_TERMINAL_IMAGE, _TESTER_AGENT_IMAGE):
                    if lower == known.lower() or lower.startswith(
                        known.removesuffix(".exe").lower()
                    ):
                        return known
                return image
        comm = Path(f"/proc/{pid}/comm")
        if comm.is_file():
            try:
                name = comm.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return None
            return name or None
        return None
    result = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        check=False,
    )
    line = (result.stdout or "").strip()
    if not line or line.lower().startswith("info:"):
        return None
    name = line.split(",")[0].strip().strip('"')
    return name or None


def _listener_images_on_port(port: int) -> list[str]:
    names: list[str] = []
    for pid in _listener_pids_on_tester_ports().get(port, []):
        image = _image_name_for_pid(pid)
        if image:
            names.append(image)
    return names


def _listener_pids_on_tester_ports() -> dict[int, list[int]]:
    ports = set(local_tester_agent_ports())
    if not _is_windows():
        try:
            result = subprocess.run(
                ["ss", "-ltnp"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return {port: [] for port in ports}
        return listening_pids_from_ss_ports(result.stdout or "", ports)
    result = subprocess.run(
        ["netstat", "-ano", "-p", "TCP"],
        capture_output=True,
        text=True,
        check=False,
    )
    return listening_pids_from_netstat_ports(result.stdout or "", ports)


def reap_mt5_listeners_on_tester_ports() -> list[int]:
    """Kill MT5 PIDs still LISTENING on localhost:3000–3015.

    Returns the PIDs that were targeted. Foreign listeners (e.g. node) are left
    alone — preflight uses ``reap_foreign_listeners_on_local_tester_port`` before
    ``assert_local_tester_port_free``.
    """
    killed: list[int] = []
    for _port, pids in _listener_pids_on_tester_ports().items():
        for pid in pids:
            if pid in killed:
                continue
            image = _image_name_for_pid(pid)
            if not _is_mt5_image(image):
                continue
            _taskkill_pid(pid)
            killed.append(pid)
    return killed


def reap_foreign_listeners_on_local_tester_port() -> list[int]:
    """Kill non-MT5 PIDs LISTENING on localhost:3000 so local agents can bind.

    Targets only ``LOCAL_TESTER_AGENT_PORT`` (not 3001-3015). Kills by PID from
    netstat/ss — never image-wide kill — so unrelated processes survive.
    """
    killed: list[int] = []
    for pid in _listener_pids_on_tester_ports().get(LOCAL_TESTER_AGENT_PORT, []):
        if pid in killed:
            continue
        image = _image_name_for_pid(pid)
        # Unresolved identity: leave the listener alone (fail closed).
        if image is None:
            continue
        if _is_mt5_image(image):
            continue
        _taskkill_pid(pid)
        killed.append(pid)
    return killed


def free_local_tester_ports() -> list[int]:
    """Wait for MT5 images to exit, then free leftover listeners on 3000–3015."""
    _wait_until_image_exits(_TERMINAL_IMAGE, timeout_seconds=10.0)
    _wait_until_image_exits(_TESTER_AGENT_IMAGE, timeout_seconds=10.0)
    killed = reap_mt5_listeners_on_tester_ports()
    if killed or _listener_pids_on_tester_ports().get(LOCAL_TESTER_AGENT_PORT):
        # Second pass after settle: agents sometimes rebind briefly while exiting.
        time.sleep(_AGENT_PORT_SETTLE_SEC)
        for pid in reap_mt5_listeners_on_tester_ports():
            if pid not in killed:
                killed.append(pid)
    time.sleep(_AGENT_PORT_SETTLE_SEC)
    return killed


def assert_local_tester_port_free() -> None:
    """Fail if a non-MT5 process owns the local tester agent port (default 3000)."""
    images = _listener_images_on_port(LOCAL_TESTER_AGENT_PORT)
    foreign = sorted({name for name in images if not _is_mt5_image(name)})
    if not foreign:
        return
    listed = ", ".join(foreign)
    raise RuntimeError(
        f"localhost:{LOCAL_TESTER_AGENT_PORT} is in use by {listed}. "
        "MT5 local tester agents bind that port; a foreign listener causes "
        "'tester agent authorization error' and empty stub reports. "
        "Stop it (often `pnpm dev` / Next.js) and retry."
    )


def _wait_until_image_exits(image_name: str, *, timeout_seconds: float) -> None:
    deadline = time.time() + max(0.0, timeout_seconds)
    while time.time() < deadline:
        if not _image_running(image_name):
            return
        time.sleep(_TERMINAL_EXIT_POLL_SEC)


def mt5_tester_images_running() -> list[str]:
    """Return canonical MT5 image names that still have live processes."""
    running: list[str] = []
    for image in (_TERMINAL_IMAGE, _TESTER_AGENT_IMAGE):
        if _image_running(image):
            running.append(image)
    return running


def force_kill_terminal64() -> None:
    """Force-kill terminal64 and leftover local tester agents.

    Local agents listen on 127.0.0.1:3000+. Stop/timeout recovery must free
    that port so the next tester launch (or ``pnpm dev``) can bind it.

    Does not shut down ``wineserver`` — that belongs on the dashboard Stop
    path only, so mid-batch job recovery can keep the Wine prefix warm.
    """
    # Terminal first so it cannot respawn agents; then leftover testers.
    _taskkill_image(_TERMINAL_IMAGE)
    _taskkill_image(_TESTER_AGENT_IMAGE)
    free_local_tester_ports()


def _kill_orphan_tester_agents() -> None:
    """Kill metatester64.exe left behind after the terminal already exited."""
    if not _image_running(_TESTER_AGENT_IMAGE):
        free_local_tester_ports()
        return
    _taskkill_image(_TESTER_AGENT_IMAGE)
    _wait_until_image_exits(_TESTER_AGENT_IMAGE, timeout_seconds=10.0)
    if _image_running(_TESTER_AGENT_IMAGE):
        raise RuntimeError(
            f"{_TESTER_AGENT_IMAGE} is still running after taskkill; "
            "cannot start a new Strategy Tester session. "
            "Run: python mt5_stop.py"
        )
    free_local_tester_ports()


def wait_for_terminal_exit(
    *,
    timeout_seconds: float = _TERMINAL_EXIT_WAIT_SEC,
    force_kill: bool = False,
) -> None:
    """Block until terminal64.exe exits.

    ``force_kill=True`` also reaps leftover ``metatester64.exe`` so port 3000
    is free. Default is wait-only for the terminal (agents can outlive it).
    """
    deadline = time.time() + max(0.0, timeout_seconds)
    while time.time() < deadline:
        if not _terminal_process_running():
            break
        time.sleep(_TERMINAL_EXIT_POLL_SEC)
    if _terminal_process_running():
        if not force_kill:
            return
        force_kill_terminal64()
        settle_deadline = time.time() + 10.0
        while time.time() < settle_deadline and _tester_stack_running():
            time.sleep(_TERMINAL_EXIT_POLL_SEC)
        return
    if force_kill:
        _kill_orphan_tester_agents()


def stop_managed_terminal() -> None:
    """Terminate only the terminal process started by ``start_terminal``."""
    global _managed_terminal
    proc = _managed_terminal
    _managed_terminal = None
    if proc is None:
        return
    if proc.poll() is not None:
        return
    proc.kill()
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        pass


def stop_running_terminal() -> None:
    """Stop the managed tester terminal; force-kill leftovers from that session."""
    stop_managed_terminal()
    wait_for_terminal_exit(timeout_seconds=15.0, force_kill=True)


def ensure_terminal_available() -> None:
    """Ensure no unmanaged terminal64.exe blocks Strategy Tester /config launches.

    Never force-kills foreign terminals — raise so the operator closes them
    (or runs ``python mt5_stop.py``). Orphan tester agents are reaped, then
    foreign listeners on localhost:3000 (e.g. Next.js / ``pnpm dev``) are
    killed by PID so MT5 local agents can bind; assert remains as a safety net.
    """
    stop_managed_terminal()
    if _terminal_process_running():
        raise RuntimeError(
            "terminal64.exe is already running; close it before launching Strategy Tester "
            "(MT5 ignores [Tester] config while another instance is open). "
            "Run: python mt5_stop.py"
        )
    _kill_orphan_tester_agents()
    if reap_foreign_listeners_on_local_tester_port():
        time.sleep(_AGENT_PORT_SETTLE_SEC)
    assert_local_tester_port_free()


def _maximize_and_focus_windows_for_pid(
    pid: int,
    *,
    attempts: int = 30,
    delay_sec: float = 0.1,
) -> None:
    """Maximize and focus visible windows owned by ``pid`` (no-op off Windows)."""
    if sys.platform != "win32" or pid <= 0:
        return
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32

    for _ in range(max(1, attempts)):
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum(hwnd: int, _lparam: int) -> bool:
            proc_id = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
            if proc_id.value == pid and user32.IsWindowVisible(hwnd):
                found.append(hwnd)
                user32.ShowWindow(hwnd, SW_SHOWMAXIMIZED)
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            return True

        user32.EnumWindows(_enum, 0)
        if found:
            return
        time.sleep(delay_sec)


def ensure_portable_flag(cmd: list[str]) -> list[str]:
    """Ensure ``/portable`` is present once (required under Wine for [Tester] ini)."""
    if any(arg.lower() == "/portable" for arg in cmd):
        return list(cmd)
    # Insert after the executable so Wine/MT5 sees it before /config.
    if not cmd:
        return ["/portable"]
    return [cmd[0], "/portable", *cmd[1:]]


def start_terminal(
    cmd: list[str],
    *,
    cwd: str | Path,
) -> subprocess.Popen[Any]:
    """Launch terminal64 maximized and focused after ensuring no unmanaged instance.

    On Linux, wraps the command with ``wine``, translates ``/config:`` paths to
    Wine ``Z:\\…`` form, and adds ``/portable`` so MT5 honors the ``[Tester]``
    section. Window focus is skipped (Xvfb has no operator desktop).
    """
    global _managed_terminal
    ensure_terminal_available()
    launch_cmd = list(cmd)
    if not _is_windows():
        launch_cmd = wrap_wine_cmd(ensure_portable_flag(launch_cmd))
    popen_kwargs: dict[str, Any] = {"cwd": str(cwd)}
    if _is_windows():
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = SW_SHOWMAXIMIZED
        popen_kwargs["startupinfo"] = startupinfo
    proc = subprocess.Popen(launch_cmd, **popen_kwargs)
    _managed_terminal = proc
    if _is_windows():
        _maximize_and_focus_windows_for_pid(proc.pid)
    return proc


def resolve_report_path(report_base: Path) -> Path:
    """Return the newest report artifact for ``report_base`` (prefer HTML over XML)."""
    candidates: list[Path] = []
    for suffix in REPORT_SUFFIXES:
        candidate = Path(str(report_base) + suffix)
        if candidate.is_file():
            candidates.append(candidate)
    # MT5 sometimes writes Report= path with no .htm/.html/.xml suffix.
    if report_base.is_file():
        candidates.append(report_base)
    if not candidates:
        tried = ", ".join(
            [str(report_base) + suffix for suffix in REPORT_SUFFIXES] + [str(report_base)]
        )
        raise FileNotFoundError(f"Backtest report not generated (tried: {tried})")

    def _rank(path: Path) -> tuple[int, int]:
        # Newest mtime first; on ties prefer .htm/.html over .xml.
        suffix = path.suffix.lower()
        html_pref = 0 if suffix in {".htm", ".html"} else (1 if suffix == ".xml" else 2)
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        return (-mtime_ns, html_pref)

    return sorted(candidates, key=_rank)[0]


def clear_report_artifacts(report_base: Path) -> None:
    """Remove prior report files so ReplaceReport cannot leave a stale DD=0 read."""
    for suffix in REPORT_SUFFIXES:
        path = Path(str(report_base) + suffix)
        if path.is_file():
            path.unlink()
    if report_base.is_file():
        report_base.unlink()


def _relpath_under_data(report_base: Path, data_dir: Path) -> str:
    return os.path.relpath(report_base, data_dir).replace("/", "\\")


def build_tester_report_target(
    *,
    data_dir: Path,
    work_dir: Path,
    stem: str,
    prefer_short_path: bool = False,
) -> tuple[Path, str]:
    """Return (report_base, Report= relpath) within MT5's Report= length limit.

    When ``prefer_short_path`` is True (validation backtests), write under
    ``data_dir/te_bt`` so Report= stays short and inside the MT5 data tree —
    long ``..\\..\\Projects\\...`` paths often yield empty stub reports when
    the terminal is under load or hung.
    """
    reports_dir = work_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_base = reports_dir / stem
    try:
        rel = _relpath_under_data(report_base, data_dir)
    except ValueError:
        prefer_short_path = True
        rel = ""

    if prefer_short_path or ".." in Path(rel).parts or len(rel) > MT5_REPORT_PATH_MAX_LEN:
        short_dir = data_dir / "te_bt"
        short_dir.mkdir(parents=True, exist_ok=True)
        report_base = short_dir / stem
        rel = _relpath_under_data(report_base, data_dir)
        if len(rel) > MT5_REPORT_PATH_MAX_LEN:
            compact = hashlib.sha1(stem.encode("utf-8")).hexdigest()[:20]
            report_base = short_dir / compact
            rel = _relpath_under_data(report_base, data_dir)
        if len(rel) > MT5_REPORT_PATH_MAX_LEN:
            raise ValueError(
                f"MT5 Report path still too long ({len(rel)} > {MT5_REPORT_PATH_MAX_LEN}): {rel}"
            )
        return report_base, rel

    if len(rel) <= MT5_REPORT_PATH_MAX_LEN:
        return report_base, rel

    short_dir = data_dir / "te_bt"
    short_dir.mkdir(parents=True, exist_ok=True)
    report_base = short_dir / stem
    rel = _relpath_under_data(report_base, data_dir)
    if len(rel) > MT5_REPORT_PATH_MAX_LEN:
        compact = hashlib.sha1(stem.encode("utf-8")).hexdigest()[:20]
        report_base = short_dir / compact
        rel = _relpath_under_data(report_base, data_dir)
    if len(rel) > MT5_REPORT_PATH_MAX_LEN:
        raise ValueError(
            f"MT5 Report path still too long ({len(rel)} > {MT5_REPORT_PATH_MAX_LEN}): {rel}"
        )
    return report_base, rel
