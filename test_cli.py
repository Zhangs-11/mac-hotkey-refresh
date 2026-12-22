import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import mac_hotkey_refresh as tool


def _make_fake_app(directory: Path, name: str = "DemoLauncher", bundle_id: str = "com.example.demolauncher") -> Path:
    app = directory / f"{name}.app"
    macos_dir = app / "Contents/MacOS"
    macos_dir.mkdir(parents=True, exist_ok=True)
    exe = macos_dir / name
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    info = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleExecutable": name,
        "CFBundleName": name,
        "CFBundleDisplayName": name,
    }
    with (app / "Contents/Info.plist").open("wb") as fh:
        plistlib.dump(info, fh)
    return app


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, tool.__file__, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


class MacHotkeyRefreshTests(unittest.TestCase):
    def test_help_and_version(self) -> None:
        hlp = _run_cli("--help")
        self.assertEqual(hlp.returncode, 0)
        for cmd in ("run", "install", "uninstall", "status"):
            self.assertIn(cmd, hlp.stdout)

        ver = _run_cli("--version")
        self.assertEqual(ver.returncode, 0)
        self.assertIn(tool.__version__, ver.stdout)

    def test_parse_hid_idle_seconds(self) -> None:
        sample = '    | | |   "HIDIdleTime" = 365500000000\n'
        self.assertAlmostEqual(tool.parse_hid_idle_seconds(sample), 365.5, places=3)
        self.assertIsNone(tool.parse_hid_idle_seconds("no match here"))

    def test_parse_secure_input_pids_and_doctor(self) -> None:
        self.assertEqual(
            tool.parse_secure_input_pids('"kCGSSessionSecureInputPID"=519, "kCGSSessionSecureInputPID" = 519'),
            [519],
        )
        self.assertEqual(tool.parse_secure_input_pids('"kCGSSessionSecureInputPID"=0'), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path = _make_fake_app(root / "Apps", "Raycast", "com.example.raycast")
            report = tool.run_doctor(
                apps=[str(app_path)],
                launch_agents_dir=root / "LaunchAgents",
                log_dir=root / "logs",
                check_launchd=False,
                secure_owners=[{"pid": 519, "name": "Google Chrome", "command": "/Applications/Google Chrome.app"}],
            )
            self.assertTrue(report["secure_input_active"])
            self.assertFalse(report["healthy"])
            self.assertTrue(any("Google Chrome (PID 519)" in h and "chrome://restart" in h for h in report["hints"]))

            term_hint = tool.secure_input_fix_hint("iTerm2", 777)
            self.assertIn("Secure Keyboard Entry", term_hint)
            edge_hint = tool.secure_input_fix_hint("Microsoft Edge", 888)
            self.assertIn("edge://restart", edge_hint)
            login_hint = tool.secure_input_fix_hint("loginwindow", 123)
            self.assertIn("Control+Command+Q", login_hint)
            generic_hint = tool.secure_input_fix_hint("1Password", 999)
            self.assertIn("1Password (PID 999)", generic_hint)

            clear_report = tool.run_doctor(
                apps=[str(app_path)],
                launch_agents_dir=root / "LaunchAgents",
                log_dir=root / "logs",
                check_launchd=False,
                secure_owners=[],
            )
            self.assertFalse(clear_report["secure_input_active"])

    def test_parse_ps_executables(self) -> None:
        sample = (
            "  1849 /Applications/Raycast.app/Contents/MacOS/Raycast\n"
            "  1850 /Applications/Raycast.app/Contents/Frameworks/Helper\n"
            "  bad line\n"
            "  4246 /Users/demo/Applications/My App.app/Contents/MacOS/My App\n"
        )
        parsed = tool.parse_ps_executables(sample)
        self.assertEqual(
            parsed,
            [
                (1849, "/Applications/Raycast.app/Contents/MacOS/Raycast"),
                (1850, "/Applications/Raycast.app/Contents/Frameworks/Helper"),
                (4246, "/Users/demo/Applications/My App.app/Contents/MacOS/My App"),
            ],
        )

    def test_resolve_app_by_name_bundle_id_and_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            apps_dir = Path(tmp)
            app_path = _make_fake_app(apps_dir, "Raycast", "com.example.raycast")

            by_name = tool.resolve_app("Raycast", search_dirs=[apps_dir])
            self.assertEqual(by_name.bundle_id, "com.example.raycast")
            self.assertEqual(by_name.app_path, app_path.resolve())

            by_id = tool.resolve_app("com.example.raycast", search_dirs=[apps_dir])
            self.assertEqual(by_id.name, "Raycast")

            by_path = tool.resolve_app(str(app_path), search_dirs=[])
            self.assertEqual(by_path.bundle_id, "com.example.raycast")

            with self.assertRaises(ValueError):
                tool.resolve_app("DoesNotExist", search_dirs=[apps_dir])

            with self.assertRaises(ValueError):
                tool.resolve_app("Bad\nName", search_dirs=[apps_dir])

    def test_refresh_app_safety_guards_and_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_path = _make_fake_app(Path(tmp), "Raycast", "com.example.raycast")
            target = tool.load_app_bundle(app_path, "Raycast")

            # 1. Skips when app is not running (default start_if_stopped=False)
            res = tool.refresh_app(target, idle_seconds=600, find_pids_fn=lambda _: [])
            self.assertEqual(res["action"], "skipped")
            self.assertEqual(res["reason"], "not_running")

            # 2. Skips when user is active (idle < min_idle)
            res = tool.refresh_app(target, min_idle_seconds=300, idle_seconds=42.0, find_pids_fn=lambda _: [101])
            self.assertEqual(res["action"], "skipped")
            self.assertEqual(res["reason"], "user_active")

            # 3. Skips when HID idle cannot be determined unless --force
            res = tool.refresh_app(target, min_idle_seconds=300, idle_seconds=None, find_pids_fn=lambda _: [101])
            self.assertEqual(res["action"], "skipped")
            self.assertEqual(res["reason"], "idle_unknown")

            # 4. Dry-run never calls quit or launch
            called = []
            res = tool.refresh_app(
                target,
                min_idle_seconds=300,
                idle_seconds=600.0,
                dry_run=True,
                find_pids_fn=lambda _: [101],
                quit_fn=lambda *a: called.append("quit"),
                launch_fn=lambda *a: called.append("launch"),
            )
            self.assertEqual(res["action"], "would_restart")
            self.assertEqual(called, [])

            # 5. Full restart succeeds when idle >= min_idle (or --force)
            pid_seq = iter([[101], [101], [], [202]])
            events = []
            res = tool.refresh_app(
                target,
                min_idle_seconds=300,
                idle_seconds=600.0,
                find_pids_fn=lambda _: next(pid_seq),
                quit_fn=lambda t, pids, method: events.append(("quit", pids, method)),
                launch_fn=lambda t: events.append(("launch", t.name)),
                sleep_fn=lambda _: None,
            )
            self.assertEqual(res["action"], "restarted")
            self.assertEqual(res["old_pids"], [101])
            self.assertEqual(res["new_pids"], [202])
            self.assertEqual(events, [("quit", [101], "sigterm"), ("launch", "Raycast")])

            # 6. Aborts relaunch if process refuses to exit (never duplicates)
            clock = [0.0]

            def fake_monotonic() -> float:
                clock[0] += 3.0
                return clock[0]

            launched = []
            res = tool.refresh_app(
                target,
                force=True,
                quit_timeout=5.0,
                find_pids_fn=lambda _: [101],
                quit_fn=lambda *a: None,
                launch_fn=lambda *a: launched.append(True),
                sleep_fn=lambda _: None,
                monotonic_fn=fake_monotonic,
            )
            self.assertEqual(res["action"], "failed")
            self.assertEqual(res["reason"], "quit_timeout")
            self.assertEqual(launched, [])

    def test_plist_generation_and_isolated_install_status_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apps_dir = root / "Apps"
            agents_dir = root / "LaunchAgents"
            runtime_dir = root / "runtime"
            log_dir = root / "logs"
            app_path = _make_fake_app(apps_dir, "Raycast", "com.example.raycast")

            # Install via CLI with --no-launchctl into isolated temp dirs
            inst = _run_cli(
                "install",
                "--app",
                str(app_path),
                "--weekday",
                "0",
                "--hour",
                "4",
                "--minute",
                "15",
                "--min-idle",
                "300",
                "--launch-agents-dir",
                str(agents_dir),
                "--runtime-dir",
                str(runtime_dir),
                "--log-dir",
                str(log_dir),
                "--no-launchctl",
                "--json",
            )
            self.assertEqual(inst.returncode, 0, inst.stderr)
            inst_data = json.loads(inst.stdout)
            plist_path = Path(inst_data["plist_path"])
            script_path = Path(inst_data["script_path"])
            self.assertTrue(plist_path.is_file())
            self.assertTrue(script_path.is_file())
            self.assertEqual(inst_data["schedule"], "Every Sunday at 04:15")

            with plist_path.open("rb") as fh:
                plist = plistlib.load(fh)
            self.assertEqual(plist["StartCalendarInterval"], {"Weekday": 0, "Hour": 4, "Minute": 15})
            self.assertFalse(plist["RunAtLoad"])
            self.assertIn("--min-idle", plist["ProgramArguments"])
            self.assertIn(str(app_path.resolve()), plist["ProgramArguments"])

            # Status reads isolated plist cleanly
            stat_proc = _run_cli(
                "status",
                "--launch-agents-dir",
                str(agents_dir),
                "--log-dir",
                str(log_dir),
                "--no-launchctl",
                "--json",
            )
            self.assertEqual(stat_proc.returncode, 0, stat_proc.stderr)
            stat_data = json.loads(stat_proc.stdout)
            self.assertTrue(stat_data["installed"])
            self.assertEqual(stat_data["schedule"], "Every Sunday at 04:15")
            self.assertEqual(stat_data["apps"][0]["bundle_id"], "com.example.raycast")

            # Dry-run CLI works cleanly on the fake app
            dry = _run_cli("run", "--app", str(app_path), "--force", "--dry-run", "--json")
            self.assertEqual(dry.returncode, 0, dry.stderr)
            dry_data = json.loads(dry.stdout)
            self.assertEqual(dry_data["results"][0]["action"], "skipped")
            self.assertEqual(dry_data["results"][0]["reason"], "not_running")

            # Uninstall cleans up plist, script, and logs
            uninst = _run_cli(
                "uninstall",
                "--launch-agents-dir",
                str(agents_dir),
                "--runtime-dir",
                str(runtime_dir),
                "--log-dir",
                str(log_dir),
                "--remove-logs",
                "--no-launchctl",
                "--json",
            )
            self.assertEqual(uninst.returncode, 0, uninst.stderr)
            self.assertFalse(plist_path.exists())
            self.assertFalse(script_path.exists())
            self.assertFalse(log_dir.exists())

    def test_schedule_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "mac_hotkey_refresh.py"
            logs = Path(tmp) / "logs"

            daily = tool.build_launchd_plist(
                label=tool.DEFAULT_LABEL,
                python_executable="/usr/bin/python3",
                script_path=script,
                apps=["Raycast"],
                min_idle_seconds=300,
                weekday=None,
                hour=3,
                minute=30,
                log_dir=logs,
            )
            self.assertEqual(daily["StartCalendarInterval"], {"Hour": 3, "Minute": 30})
            self.assertEqual(tool._describe_schedule(daily), "Daily at 03:30")

            interval = tool.build_launchd_plist(
                label=tool.DEFAULT_LABEL,
                python_executable="/usr/bin/python3",
                script_path=script,
                apps=["Raycast"],
                min_idle_seconds=300,
                interval_hours=24,
                log_dir=logs,
            )
            self.assertEqual(interval["StartInterval"], 86400)
            self.assertEqual(tool._describe_schedule(interval), "Every 24 hour(s)")

            with self.assertRaises(ValueError):
                tool.build_launchd_plist(
                    label="bad label!",
                    python_executable="/usr/bin/python3",
                    script_path=script,
                    apps=["Raycast"],
                    min_idle_seconds=300,
                    log_dir=logs,
                )


if __name__ == "__main__":
    unittest.main()
