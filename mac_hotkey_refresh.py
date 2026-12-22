#!/usr/bin/env python3
"""mac-hotkey-refresh: Safely refresh Raycast & macOS menu bar apps on an idle schedule via launchd."""

from __future__ import annotations

import argparse
import json
import os
import platform
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Sequence

__version__ = "0.3.0"

DEFAULT_LABEL = "io.github.zhangs-11.mac-hotkey-refresh"
DEFAULT_MIN_IDLE_SECONDS = 300
DEFAULT_QUIT_TIMEOUT = 8.0
DEFAULT_BROWSER_QUIT_TIMEOUT = 15.0
DEFAULT_LAUNCH_WAIT = 5.0
DEFAULT_UNLOCK_VERIFY_WAIT = 6.0
DEFAULT_WEEKDAY = 0  # Sunday (launchd: 0 or 7 = Sunday, 1 = Monday .. 6 = Saturday)
DEFAULT_HOUR = 4
DEFAULT_MINUTE = 0
WEEKDAY_NAMES = {
    0: "Sunday",
    1: "Monday",
    2: "Tuesday",
    3: "Wednesday",
    4: "Thursday",
    5: "Friday",
    6: "Saturday",
}
LAUNCHD_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


@dataclass(frozen=True)
class AppTarget:
    query: str
    name: str
    bundle_id: str
    app_path: Path
    executable_path: Path

    def to_dict(self) -> dict[str, str]:
        return {
            "query": self.query,
            "name": self.name,
            "bundle_id": self.bundle_id,
            "app_path": str(self.app_path),
            "executable_path": str(self.executable_path),
        }


def default_launch_agents_dir() -> Path:
    return Path.home() / "Library/LaunchAgents"


def default_runtime_dir() -> Path:
    return Path.home() / ".local/share/mac-hotkey-refresh"


def default_log_dir() -> Path:
    return Path.home() / "Library/Logs/mac-hotkey-refresh"


def validate_label(label: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,127}", label):
        raise ValueError(f"Invalid launchd label: {label!r}")
    return label


def validate_app_query(query: str) -> str:
    cleaned = query.strip()
    if not cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"Invalid application specifier: {query!r}")
    return cleaned


def parse_secure_input_pids(ioreg_output: str) -> list[int]:
    """Parse active kCGSSessionSecureInputPID values from ioreg output."""
    pids: set[int] = set()
    for match in re.finditer(r'"kCGSSessionSecureInputPID"\s*=\s*(\d+)', ioreg_output):
        pid = int(match.group(1))
        if pid > 0:
            pids.add(pid)
    return sorted(pids)


def get_secure_input_owners() -> list[dict[str, object]]:
    """Return processes currently holding macOS Secure Event Input (which blocks all global hotkeys)."""
    if platform.system() != "Darwin" or not shutil.which("ioreg"):
        return []
    try:
        proc = subprocess.run(
            ["ioreg", "-n", "Root", "-d", "1", "-w", "0"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return []
    if proc.returncode != 0:
        return []

    owners: list[dict[str, object]] = []
    for pid in parse_secure_input_pids(proc.stdout):
        comm = ""
        try:
            ps_proc = subprocess.run(
                ["ps", "-o", "comm=", "-p", str(pid)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
                check=False,
            )
            if ps_proc.returncode == 0:
                comm = ps_proc.stdout.strip()
        except (subprocess.SubprocessError, OSError):
            pass
        name = Path(comm).name if comm else f"PID {pid}"
        owners.append({"pid": pid, "name": name, "command": comm})
    return owners


def parse_hid_idle_seconds(ioreg_output: str) -> float | None:
    """Parse HIDIdleTime (nanoseconds) from `ioreg -c IOHIDSystem` output."""
    match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', ioreg_output)
    if not match:
        return None
    nanos = int(match.group(1))
    return max(0.0, nanos / 1_000_000_000.0)


def get_system_idle_seconds() -> float | None:
    if platform.system() != "Darwin" or not shutil.which("ioreg"):
        return None
    try:
        proc = subprocess.run(
            ["ioreg", "-c", "IOHIDSystem"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if proc.returncode != 0:
        return None
    return parse_hid_idle_seconds(proc.stdout)


def parse_ps_executables(ps_output: str) -> list[tuple[int, str]]:
    """Parse `ps -axo pid=,comm=` lines into (pid, executable_path) tuples."""
    entries: list[tuple[int, str]] = []
    for line in ps_output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        entries.append((int(parts[0]), parts[1].strip()))
    return entries


def find_running_pids(executable_path: Path) -> list[int]:
    try:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,comm="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=True,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"Failed to inspect running processes via ps: {exc}") from exc

    target_raw = str(executable_path)
    target_resolved = str(executable_path.resolve())
    pids: list[int] = []
    for pid, comm in parse_ps_executables(proc.stdout):
        if comm == target_raw or comm == target_resolved:
            pids.append(pid)
    return sorted(set(pids))


def load_app_bundle(app_path: Path, query: str) -> AppTarget:
    info_plist = app_path / "Contents/Info.plist"
    if not info_plist.is_file():
        raise ValueError(f"Not a valid macOS app bundle (missing Contents/Info.plist): {app_path}")
    try:
        with info_plist.open("rb") as fh:
            info = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        raise ValueError(f"Cannot read Info.plist for {app_path}: {exc}") from exc

    bundle_id = str(info.get("CFBundleIdentifier") or "").strip()
    executable_name = str(info.get("CFBundleExecutable") or "").strip()
    display_name = str(
        info.get("CFBundleDisplayName")
        or info.get("CFBundleName")
        or app_path.stem
    ).strip()

    if not bundle_id or not executable_name:
        raise ValueError(f"App bundle missing CFBundleIdentifier or CFBundleExecutable: {app_path}")

    executable_path = app_path / "Contents/MacOS" / executable_name
    if not executable_path.is_file():
        raise ValueError(f"App bundle executable not found: {executable_path}")

    return AppTarget(
        query=query,
        name=display_name,
        bundle_id=bundle_id,
        app_path=app_path.resolve(),
        executable_path=executable_path.resolve(),
    )


def default_app_search_dirs() -> list[Path]:
    return [
        Path("/Applications"),
        Path.home() / "Applications",
        Path("/Applications/Setapp"),
        Path("/System/Applications"),
    ]


def select_launchd_python(current_executable: str | None = None) -> str:
    """Prefer stable unversioned Homebrew python3 symlinks so minor upgrades do not break launchd."""
    exe = current_executable or sys.executable
    if exe.startswith(("/opt/homebrew/opt/python@", "/opt/homebrew/Cellar/python@")):
        stable = Path("/opt/homebrew/bin/python3")
        if stable.is_file() and os.access(stable, os.X_OK):
            return str(stable)
    if exe.startswith(("/usr/local/opt/python@", "/usr/local/Cellar/python@")):
        stable = Path("/usr/local/bin/python3")
        if stable.is_file() and os.access(stable, os.X_OK):
            return str(stable)
    return exe


def resolve_app(query: str, search_dirs: Sequence[Path] | None = None) -> AppTarget:
    """Resolve an app name (e.g. 'Raycast'), bundle ID, or explicit .app path."""
    cleaned = validate_app_query(query)
    dirs = list(search_dirs) if search_dirs is not None else default_app_search_dirs()

    # 1. Explicit path to .app bundle
    direct = Path(cleaned).expanduser()
    if direct.suffix == ".app" and direct.is_dir():
        return load_app_bundle(direct, cleaned)

    # 2. Standard macOS Application directories by name
    app_filename = cleaned if cleaned.endswith(".app") else f"{cleaned}.app"
    for directory in dirs:
        candidate = directory / app_filename
        if candidate.is_dir():
            return load_app_bundle(candidate, cleaned)

    # 3. Match by CFBundleIdentifier across search directories
    if "." in cleaned and "/" not in cleaned:
        for directory in dirs:
            if not directory.is_dir():
                continue
            for candidate in sorted(directory.glob("*.app")):
                info_plist = candidate / "Contents/Info.plist"
                if not info_plist.is_file():
                    continue
                try:
                    with info_plist.open("rb") as fh:
                        info = plistlib.load(fh)
                except (OSError, plistlib.InvalidFileException, ValueError):
                    continue
                if str(info.get("CFBundleIdentifier") or "").strip() == cleaned:
                    return load_app_bundle(candidate, cleaned)

    raise ValueError(
        f"Application not found: {cleaned!r}. Pass an installed app name (e.g. 'Raycast'), "
        "bundle ID (e.g. 'com.raycast.macos'), or full path to a .app bundle."
    )


def _send_quit_signal(target: AppTarget, pids: Sequence[int], quit_method: str) -> None:
    if quit_method == "applescript":
        subprocess.run(
            ["osascript", "-e", f'tell application id "{target.bundle_id}" to quit'],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def _launch_app_background(target: AppTarget) -> None:
    proc = subprocess.run(
        ["open", "-g", "-a", str(target.app_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Failed to relaunch {target.name}: {detail or f'exit {proc.returncode}'}")


def refresh_app(
    target: AppTarget,
    *,
    min_idle_seconds: int = DEFAULT_MIN_IDLE_SECONDS,
    force: bool = False,
    dry_run: bool = False,
    start_if_stopped: bool = False,
    quit_method: str = "sigterm",
    quit_timeout: float = DEFAULT_QUIT_TIMEOUT,
    launch_wait: float = DEFAULT_LAUNCH_WAIT,
    idle_seconds: float | None = None,
    find_pids_fn=find_running_pids,
    quit_fn=_send_quit_signal,
    launch_fn=_launch_app_background,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
) -> dict[str, object]:
    """Refresh a single macOS menu bar / hotkey app safely."""
    old_pids = list(find_pids_fn(target.executable_path))
    base_result: dict[str, object] = {
        "app": target.name,
        "bundle_id": target.bundle_id,
        "app_path": str(target.app_path),
        "old_pids": old_pids,
        "new_pids": [],
        "idle_seconds": round(idle_seconds, 1) if idle_seconds is not None else None,
        "dry_run": dry_run,
    }

    if not old_pids and not start_if_stopped:
        return {
            **base_result,
            "action": "skipped",
            "reason": "not_running",
            "message": f"{target.name} is not running; skipped.",
        }

    if not force and min_idle_seconds > 0:
        if idle_seconds is None:
            return {
                **base_result,
                "action": "skipped",
                "reason": "idle_unknown",
                "message": f"Cannot read macOS HIDIdleTime; skipped {target.name} (pass --force to override).",
            }
        if idle_seconds < min_idle_seconds:
            return {
                **base_result,
                "action": "skipped",
                "reason": "user_active",
                "message": (
                    f"User active (idle {idle_seconds:.0f}s < {min_idle_seconds}s); "
                    f"skipped {target.name} to avoid interrupting work."
                ),
            }

    if dry_run:
        verb = "restart" if old_pids else "start"
        return {
            **base_result,
            "action": f"would_{verb}",
            "reason": "dry_run",
            "message": f"[dry-run] Would {verb} {target.name} (PIDs: {old_pids or 'none'}).",
        }

    if old_pids:
        quit_fn(target, old_pids, quit_method)
        deadline = monotonic_fn() + quit_timeout
        remaining = list(find_pids_fn(target.executable_path))
        while remaining and monotonic_fn() < deadline:
            sleep_fn(0.25)
            remaining = list(find_pids_fn(target.executable_path))
        if remaining:
            return {
                **base_result,
                "action": "failed",
                "reason": "quit_timeout",
                "remaining_pids": remaining,
                "message": (
                    f"{target.name} did not exit within {quit_timeout:.0f}s "
                    f"(remaining PIDs: {remaining}); aborted relaunch to avoid duplicate instances."
                ),
            }
        sleep_fn(0.5)

    launch_fn(target)
    launch_deadline = monotonic_fn() + launch_wait
    new_pids = list(find_pids_fn(target.executable_path))
    while not new_pids and monotonic_fn() < launch_deadline:
        sleep_fn(0.25)
        new_pids = list(find_pids_fn(target.executable_path))

    if not new_pids:
        return {
            **base_result,
            "action": "failed",
            "reason": "launch_not_verified",
            "message": f"Triggered launch for {target.name}, but no new process appeared within {launch_wait:.0f}s.",
        }

    verb = "restarted" if old_pids else "started"
    return {
        **base_result,
        "action": verb,
        "reason": "ok",
        "new_pids": new_pids,
        "message": f"Successfully {verb} {target.name} (old PIDs: {old_pids} -> new PIDs: {new_pids}).",
    }


def build_launchd_plist(
    *,
    label: str,
    python_executable: str,
    script_path: Path,
    apps: Sequence[str],
    min_idle_seconds: int,
    weekday: int | None = DEFAULT_WEEKDAY,
    hour: int = DEFAULT_HOUR,
    minute: int = DEFAULT_MINUTE,
    interval_hours: int | None = None,
    log_dir: Path,
    quit_method: str = "sigterm",
) -> dict[str, object]:
    validate_label(label)
    if not apps:
        raise ValueError("At least one --app must be specified.")
    if min_idle_seconds < 0:
        raise ValueError("--min-idle must be non-negative.")

    program_args = [
        str(python_executable),
        str(script_path),
        "run",
        "--min-idle",
        str(min_idle_seconds),
        "--quit-method",
        quit_method,
    ]
    for app in apps:
        program_args.extend(["--app", validate_app_query(app)])

    plist: dict[str, object] = {
        "Label": label,
        "ProgramArguments": program_args,
        "EnvironmentVariables": {
            "PATH": LAUNCHD_PATH,
        },
        "StandardOutPath": str(log_dir / "refresh.log"),
        "StandardErrorPath": str(log_dir / "refresh.err.log"),
        "ProcessType": "Background",
        "RunAtLoad": False,
    }

    if interval_hours is not None:
        if interval_hours < 1:
            raise ValueError("--interval-hours must be >= 1.")
        plist["StartInterval"] = int(interval_hours * 3600)
    else:
        if not (0 <= hour <= 23) or not (0 <= minute <= 59):
            raise ValueError("--hour must be 0..23 and --minute must be 0..59.")
        cal: dict[str, int] = {"Hour": hour, "Minute": minute}
        if weekday is not None:
            if not (0 <= weekday <= 7):
                raise ValueError("--weekday must be 0..7 (0 or 7 = Sunday, 1 = Monday .. 6 = Saturday).")
            cal["Weekday"] = 0 if weekday == 7 else weekday
        plist["StartCalendarInterval"] = cal

    return plist


def _write_atomic(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fh:
            tmp_name = fh.name
            fh.write(data)
            fh.flush()
            os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _launchctl_domain() -> str:
    return f"gui/{os.getuid()}"


def install_agent(
    *,
    apps: Sequence[str],
    label: str = DEFAULT_LABEL,
    weekday: int | None = DEFAULT_WEEKDAY,
    hour: int = DEFAULT_HOUR,
    minute: int = DEFAULT_MINUTE,
    interval_hours: int | None = None,
    min_idle_seconds: int = DEFAULT_MIN_IDLE_SECONDS,
    quit_method: str = "sigterm",
    launch_agents_dir: Path | None = None,
    runtime_dir: Path | None = None,
    log_dir: Path | None = None,
    register_launchd: bool = True,
    search_dirs: Sequence[Path] | None = None,
) -> dict[str, object]:
    validate_label(label)
    resolved_targets = [resolve_app(app, search_dirs=search_dirs) for app in apps]
    # Store resolved app paths so launchd works reliably even for ~/Applications apps
    stored_apps = [str(t.app_path) for t in resolved_targets]

    agents_dir = launch_agents_dir or default_launch_agents_dir()
    rt_dir = runtime_dir or default_runtime_dir()
    lg_dir = log_dir or default_log_dir()

    rt_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    # Copy self-contained script so moving/deleting the source repo never breaks launchd
    installed_script = rt_dir / "mac_hotkey_refresh.py"
    source_bytes = Path(__file__).read_bytes()
    _write_atomic(installed_script, source_bytes, mode=0o700)

    plist_data = build_launchd_plist(
        label=label,
        python_executable=select_launchd_python(sys.executable),
        script_path=installed_script,
        apps=stored_apps,
        min_idle_seconds=min_idle_seconds,
        weekday=weekday,
        hour=hour,
        minute=minute,
        interval_hours=interval_hours,
        log_dir=lg_dir,
        quit_method=quit_method,
    )
    plist_path = agents_dir / f"{label}.plist"
    _write_atomic(plist_path, plistlib.dumps(plist_data, sort_keys=True), mode=0o644)

    if shutil.which("plutil"):
        lint = subprocess.run(
            ["plutil", "-lint", str(plist_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if lint.returncode != 0:
            raise RuntimeError(f"plutil rejected generated plist: {lint.stderr or lint.stdout}")

    loaded = False
    if register_launchd:
        if platform.system() != "Darwin" or not shutil.which("launchctl"):
            raise RuntimeError("launchctl is only available on macOS (use --no-launchctl for dry generation).")
        domain = _launchctl_domain()
        # Bootout any previous registration cleanly (ignore if not currently loaded)
        subprocess.run(
            ["launchctl", "bootout", f"{domain}/{label}"],
            capture_output=True,
            text=True,
            check=False,
        )
        boot = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if boot.returncode != 0:
            detail = (boot.stderr or boot.stdout or "").strip()
            raise RuntimeError(f"launchctl bootstrap failed: {detail or f'exit {boot.returncode}'}")

        verify = subprocess.run(
            ["launchctl", "print", f"{domain}/{label}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if verify.returncode != 0:
            raise RuntimeError(f"LaunchAgent did not appear in launchctl print {domain}/{label}")
        loaded = True

    return {
        "label": label,
        "plist_path": str(plist_path),
        "script_path": str(installed_script),
        "log_dir": str(lg_dir),
        "loaded": loaded,
        "schedule": _describe_schedule(plist_data),
        "min_idle_seconds": min_idle_seconds,
        "apps": [t.to_dict() for t in resolved_targets],
    }


def uninstall_agent(
    *,
    label: str = DEFAULT_LABEL,
    launch_agents_dir: Path | None = None,
    runtime_dir: Path | None = None,
    log_dir: Path | None = None,
    remove_logs: bool = False,
    unregister_launchd: bool = True,
) -> dict[str, object]:
    validate_label(label)
    agents_dir = launch_agents_dir or default_launch_agents_dir()
    rt_dir = runtime_dir or default_runtime_dir()
    lg_dir = log_dir or default_log_dir()
    plist_path = agents_dir / f"{label}.plist"

    unloaded = False
    if unregister_launchd and platform.system() == "Darwin" and shutil.which("launchctl"):
        domain = _launchctl_domain()
        res = subprocess.run(
            ["launchctl", "bootout", f"{domain}/{label}"],
            capture_output=True,
            text=True,
            check=False,
        )
        unloaded = (res.returncode == 0)

    removed: list[str] = []
    if plist_path.is_file() or plist_path.is_symlink():
        plist_path.unlink()
        removed.append(str(plist_path))
    script_path = rt_dir / "mac_hotkey_refresh.py"
    if script_path.is_file() or script_path.is_symlink():
        script_path.unlink()
        removed.append(str(script_path))
    if rt_dir.is_dir():
        try:
            rt_dir.rmdir()
        except OSError:
            pass
    if remove_logs and lg_dir.is_dir():
        shutil.rmtree(lg_dir)
        removed.append(str(lg_dir))

    return {
        "label": label,
        "unloaded": unloaded,
        "removed": removed,
    }


def _describe_schedule(plist_data: dict[str, object]) -> str:
    if "StartInterval" in plist_data:
        secs = int(plist_data["StartInterval"])  # type: ignore[arg-type]
        if secs % 3600 == 0:
            return f"Every {secs // 3600} hour(s)"
        return f"Every {secs} second(s)"
    cal = plist_data.get("StartCalendarInterval")
    if isinstance(cal, dict):
        hour = int(cal.get("Hour", 0))
        minute = int(cal.get("Minute", 0))
        if "Weekday" in cal:
            day = WEEKDAY_NAMES.get(int(cal["Weekday"]), f"Weekday {cal['Weekday']}")
            return f"Every {day} at {hour:02d}:{minute:02d}"
        return f"Daily at {hour:02d}:{minute:02d}"
    return "Custom"


def _extract_apps_from_plist(plist_data: dict[str, object]) -> list[str]:
    args = plist_data.get("ProgramArguments")
    if not isinstance(args, list):
        return []
    apps: list[str] = []
    idx = 0
    while idx < len(args):
        if args[idx] == "--app" and idx + 1 < len(args):
            apps.append(str(args[idx + 1]))
            idx += 2
        else:
            idx += 1
    return apps


def inspect_status(
    *,
    label: str = DEFAULT_LABEL,
    launch_agents_dir: Path | None = None,
    log_dir: Path | None = None,
    check_launchd: bool = True,
) -> dict[str, object]:
    validate_label(label)
    agents_dir = launch_agents_dir or default_launch_agents_dir()
    lg_dir = log_dir or default_log_dir()
    plist_path = agents_dir / f"{label}.plist"
    installed = plist_path.is_file()

    schedule = None
    configured_apps: list[dict[str, object]] = []
    if installed:
        with plist_path.open("rb") as fh:
            plist_data = plistlib.load(fh)
        schedule = _describe_schedule(plist_data)
        for query in _extract_apps_from_plist(plist_data):
            try:
                target = resolve_app(query)
                pids = find_running_pids(target.executable_path)
                configured_apps.append(
                    {
                        "name": target.name,
                        "bundle_id": target.bundle_id,
                        "app_path": str(target.app_path),
                        "running": bool(pids),
                        "pids": pids,
                    }
                )
            except (ValueError, RuntimeError) as exc:
                configured_apps.append({"query": query, "error": str(exc)})

    loaded = False
    if check_launchd and platform.system() == "Darwin" and shutil.which("launchctl"):
        domain = _launchctl_domain()
        res = subprocess.run(
            ["launchctl", "print", f"{domain}/{label}"],
            capture_output=True,
            text=True,
            check=False,
        )
        loaded = (res.returncode == 0)

    log_file = lg_dir / "refresh.log"
    recent_logs: list[str] = []
    if log_file.is_file():
        recent_logs = log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]

    idle = get_system_idle_seconds()
    secure_owners = get_secure_input_owners()
    return {
        "label": label,
        "installed": installed,
        "loaded": loaded,
        "plist_path": str(plist_path),
        "schedule": schedule,
        "idle_seconds": round(idle, 1) if idle is not None else None,
        "secure_input_active": bool(secure_owners),
        "secure_input_owners": secure_owners,
        "apps": configured_apps,
        "log_file": str(log_file),
        "recent_logs": recent_logs,
    }


CHROMIUM_BROWSERS: tuple[tuple[str, str, bool], ...] = (
    ("google chrome canary", "chrome://restart", True),
    ("google chrome beta", "chrome://restart", True),
    ("google chrome dev", "chrome://restart", True),
    ("google chrome", "chrome://restart", True),
    ("chromium", "chrome://restart", True),
    ("brave browser", "brave://restart", True),
    ("microsoft edge", "edge://restart", True),
    ("vivaldi", "vivaldi://restart", True),
    ("opera", "opera://restart", False),
)
MANUAL_BROWSERS: tuple[str, ...] = ("safari", "firefox", "arc", "zen browser", "zen")
TERMINAL_APPS: tuple[str, ...] = (
    "terminal",
    "iterm",
    "iterm2",
    "warp",
    "kitty",
    "ghostty",
    "wezterm",
    "alacritty",
    "hyper",
    "tabby",
)
SYSTEM_SECURE_APPS: tuple[str, ...] = ("loginwindow", "securityagent", "screensaverengine")


def extract_app_bundle_path(command: str) -> Path | None:
    """Extract the enclosing .app bundle path from a macOS executable command path."""
    if not command:
        return None
    path = Path(command)
    for candidate in (path, *path.parents):
        if candidate.suffix == ".app":
            return candidate
    return None


def classify_secure_input_owner(name: str, command: str = "") -> dict[str, object]:
    """Classify a process holding macOS SecureInput to determine safe recovery options."""
    bundle_path = extract_app_bundle_path(command)
    display_name = bundle_path.stem if bundle_path is not None else name
    lowered = f"{display_name} {name}".lower()

    for browser_key, restart_url, supports_incognito in CHROMIUM_BROWSERS:
        if browser_key in lowered:
            return {
                "category": "chromium",
                "display_name": display_name,
                "bundle_path": str(bundle_path) if bundle_path else None,
                "restart_url": restart_url,
                "supports_restore_last_session": True,
                "supports_incognito_check": supports_incognito,
            }

    for browser_key in MANUAL_BROWSERS:
        if browser_key in lowered:
            return {
                "category": "browser_manual",
                "display_name": display_name,
                "bundle_path": str(bundle_path) if bundle_path else None,
                "restart_url": None,
                "supports_restore_last_session": False,
                "supports_incognito_check": False,
            }

    for term_key in TERMINAL_APPS:
        if term_key in lowered:
            return {
                "category": "terminal",
                "display_name": display_name,
                "bundle_path": str(bundle_path) if bundle_path else None,
                "restart_url": None,
                "supports_restore_last_session": False,
                "supports_incognito_check": False,
            }

    for sys_key in SYSTEM_SECURE_APPS:
        if sys_key in lowered:
            return {
                "category": "system",
                "display_name": display_name,
                "bundle_path": str(bundle_path) if bundle_path else None,
                "restart_url": None,
                "supports_restore_last_session": False,
                "supports_incognito_check": False,
            }

    return {
        "category": "app",
        "display_name": display_name,
        "bundle_path": str(bundle_path) if bundle_path else None,
        "restart_url": None,
        "supports_restore_last_session": False,
        "supports_incognito_check": False,
    }


def _escape_applescript_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _probe_chromium_incognito(app_name: str) -> tuple[bool | None, str | None]:
    """Check via AppleScript whether a Chromium browser has any Incognito windows open."""
    if platform.system() != "Darwin" or not shutil.which("osascript"):
        return None, "osascript is unavailable"
    escaped = _escape_applescript_string(app_name)
    script = f'tell application "{escaped}" to get mode of every window'
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return None, str(exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return None, detail
    modes = [item.strip().lower() for item in proc.stdout.split(",") if item.strip()]
    return ("incognito" in modes), None


def _quit_app_applescript(app_name: str) -> tuple[bool, str]:
    if platform.system() != "Darwin" or not shutil.which("osascript"):
        return False, "osascript is unavailable"
    escaped = _escape_applescript_string(app_name)
    try:
        proc = subprocess.run(
            ["osascript", "-e", f'tell application "{escaped}" to quit'],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return False, str(exc)
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
    return True, ""


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _relaunch_app(app_ref: str, *, extra_args: Sequence[str] = (), background: bool = True) -> None:
    cmd = ["open"]
    if background:
        cmd.append("-g")
    cmd.extend(["-a", app_ref])
    if extra_args:
        cmd.append("--args")
        cmd.extend(extra_args)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Failed to relaunch {app_ref}: {detail or f'exit {proc.returncode}'}")


def secure_input_fix_hint(name: str, pid: int, command: str = "") -> str:
    """Return tailored, non-destructive recovery advice for the app holding macOS SecureInput."""
    meta = classify_secure_input_owner(name, command)
    category = str(meta["category"])
    display_name = str(meta["display_name"])

    if category == "chromium":
        restart_url = str(meta["restart_url"] or "chrome://restart")
        return (
            f"macOS SecureInput is LOCKED by {display_name} (PID {pid}) — a known Chromium/macOS leak "
            "after password fields or autofill. All global hotkeys (Raycast, Alfred, CGEventTap) "
            f"are blocked until {display_name} releases it. Run `mac-hotkey-refresh unlock` for a "
            f"safe tab-preserving restart, or open a new tab and visit `{restart_url}`."
        )
    if category == "browser_manual":
        if "safari" in display_name.lower():
            return (
                f"macOS SecureInput is LOCKED by {display_name} (PID {pid}). "
                "Quit Safari cleanly (Cmd+Q) and reopen it (use History -> Reopen All Windows from Last Session "
                "if tabs do not restore automatically)."
            )
        return (
            f"macOS SecureInput is LOCKED by {display_name} (PID {pid}). "
            "Switch away from any password field, or quit and reopen the browser cleanly "
            "(ensure session/tab restore is enabled first)."
        )
    if category == "terminal":
        return (
            f"macOS SecureInput is LOCKED by {display_name} (PID {pid}). "
            "Disable 'Secure Keyboard Entry' in the app's menu bar (or close the active sudo/ssh password prompt) "
            "to restore global hotkeys without killing terminal sessions."
        )
    if category == "system":
        return (
            f"macOS SecureInput is LOCKED by {display_name} (PID {pid}). "
            "Briefly lock the screen (Control+Command+Q) and unlock it again to clear the lock."
        )
    return (
        f"macOS SecureInput is LOCKED by {display_name} (PID {pid}). "
        "While SecureInput is active, macOS blocks ALL global hotkeys and CGEventTap listeners. "
        f"Switch out of any password field in {display_name}, or run `mac-hotkey-refresh unlock --restart-app` "
        "to gracefully restart it."
    )


def unlock_secure_input(
    *,
    dry_run: bool = False,
    allow_incognito: bool = False,
    restart_app: bool = False,
    quit_timeout: float = DEFAULT_BROWSER_QUIT_TIMEOUT,
    verify_wait: float = DEFAULT_UNLOCK_VERIFY_WAIT,
    owners_fn=get_secure_input_owners,
    probe_incognito_fn=_probe_chromium_incognito,
    quit_applescript_fn=_quit_app_applescript,
    quit_sigterm_fn=lambda pid: os.kill(pid, signal.SIGTERM),
    pid_alive_fn=_pid_is_alive,
    relaunch_fn=_relaunch_app,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
) -> dict[str, object]:
    """Safely release a stuck macOS SecureInput lock according to the owning app category."""
    owners = list(owners_fn())
    if not owners:
        return {
            "status": "already_clear",
            "unlocked": True,
            "dry_run": dry_run,
            "owners": [],
            "results": [],
            "message": "macOS SecureInput is already clear; no action needed.",
        }

    results: list[dict[str, object]] = []
    any_action_taken = False

    for owner in owners:
        pid = int(owner["pid"])  # type: ignore[arg-type]
        raw_name = str(owner["name"])
        command = str(owner.get("command") or "")
        meta = classify_secure_input_owner(raw_name, command)
        category = str(meta["category"])
        display_name = str(meta["display_name"])
        bundle_path = meta["bundle_path"]
        app_ref = str(bundle_path or display_name)
        hint = secure_input_fix_hint(raw_name, pid, command)

        if category in ("terminal", "system", "browser_manual"):
            reason = {
                "terminal": "unsafe_to_kill_terminal",
                "system": "system_lock_requires_screen_lock",
                "browser_manual": "manual_browser_restore_recommended",
            }[category]
            results.append(
                {
                    "pid": pid,
                    "app": display_name,
                    "category": category,
                    "action": "manual_required",
                    "reason": reason,
                    "message": hint,
                }
            )
            continue

        if category == "chromium":
            has_incognito: bool | None = None
            probe_err: str | None = None
            if meta["supports_incognito_check"]:
                has_incognito, probe_err = probe_incognito_fn(display_name)
                if has_incognito is True and not allow_incognito:
                    results.append(
                        {
                            "pid": pid,
                            "app": display_name,
                            "category": category,
                            "action": "blocked",
                            "reason": "incognito_windows_open",
                            "incognito_open": True,
                            "message": (
                                f"{display_name} (PID {pid}) has Incognito window(s) open. "
                                "Neither chrome://restart nor --restore-last-session restores Incognito tabs. "
                                "Close Incognito tabs manually first, or re-run with --allow-incognito."
                            ),
                        }
                    )
                    continue

            if dry_run:
                results.append(
                    {
                        "pid": pid,
                        "app": display_name,
                        "category": category,
                        "action": "would_restart_restore_session",
                        "reason": "dry_run",
                        "incognito_open": has_incognito,
                        "probe_warning": probe_err,
                        "message": (
                            f"[dry-run] Would gracefully quit {display_name} (PID {pid}) via AppleEvent "
                            "and relaunch with --restore-last-session (preserving normal tabs), "
                            "then verify SecureInput is clear."
                        ),
                    }
                )
                continue

            ok, err_detail = quit_applescript_fn(display_name)
            if not ok:
                restart_url = str(meta["restart_url"] or "chrome://restart")
                results.append(
                    {
                        "pid": pid,
                        "app": display_name,
                        "category": category,
                        "action": "manual_required",
                        "reason": "applescript_quit_failed",
                        "error": err_detail,
                        "message": (
                            f"Could not send graceful AppleEvent quit to {display_name} ({err_detail}). "
                            f"Refused to force-kill to protect open tabs. Open a new tab and visit `{restart_url}`, "
                            "or grant Automation permission in System Settings -> Privacy & Security -> Automation."
                        ),
                    }
                )
                continue

            deadline = monotonic_fn() + quit_timeout
            while pid_alive_fn(pid) and monotonic_fn() < deadline:
                sleep_fn(0.25)
            if pid_alive_fn(pid):
                results.append(
                    {
                        "pid": pid,
                        "app": display_name,
                        "category": category,
                        "action": "aborted",
                        "reason": "quit_timeout",
                        "message": (
                            f"{display_name} (PID {pid}) did not exit within {quit_timeout:.0f}s "
                            "(an unsaved-page prompt may be open). Aborted relaunch and refused to force-kill."
                        ),
                    }
                )
                continue

            sleep_fn(0.5)
            relaunch_fn(app_ref, extra_args=("--restore-last-session",), background=True)
            any_action_taken = True
            results.append(
                {
                    "pid": pid,
                    "app": display_name,
                    "category": category,
                    "action": "restarted_restore_session",
                    "reason": "ok",
                    "message": (
                        f"Gracefully restarted {display_name} (old PID {pid}) with --restore-last-session."
                    ),
                }
            )
            continue

        # Regular app (password managers, chat apps, etc.)
        if not restart_app:
            results.append(
                {
                    "pid": pid,
                    "app": display_name,
                    "category": category,
                    "action": "manual_required",
                    "reason": "restart_app_opt_in_required",
                    "message": hint,
                }
            )
            continue

        if dry_run:
            results.append(
                {
                    "pid": pid,
                    "app": display_name,
                    "category": category,
                    "action": "would_restart_app",
                    "reason": "dry_run",
                    "message": f"[dry-run] Would gracefully quit and relaunch {display_name} (PID {pid}).",
                }
            )
            continue

        ok, _ = quit_applescript_fn(display_name)
        if not ok:
            try:
                quit_sigterm_fn(pid)
            except ProcessLookupError:
                pass
        deadline = monotonic_fn() + quit_timeout
        while pid_alive_fn(pid) and monotonic_fn() < deadline:
            sleep_fn(0.25)
        if pid_alive_fn(pid):
            results.append(
                {
                    "pid": pid,
                    "app": display_name,
                    "category": category,
                    "action": "aborted",
                    "reason": "quit_timeout",
                    "message": (
                        f"{display_name} (PID {pid}) did not exit within {quit_timeout:.0f}s; aborted relaunch."
                    ),
                }
            )
            continue

        sleep_fn(0.5)
        relaunch_fn(app_ref, extra_args=(), background=True)
        any_action_taken = True
        results.append(
            {
                "pid": pid,
                "app": display_name,
                "category": category,
                "action": "restarted_app",
                "reason": "ok",
                "message": f"Gracefully restarted {display_name} (old PID {pid}).",
            }
        )

    if dry_run:
        return {
            "status": "dry_run",
            "unlocked": False,
            "dry_run": True,
            "owners": owners,
            "results": results,
            "message": "Dry-run complete; no processes were modified.",
        }

    remaining_owners = list(owners_fn())
    if any_action_taken and remaining_owners:
        verify_deadline = monotonic_fn() + verify_wait
        while remaining_owners and monotonic_fn() < verify_deadline:
            sleep_fn(0.25)
            remaining_owners = list(owners_fn())

    unlocked = not remaining_owners
    if unlocked:
        status = "unlocked"
        summary = "Verified: macOS SecureInput is now clear and global hotkeys are unblocked."
    elif any_action_taken:
        status = "still_locked"
        names = ", ".join(f"{o['name']} (PID {o['pid']})" for o in remaining_owners)
        summary = f"Action ran, but macOS SecureInput is still locked by: {names}."
    else:
        status = "manual_required"
        summary = "Manual step required (or opt-in flag needed) to clear macOS SecureInput safely."

    return {
        "status": status,
        "unlocked": unlocked,
        "dry_run": False,
        "owners": owners,
        "remaining_owners": remaining_owners,
        "results": results,
        "message": summary,
    }


def run_doctor(
    *,
    apps: Sequence[str] | None = None,
    label: str = DEFAULT_LABEL,
    launch_agents_dir: Path | None = None,
    log_dir: Path | None = None,
    check_launchd: bool = True,
    secure_owners: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """Diagnose why macOS global hotkeys (Raycast, AGYClipboard, etc.) stopped responding."""
    status = inspect_status(
        label=label,
        launch_agents_dir=launch_agents_dir,
        log_dir=log_dir,
        check_launchd=check_launchd,
    )
    owners = list(status["secure_input_owners"]) if secure_owners is None else list(secure_owners)  # type: ignore[arg-type]
    status["secure_input_active"] = bool(owners)
    status["secure_input_owners"] = owners

    checked_apps: list[dict[str, object]] = list(status["apps"])  # type: ignore[arg-type]
    if apps:
        checked_apps = []
        for query in apps:
            try:
                target = resolve_app(query)
                pids = find_running_pids(target.executable_path)
                checked_apps.append(
                    {
                        "name": target.name,
                        "bundle_id": target.bundle_id,
                        "app_path": str(target.app_path),
                        "running": bool(pids),
                        "pids": pids,
                    }
                )
            except (ValueError, RuntimeError) as exc:
                checked_apps.append({"query": query, "error": str(exc)})
        status["apps"] = checked_apps

    hints: list[str] = []
    if owners:
        for owner in owners:
            hints.append(
                secure_input_fix_hint(
                    str(owner["name"]),
                    int(owner["pid"]),  # type: ignore[arg-type]
                    str(owner.get("command") or ""),
                )
            )
    for app in checked_apps:
        if "error" in app:
            hints.append(f"Target app {app['query']!r} could not be resolved: {app['error']}")
        elif not app.get("running"):
            hints.append(f"{app['name']} is not currently running.")
    if not status["installed"]:
        hints.append(
            "Periodic refresher LaunchAgent is not installed. Run `mac-hotkey-refresh install --app Raycast` to set up weekly idle refreshes."
        )
    elif check_launchd and platform.system() == "Darwin" and not status["loaded"]:
        hints.append("LaunchAgent plist exists but is not loaded in launchctl. Re-run `mac-hotkey-refresh install`.")

    return {
        **status,
        "healthy": not owners and all(not a.get("error") and a.get("running", False) for a in checked_apps),
        "hints": hints,
    }


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Expected non-negative integer, got {value!r}") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"Must be non-negative, got {parsed}")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mac-hotkey-refresh",
        description=(
            "Safely refresh Raycast and other macOS menu bar / global-hotkey apps "
            "on an idle-aware launchd schedule so stale shortcuts never stick."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run one refresh pass immediately")
    run_p.add_argument(
        "--app",
        action="append",
        required=True,
        help="App name (e.g. Raycast), bundle ID, or .app path (repeatable)",
    )
    run_p.add_argument(
        "--min-idle",
        type=_non_negative_int,
        default=DEFAULT_MIN_IDLE_SECONDS,
        help=f"Minimum HID idle seconds required before restarting (default: {DEFAULT_MIN_IDLE_SECONDS})",
    )
    run_p.add_argument("--force", action="store_true", help="Ignore HID idle guard (for manual runs)")
    run_p.add_argument("--dry-run", action="store_true", help="Inspect and report without touching any process")
    run_p.add_argument(
        "--start-if-stopped",
        action="store_true",
        help="Start app even if it is not currently running (default: skip stopped apps)",
    )
    run_p.add_argument(
        "--quit-method",
        choices=("sigterm", "applescript"),
        default="sigterm",
        help="How to stop running apps cleanly (default: sigterm; zero TCC popups under launchd)",
    )
    run_p.add_argument("--json", action="store_true", help="Emit JSON output")

    inst_p = sub.add_parser("install", help="Install & load the macOS LaunchAgent")
    inst_p.add_argument(
        "--app",
        action="append",
        default=[],
        help="App to refresh (repeatable; defaults to Raycast)",
    )
    inst_p.add_argument("--label", default=DEFAULT_LABEL, help=f"launchd label (default: {DEFAULT_LABEL})")
    inst_p.add_argument(
        "--weekday",
        type=int,
        default=DEFAULT_WEEKDAY,
        help="Day of week 0-7 (0/7=Sunday .. 6=Saturday; default: 0). Use --daily for every day.",
    )
    inst_p.add_argument("--daily", action="store_true", help="Run every day instead of once a week")
    inst_p.add_argument("--hour", type=int, default=DEFAULT_HOUR, help=f"Hour 0-23 (default: {DEFAULT_HOUR})")
    inst_p.add_argument("--minute", type=int, default=DEFAULT_MINUTE, help=f"Minute 0-59 (default: {DEFAULT_MINUTE})")
    inst_p.add_argument(
        "--interval-hours",
        type=int,
        default=None,
        help="Use StartInterval (every N hours) instead of calendar schedule",
    )
    inst_p.add_argument(
        "--min-idle",
        type=_non_negative_int,
        default=DEFAULT_MIN_IDLE_SECONDS,
        help=f"Minimum HID idle seconds before refreshing (default: {DEFAULT_MIN_IDLE_SECONDS})",
    )
    inst_p.add_argument(
        "--quit-method",
        choices=("sigterm", "applescript"),
        default="sigterm",
        help="Quit method used by scheduled runs (default: sigterm)",
    )
    inst_p.add_argument("--launch-agents-dir", type=Path, default=None, help=argparse.SUPPRESS)
    inst_p.add_argument("--runtime-dir", type=Path, default=None, help=argparse.SUPPRESS)
    inst_p.add_argument("--log-dir", type=Path, default=None, help=argparse.SUPPRESS)
    inst_p.add_argument("--no-launchctl", action="store_true", help="Write plist without calling launchctl")
    inst_p.add_argument("--json", action="store_true", help="Emit JSON output")

    uninst_p = sub.add_parser("uninstall", help="Unload and remove the macOS LaunchAgent")
    uninst_p.add_argument("--label", default=DEFAULT_LABEL, help=f"launchd label (default: {DEFAULT_LABEL})")
    uninst_p.add_argument("--remove-logs", action="store_true", help="Also delete log files")
    uninst_p.add_argument("--launch-agents-dir", type=Path, default=None, help=argparse.SUPPRESS)
    uninst_p.add_argument("--runtime-dir", type=Path, default=None, help=argparse.SUPPRESS)
    uninst_p.add_argument("--log-dir", type=Path, default=None, help=argparse.SUPPRESS)
    uninst_p.add_argument("--no-launchctl", action="store_true", help="Skip launchctl bootout")
    uninst_p.add_argument("--json", action="store_true", help="Emit JSON output")

    stat_p = sub.add_parser("status", help="Show LaunchAgent, target app, SecureInput, and idle status")
    stat_p.add_argument("--label", default=DEFAULT_LABEL, help=f"launchd label (default: {DEFAULT_LABEL})")
    stat_p.add_argument("--launch-agents-dir", type=Path, default=None, help=argparse.SUPPRESS)
    stat_p.add_argument("--log-dir", type=Path, default=None, help=argparse.SUPPRESS)
    stat_p.add_argument("--no-launchctl", action="store_true", help="Skip launchctl print check")
    stat_p.add_argument("--json", action="store_true", help="Emit JSON output")

    doc_p = sub.add_parser(
        "doctor",
        help="Diagnose why global hotkeys stopped working (checks macOS SecureInput lock & app state)",
    )
    doc_p.add_argument(
        "--app",
        action="append",
        default=[],
        help="App to inspect (repeatable; defaults to apps configured in LaunchAgent)",
    )
    doc_p.add_argument("--label", default=DEFAULT_LABEL, help=f"launchd label (default: {DEFAULT_LABEL})")
    doc_p.add_argument("--launch-agents-dir", type=Path, default=None, help=argparse.SUPPRESS)
    doc_p.add_argument("--log-dir", type=Path, default=None, help=argparse.SUPPRESS)
    doc_p.add_argument("--no-launchctl", action="store_true", help="Skip launchctl print check")
    doc_p.add_argument("--json", action="store_true", help="Emit JSON output")

    unlock_p = sub.add_parser(
        "unlock",
        help="Safely release a stuck macOS SecureInput lock (e.g. Chrome tab-preserving restart)",
    )
    unlock_p.add_argument("--dry-run", action="store_true", help="Preview recovery plan without touching any process")
    unlock_p.add_argument(
        "--allow-incognito",
        action="store_true",
        help="Allow restarting Chromium even when Incognito windows are open (Incognito tabs will not restore)",
    )
    unlock_p.add_argument(
        "--restart-app",
        action="store_true",
        help="Allow gracefully restarting non-browser/non-terminal apps holding SecureInput (e.g. 1Password)",
    )
    unlock_p.add_argument(
        "--quit-timeout",
        type=float,
        default=DEFAULT_BROWSER_QUIT_TIMEOUT,
        help=f"Seconds to wait for graceful app exit before aborting (default: {DEFAULT_BROWSER_QUIT_TIMEOUT:.0f})",
    )
    unlock_p.add_argument("--json", action="store_true", help="Emit JSON output")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "run":
            idle = get_system_idle_seconds()
            secure_owners = get_secure_input_owners()
            results = []
            any_failed = False
            stamp = datetime.now().astimezone().isoformat(timespec="seconds")
            for query in args.app:
                target = resolve_app(query)
                res = refresh_app(
                    target,
                    min_idle_seconds=args.min_idle,
                    force=args.force,
                    dry_run=args.dry_run,
                    start_if_stopped=args.start_if_stopped,
                    quit_method=args.quit_method,
                    idle_seconds=idle,
                )
                results.append(res)
                if res["action"] == "failed":
                    any_failed = True
            if args.json:
                print(
                    json.dumps(
                        {
                            "timestamp": stamp,
                            "secure_input_active": bool(secure_owners),
                            "secure_input_owners": secure_owners,
                            "results": results,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                for res in results:
                    print(f"[{stamp}] {res['action'].upper()}: {res['message']}")
                if secure_owners:
                    owner_desc = ", ".join(f"{o['name']} (PID {o['pid']})" for o in secure_owners)
                    print(
                        f"[{stamp}] WARN: macOS SecureInput is currently LOCKED by {owner_desc}. "
                        "Refreshing menu bar apps alone will not restore hotkeys until SecureInput is cleared. "
                        "Run `mac-hotkey-refresh unlock` (or `doctor`) to fix it safely."
                    )
            return 1 if any_failed else 0

        if args.command == "install":
            apps = args.app or ["Raycast"]
            weekday = None if args.daily else args.weekday
            info = install_agent(
                apps=apps,
                label=args.label,
                weekday=weekday,
                hour=args.hour,
                minute=args.minute,
                interval_hours=args.interval_hours,
                min_idle_seconds=args.min_idle,
                quit_method=args.quit_method,
                launch_agents_dir=args.launch_agents_dir,
                runtime_dir=args.runtime_dir,
                log_dir=args.log_dir,
                register_launchd=not args.no_launchctl,
            )
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                app_names = ", ".join(a["name"] for a in info["apps"])  # type: ignore[index]
                print(f"Installed LaunchAgent: {info['label']}")
                print(f"  Apps:      {app_names}")
                print(f"  Schedule:  {info['schedule']} (min idle: {info['min_idle_seconds']}s)")
                print(f"  Plist:     {info['plist_path']}")
                print(f"  Logs:      {info['log_dir']}")
                print(f"  Loaded:    {'yes' if info['loaded'] else 'no (--no-launchctl)'}")
            return 0

        if args.command == "uninstall":
            info = uninstall_agent(
                label=args.label,
                launch_agents_dir=args.launch_agents_dir,
                runtime_dir=args.runtime_dir,
                log_dir=args.log_dir,
                remove_logs=args.remove_logs,
                unregister_launchd=not args.no_launchctl,
            )
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                print(f"Uninstalled LaunchAgent: {info['label']}")
                print(f"  Unloaded: {'yes' if info['unloaded'] else 'not loaded'}")
                print(f"  Removed:  {len(info['removed'])} item(s)")
            return 0

        if args.command == "status":
            info = inspect_status(
                label=args.label,
                launch_agents_dir=args.launch_agents_dir,
                log_dir=args.log_dir,
                check_launchd=not args.no_launchctl,
            )
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                print(f"LaunchAgent: {info['label']}")
                print(f"  Installed: {'yes' if info['installed'] else 'no'}")
                print(f"  Loaded:    {'yes' if info['loaded'] else 'no'}")
                if info["schedule"]:
                    print(f"  Schedule:  {info['schedule']}")
                if info["idle_seconds"] is not None:
                    print(f"  HID Idle:  {info['idle_seconds']}s")
                if info["secure_input_active"]:
                    owners = ", ".join(
                        f"{o['name']} (PID {o['pid']})"
                        for o in info["secure_input_owners"]  # type: ignore[union-attr]
                    )
                    print(f"  SecureIn:  LOCKED by {owners} (blocks ALL global hotkeys!)")
                else:
                    print("  SecureIn:  clear")
                if info["apps"]:
                    print("  Apps:")
                    for item in info["apps"]:  # type: ignore[union-attr]
                        if "error" in item:
                            print(f"    - {item['query']}: ERROR ({item['error']})")
                        else:
                            state = f"running (PIDs: {item['pids']})" if item["running"] else "stopped"
                            print(f"    - {item['name']} ({item['bundle_id']}): {state}")
                if info["recent_logs"]:
                    print("  Recent logs:")
                    for line in info["recent_logs"]:  # type: ignore[union-attr]
                        print(f"    {line}")
            return 0

        if args.command == "doctor":
            info = run_doctor(
                apps=args.app or None,
                label=args.label,
                launch_agents_dir=args.launch_agents_dir,
                log_dir=args.log_dir,
                check_launchd=not args.no_launchctl,
            )
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                print(f"mac-hotkey-refresh doctor ({info['label']})")
                if info["secure_input_active"]:
                    owners = ", ".join(
                        f"{o['name']} (PID {o['pid']})"
                        for o in info["secure_input_owners"]  # type: ignore[union-attr]
                    )
                    print(f"  [WARN] SecureInput: LOCKED by {owners}")
                else:
                    print("  [OK]   SecureInput: clear")
                print(
                    f"  [{'OK' if info['loaded'] else '--'}]   LaunchAgent: "
                    f"installed={'yes' if info['installed'] else 'no'}, "
                    f"loaded={'yes' if info['loaded'] else 'no'}"
                    + (f" ({info['schedule']})" if info["schedule"] else "")
                )
                for item in info["apps"]:  # type: ignore[union-attr]
                    if "error" in item:
                        print(f"  [WARN] App {item['query']}: {item['error']}")
                    elif item["running"]:
                        print(f"  [OK]   App {item['name']}: running (PIDs: {item['pids']})")
                    else:
                        print(f"  [WARN] App {item['name']}: stopped")
                if info["hints"]:
                    print("")
                    print("Actionable hints:")
                    for hint in info["hints"]:  # type: ignore[union-attr]
                        print(f"  - {hint}")
                else:
                    print("")
                    print("No hotkey blockers detected.")
            return 1 if info["secure_input_active"] else 0

        if args.command == "unlock":
            info = unlock_secure_input(
                dry_run=args.dry_run,
                allow_incognito=args.allow_incognito,
                restart_app=args.restart_app,
                quit_timeout=args.quit_timeout,
            )
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                for item in info["results"]:  # type: ignore[union-attr]
                    print(f"[{str(item['action']).upper()}] {item['app']} (PID {item['pid']}): {item['message']}")
                print(info["message"])
            return 0 if (info["unlocked"] or args.dry_run) else 1

        parser.error(f"Unknown command: {args.command}")
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
