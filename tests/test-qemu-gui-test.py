#!/usr/bin/env python3
"""Offline tests for the GUI-test harness (scripts/qemu-gui-test.py and the
plan job in .github/workflows/gui-test.yml). No QEMU, no network.

Covers the two things that failed silently in real runs:

* Bug 1 (run 47690253940): the plan job built a six-flavor matrix from a
  Build ISO run that held only out-iso-cinnamon, so five jobs died at
  download-artifact. The matrix Python is extracted from gui-test.yml
  itself and run against the real artifact lists of runs 47686379418
  (cinnamon only) and 47629395738 (all six).
* Bug 2 (run 47721403030): `pgrep -f lightdm-session` never matches a
  healthy session — lightdm-session execs into the session binary — so
  the greeter-login check failed on a working login. The check now asks
  logind for a `live` session on seat0, with a `pgrep -f` fallback whose
  pattern is bracketed so the probe can never match its own command
  line (a `bash -c` wrapper's argv carries the pattern; an interactive
  shell's does not — both cases are exercised here).
* Bug 3 (run 47731732557): both Sway FAILs were harness defects — the
  portal-wlr check ran `strings` on the output of `command -v`, but
  the binary lives in /usr/libexec, not PATH, so it always counted 0;
  and the swaymsg check piped pretty-printed JSON through `head -3`,
  truncating before the `"name"` field it looked for. The same run's
  Cosmic failure (systemd-vconsole-setup.service) was undiagnosable
  because only `systemctl --failed` was captured. The Sway checks now
  use the libexec path and the full output, and failed_units() dumps
  each failed unit's status + journal into systemd-diagnostics.txt.
* Bug 4 (runs 47731732557 + 47739347985, live MATE investigation):
  the Firefox check judged by screendump pixels and by the process
  alone — both wrong. A live probe proved the Firefox window EXISTS,
  mapped and painted, while the screendump-based check reported
  "never appeared" (QEMU screendumps go stale/black), and the
  process stays alive while the window is FROZEN (paints once, never
  responds to input). The check now judges by the live X server
  (xprobe.py: XQueryTree + XGetWindowAttributes + XGetImage) and by a
  pixel change after Ctrl+T. The swaymsg check matched JSON
  `"name": "Virtual-1"`, but `swaymsg -t get_outputs` prints
  human-readable output by default (JSON only with `-r`) — the
  re-run's job log shows `Output Virtual-1 'Red Hat, Inc. QEMU
  Monitor Unknown' (focused) ...` while the check failed.
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DRIVER = REPO / "scripts" / "qemu-gui-test.py"
WORKFLOW = REPO / ".github" / "workflows" / "gui-test.yml"

SPEC = importlib.util.spec_from_file_location("qemu_gui_test", DRIVER)
assert SPEC and SPEC.loader
driver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(driver)


def extract_plan_python() -> str:
    """The plan job's matrix Python, verbatim from gui-test.yml."""
    m = re.search(
        r"python3 - \"\$INPUT_FLAVORS\" \"\$PRESENT\" >> \"\$GITHUB_OUTPUT\" <<'PY'\n(.*?)\n          PY",
        WORKFLOW.read_text(encoding="utf-8"), re.S)
    assert m, "plan python block not found in gui-test.yml"
    return "\n".join(ln[10:] if ln.startswith(" " * 10) else ln
                     for ln in m.group(1).splitlines())


class FakeVM:
    """Minimal stand-in for driver.VM: records probes, plays canned output."""

    def __init__(self, run_script=None, tmp=None):
        self.commands: list[str] = []
        self.checks: list[dict] = []
        self.shots: list[str] = []
        self.keys: list[str] = []
        self.out = Path(tmp or tempfile.mkdtemp())
        self._run_script = list(run_script or [])
        self.probe_outputs: list[str] = []
        self.hash_outputs: list[str] = []

    def run(self, cmd, timeout=60):
        self.commands.append(cmd)
        if "systemctl is-active lightdm" in cmd:
            return 0, "active"
        if "xprobe.py probe" in cmd:
            if self.probe_outputs:
                return 0, self.probe_outputs.pop(0)
            return 0, "NOFIREFOX"
        if "xprobe.py hash" in cmd:
            if self.hash_outputs:
                return 0, self.hash_outputs.pop(0)
            return 0, "HASH 0x0 map_state=0 hash=none"
        if "py_compile /tmp/xprobe.py" in cmd:
            return 0, "probe-ok"
        if self._run_script:
            return 0, self._run_script.pop(0)
        return 0, ""

    def wait_shot(self, predicate, timeout, interval, label):
        return True, {"distinct": 5, "dominant_pct": 10, "black_pct": 10}, label

    def shot(self, name):
        self.shots.append(name)
        return {"distinct": 5, "black_pct": 10}

    def sendkey(self, key, hold_ms=500):
        self.keys.append(key)

    def check(self, name, ok, detail=""):
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})


class SelfMatchProofTests(unittest.TestCase):
    def test_bracket_first_char(self):
        self.assertEqual(driver._self_match_proof("cinnamon-session-binary"),
                         "[c]innamon-session-binary")
        self.assertEqual(driver._self_match_proof("x"), "[x]")
        self.assertEqual(driver._self_match_proof(""), "")
        # A non-alphanumeric first character is left alone.
        self.assertEqual(driver._self_match_proof("^foo"), "^foo")

    def test_bracketed_pattern_still_matches_the_process(self):
        # The bracketed regex matches the real command line...
        pat = driver._self_match_proof("cinnamon-session-binary")
        self.assertIsNotNone(
            re.search(pat, "/usr/libexec/cinnamon-session-binary --session cinnamon"))
        # ...but never the probe's own command line, which contains the
        # bracketed text literally.
        probe_cmdline = f"pgrep -f '{pat}'"
        self.assertIsNone(re.search(pat, probe_cmdline))
        # The unbracketed form WOULD match a `bash -c` wrapper's argv.
        self.assertIsNotNone(
            re.search("cinnamon-session-binary",
                      "bash -c pgrep -f 'cinnamon-session-binary'"))

    def test_session_procs_alive_brackets_tilde_probes(self):
        vm = FakeVM(run_script=["no"])
        ok, detail = driver.session_procs_alive(vm, ["~cinnamon-session-binary"])
        self.assertFalse(ok)
        self.assertIn("[c]innamon-session-binary", vm.commands[0])
        self.assertNotIn("'cinnamon-session-binary'", vm.commands[0])

    def test_session_procs_alive_exact_match_unchanged(self):
        vm = FakeVM(run_script=["yes"])
        ok, _ = driver.session_procs_alive(vm, ["cinnamon"])
        self.assertTrue(ok)
        self.assertIn("pgrep -x cinnamon", vm.commands[0])


class LoginctlTests(unittest.TestCase):
    def test_awk_distinguishes_greeter_only_from_live(self):
        m = re.search(r"awk '([^']*)'", driver.LOGINCTL_LIVE_SEAT0)
        assert m, "awk program not found in LOGINCTL_LIVE_SEAT0"
        awk = m.group(1)
        greeter_only = "c1  1000 lightdm seat0 tty7\n"
        with_live = greeter_only + "c2  1000 live   seat0 tty7\n"
        for sessions, want in [(greeter_only, 1), (with_live, 0)]:
            r = subprocess.run(["awk", awk], input=sessions,
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, want,
                             f"sessions={sessions!r} rc={r.returncode}")

    def test_greeter_login_uses_bracketed_fallback(self):
        # First poll: nothing yet; second poll: session up.
        vm = FakeVM(run_script=["no", "yes"])
        started = driver.greeter_login_x11(vm)
        self.assertTrue(started)
        probe = next(c for c in vm.commands if "loginctl" in c)
        self.assertIn("[l]ightdm-session", probe)
        self.assertIn("[c]innamon-session", probe)
        self.assertIn("[x]fce4-session", probe)
        check = next(c for c in vm.checks
                     if c["name"] == "greeter login starts a session")
        self.assertTrue(check["ok"])

    def test_greeter_login_passes_on_loginctl_alone(self):
        vm = FakeVM(run_script=["yes"])
        self.assertTrue(driver.greeter_login_x11(vm))


class DumpProbesTests(unittest.TestCase):
    def test_dump_probes_writes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            vm = FakeVM(tmp=tmp)
            driver.dump_probes(vm, [("sessions", "loginctl list-sessions")],
                               "login-diagnostics.txt")
            text = (Path(tmp) / "login-diagnostics.txt").read_text()
            self.assertIn("===== sessions (rc=0) =====", text)


class SwayCheckTests(unittest.TestCase):
    """Bug 3 (run 47731732557): both Sway FAILs were harness defects.
    Fixtures are the recorded guest outputs from gui-sway/serial.log."""

    # Recorded tooling probe: portal-wlr is absent from PATH output.
    TOOLING_RECORDED = "/usr/bin/start-sway\n/usr/bin/swaymsg\n/usr/bin/grim"
    # Recorded `swaymsg -t get_outputs | head -3` output.
    GET_OUTPUTS_HEAD3 = "[\n  {\n    \"id\": 3,\n"
    # The same output untruncated: "name" is on line 4.
    GET_OUTPUTS_FULL = ("[\n  {\n    \"id\": 3,\n"
                        "    \"name\": \"Virtual-1\",\n"
                        "    \"rect\": {\"x\": 0, \"y\": 0, \"width\": 1024,"
                        " \"height\": 768},\n    \"focused\": true\n  }\n]\n")

    def test_tooling_check_fails_on_recorded_run_output(self):
        # The old check only asked for start-sway + swaymsg, so it
        # PASSED on this output while portal-wlr was never found.
        old_ok = ("start-sway" in self.TOOLING_RECORDED
                  and "swaymsg" in self.TOOLING_RECORDED)
        self.assertTrue(old_ok)
        vm = FakeVM(run_script=[self.TOOLING_RECORDED])
        ok, _ = driver.sway_tooling_check(vm)
        self.assertFalse(ok)
        self.assertIn("/usr/libexec/xdg-desktop-portal-wlr",
                      vm.commands[0])

    def test_tooling_check_passes_with_portal(self):
        vm = FakeVM(run_script=[self.TOOLING_RECORDED +
                                "\n/usr/libexec/xdg-desktop-portal-wlr"])
        ok, _ = driver.sway_tooling_check(vm)
        self.assertTrue(ok)

    def test_portal_wlr_check_counts_string(self):
        vm = FakeVM(run_script=["1"])
        ok, detail = driver.portal_wlr_check(vm)
        self.assertTrue(ok)
        self.assertEqual(detail, "1 occurrences")
        self.assertIn("/usr/libexec/xdg-desktop-portal-wlr",
                      vm.commands[0])

    def test_portal_wlr_check_zero_fails(self):
        vm = FakeVM(run_script=["0"])
        ok, _ = driver.portal_wlr_check(vm)
        self.assertFalse(ok)

    def test_swaymsg_answers_full_output(self):
        vm = FakeVM(run_script=[self.GET_OUTPUTS_FULL])
        ok, _ = driver.swaymsg_answers(vm)
        self.assertTrue(ok)
        self.assertNotIn("head -3", vm.commands[0])

    def test_swaymsg_answers_truncated_head3_fails(self):
        # Exactly what the old `| head -3` fed the check: the name is
        # on line 4, so the old check could never pass.
        vm = FakeVM(run_script=[self.GET_OUTPUTS_HEAD3])
        ok, _ = driver.swaymsg_answers(vm)
        self.assertFalse(ok)

    # Recorded `swaymsg -t get_outputs` from the re-run (gui-test
    # 47739347985, job 146366785475): human-readable, not JSON.
    GET_OUTPUTS_HUMAN = (
        "Output Virtual-1 'Red Hat, Inc. QEMU Monitor Unknown' "
        "(focused)   Current mode: 1280x800 @ 74.994 Hz   Power: on   "
        "Position: 0,0   Scale factor: 1.000000   Scale filter: nearest")

    def test_swaymsg_answers_human_readable(self):
        # The PR #81 check matched JSON `"name": "Virtual-1"` and
        # failed on this output while swaymsg clearly answered.
        vm = FakeVM(run_script=[self.GET_OUTPUTS_HUMAN])
        ok, _ = driver.swaymsg_answers(vm)
        self.assertTrue(ok)
        self.assertNotIn('"name": "Virtual-1"', self.GET_OUTPUTS_HUMAN)

    def test_swaymsg_answers_json_still_passes(self):
        # The new predicate matches the output name in both formats.
        vm = FakeVM(run_script=[self.GET_OUTPUTS_FULL])
        ok, _ = driver.swaymsg_answers(vm)
        self.assertTrue(ok)


class FirefoxCheckTests(unittest.TestCase):
    """Bug 4: the Firefox check judged by screendump pixels (stale/black)
    and by the process alone (a frozen Firefox stays alive). The check
    now judges by the live X tree (xprobe.py) and by a pixel change
    after Ctrl+T. Fixtures are the probe's recorded output shapes; the
    probe itself was exercised live on an Xvfb server (mapped window
    found, hash stable, hash changes after redraw, NODISPLAY rc=2)."""

    PROBE_FIREFOX = (
        "WINDOW 0x400001 1x1 map_state=0 name=mate-session\n"
        "WINDOW 0x1a00010 1280x720 map_state=2 name=Firefox\n"
        "FIREFOX 0x1a00010 1280x720 map_state=2 hash=aaaa1111bbbb2222")
    PROBE_NOFIREFOX = (
        "WINDOW 0x400001 1x1 map_state=0 name=mate-session\n"
        "NOFIREFOX")
    HASH_CHANGED = "HASH 0x1a00010 map_state=2 hash=cccc3333dddd4444"
    HASH_SAME = "HASH 0x1a00010 map_state=2 hash=aaaa1111bbbb2222"

    def _check(self, name, vm):
        return next(c for c in vm.checks if c["name"] == name)

    def test_parse_probe_output(self):
        xid, h = driver._xprobe_firefox(self.PROBE_FIREFOX)
        self.assertEqual(xid, "0x1a00010")
        self.assertEqual(h, "aaaa1111bbbb2222")
        self.assertEqual(driver._xprobe_firefox(self.PROBE_NOFIREFOX),
                         (None, None))
        self.assertEqual(driver._xprobe_firefox("NODISPLAY"), (None, None))

    def test_parse_hash_output(self):
        self.assertEqual(driver._xprobe_hash(self.HASH_CHANGED),
                         "cccc3333dddd4444")
        self.assertIsNone(driver._xprobe_hash(
            "HASH 0x1a00010 map_state=2 hash=none"))
        self.assertIsNone(driver._xprobe_hash("garbage"))

    def test_probe_source_compiles_and_round_trips(self):
        import base64
        import py_compile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "xprobe.py"
            path.write_text(driver.XPROBE_SOURCE, encoding="utf-8")
            py_compile.compile(str(path), doraise=True)
        rt = base64.b64decode(
            base64.b64encode(driver.XPROBE_SOURCE.encode())).decode()
        self.assertEqual(rt, driver.XPROBE_SOURCE)

    def test_opens_and_responds(self):
        vm = FakeVM()
        vm.probe_outputs = [self.PROBE_FIREFOX]
        vm.hash_outputs = [self.HASH_CHANGED]
        driver.firefox_x11_check(vm, "iso-mate", wait=1, poll_interval=0.01)
        self.assertTrue(self._check("firefox opens a window", vm)["ok"])
        self.assertTrue(
            self._check("firefox window responds to input", vm)["ok"])
        self.assertIn("ctrl-t", vm.keys)
        self.assertIn("app-firefox", vm.shots)
        # The probe was installed as base64 (chunked, see the driver).
        self.assertTrue(any("base64 -d /tmp/xprobe.b64" in c
                            for c in vm.commands))
        # Screensaver disabled around the check, restored after.
        blank = [c for c in vm.commands
                 if "org.mate.screensaver idle-activation-enabled" in c]
        self.assertEqual(len(blank), 2)
        self.assertIn("false", blank[0])
        self.assertIn("true", blank[1])

    def test_frozen_window(self):
        vm = FakeVM()
        vm.probe_outputs = [self.PROBE_FIREFOX]
        vm.hash_outputs = [self.HASH_SAME]
        driver.firefox_x11_check(vm, "iso-mate", wait=1, poll_interval=0.01)
        self.assertTrue(self._check("firefox opens a window", vm)["ok"])
        frozen = self._check("firefox window responds to input", vm)
        self.assertFalse(frozen["ok"])
        self.assertIn("frozen", frozen["detail"])
        # Diagnostics were dumped for the failure.
        self.assertTrue((vm.out / "firefox-diagnostics.txt").exists())

    def test_no_window(self):
        vm = FakeVM()
        driver.firefox_x11_check(vm, "iso-mate", wait=0.5,
                                 poll_interval=0.01)
        opens = self._check("firefox opens a window", vm)
        self.assertFalse(opens["ok"])
        self.assertIn("no mapped Firefox toplevel", opens["detail"])
        # The responds check is not recorded when no window opened.
        self.assertFalse(any(c["name"] == "firefox window responds to input"
                             for c in vm.checks))
        self.assertTrue((vm.out / "firefox-diagnostics.txt").exists())

    def test_xfce_screensaver_left_alone(self):
        # XFCE's idle test exercises the saver; the Firefox check must
        # not touch it there.
        vm = FakeVM()
        vm.probe_outputs = [self.PROBE_FIREFOX]
        vm.hash_outputs = [self.HASH_CHANGED]
        driver.firefox_x11_check(vm, "iso-xfce", wait=1, poll_interval=0.01)
        self.assertFalse(any("idle-activation-enabled" in c
                             for c in vm.commands))


class FailedUnitsDiagnosticsTests(unittest.TestCase):
    """Bug 3 (run 47731732557, Cosmic): the only FAIL was a failed unit
    with no reason captured anywhere. failed_units() must now dump the
    unit's status + journal into systemd-diagnostics.txt."""

    FAILED_LINE = ("● systemd-vconsole-setup.service loaded failed failed "
                   "Virtual Console Setup")

    def test_clean_run_writes_no_diagnostics(self):
        vm = FakeVM(run_script=[""])
        ok, detail = driver.failed_units(vm)
        self.assertTrue(ok)
        self.assertEqual(detail, "0 failed units")
        self.assertEqual(len(vm.commands), 1)
        self.assertFalse((vm.out / "systemd-diagnostics.txt").exists())

    def test_failed_unit_name_parsing(self):
        self.assertEqual(driver._failed_unit_name(self.FAILED_LINE),
                         "systemd-vconsole-setup.service")
        self.assertIsNone(driver._failed_unit_name("no units here"))

    def test_failed_units_captures_status_and_journal(self):
        vm = FakeVM(run_script=[self.FAILED_LINE])
        ok, detail = driver.failed_units(vm)
        self.assertFalse(ok)
        self.assertIn("1 failed:", detail)
        self.assertIn("systemd-vconsole-setup.service", detail)
        status = [c for c in vm.commands
                  if "systemctl status systemd-vconsole-setup.service" in c]
        journal = [c for c in vm.commands
                   if "journalctl -u systemd-vconsole-setup.service" in c]
        self.assertEqual(len(status), 1)
        self.assertEqual(len(journal), 1)
        text = (vm.out / "systemd-diagnostics.txt").read_text()
        self.assertIn("systemd-vconsole-setup.service status", text)
        self.assertIn("systemd-vconsole-setup.service journal", text)


class PlanMatrixTests(unittest.TestCase):
    """Bug 1 regression: the matrix is built from the artifacts the ISO
    build run really holds (real lists from the GitHub API)."""

    def run_plan(self, requested, present):
        code = extract_plan_python()
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            summary.write_text("")
            env = {"GITHUB_STEP_SUMMARY": str(summary), "PATH": "/usr/bin:/bin"}
            r = subprocess.run([sys.executable, "-c", code, requested, present],
                               capture_output=True, text=True, env=env)
        return r

    def matrix_of(self, r):
        for line in r.stdout.splitlines():
            if line.startswith("matrix="):
                return [e["variant"] for e in
                        json.loads(line[len("matrix="):])["include"]]
        return None

    def test_cinnamon_only_run(self):
        # Run 47686379418 holds only out-iso-cinnamon.
        r = self.run_plan("", "iso-cinnamon")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-cinnamon"])
        self.assertIn("has_iso=true", r.stdout)

    def test_full_run(self):
        # Run 47629395738 holds all six.
        present = "iso-cinnamon iso-cosmic iso-mate iso-nogui iso-sway iso-xfce"
        r = self.run_plan("", present)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), sorted(present.split()))

    def test_explicitly_missing_flavor_fails_loudly(self):
        r = self.run_plan("iso-nogui", "iso-cinnamon")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no artifact for: iso-nogui", r.stdout + r.stderr)

    def test_explicit_present_flavor(self):
        r = self.run_plan("iso-cinnamon", "iso-cinnamon")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-cinnamon"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
