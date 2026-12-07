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
        self.out = Path(tmp or tempfile.mkdtemp())
        self._run_script = list(run_script or [])

    def run(self, cmd, timeout=60):
        self.commands.append(cmd)
        if "systemctl is-active lightdm" in cmd:
            return 0, "active"
        if self._run_script:
            return 0, self._run_script.pop(0)
        return 0, ""

    def wait_shot(self, predicate, timeout, interval, label):
        return True, {"distinct": 5, "dominant_pct": 10, "black_pct": 10}, label

    def shot(self, name):
        self.shots.append(name)
        return {"distinct": 5, "black_pct": 10}

    def sendkey(self, key, hold_ms=500):
        pass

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
