#!/usr/bin/env python3
"""Offline tests for the Calamares install-test harness
(scripts/qemu-install-test.py and the plan job in
.github/workflows/install-test.yml). No QEMU, no network.

What is covered, and why each piece failed (or could fail) silently
in a real run:

* Window parsing: calamares_window() picks the largest mapped window
  named "Faseela Installer" from the recursive X-tree walk. A wrong
  pick (the marco frame instead of the client, a stale line) sends
  every click to the wrong place.
* Sidebar sampling: the wizard step is read from the gold highlight
  (#EBC156) in the sidebar column, not from OCR and not from the
  window title (which never changes). The gold test must reject
  lapis (#0F196C) and the white step labels, and the row mapping
  must land on the right step for all eight pages.
* Guest-script shipping: xwin.py / xtest.py are base64'd in 1000-char
  chunks over the serial console (a single echo longer than the tty
  input buffer is truncated). The chunks must reassemble exactly.
* Failure regexes: the install is failed fast on Calamares log lines
  proven in the manual test (F6 unpackfs do_count, P1 "no kernel in
  /boot", F7 rsync) — but a regex that also matches a success line
  would fail a good install.
* Wizard walk: the Users form is filled by Tab navigation after one
  XTEST click + a 15 s wait (typing too soon races the serial proxy
  and garbles the form, proven live). The test pins the exact
  key/type sequence and that the walk advances through all six
  pages to the install.
* Wait-install: success is Finish with no log failure; a log failure
  must fail fast instead of waiting out the 45 min timeout.
* Greeter login as the installed user: the live flow logs in
  passwordless `live` with a held Enter — the installed flow types
  a username + password at the LightDM greeter and waits for a
  loginctl session for that user on seat0.
* Plan matrix: the workflow's plan job builds the matrix from the
  artifacts the ISO build run really holds (same Bug-1 regression
  shape as gui-test.yml: a partial run must not produce jobs that
  die at download-artifact).
"""
from __future__ import annotations

import base64
import importlib.util
import itertools
import json
import py_compile
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
DRIVER = REPO / "scripts" / "qemu-install-test.py"
WORKFLOW = REPO / ".github" / "workflows" / "install-test.yml"

SPEC = importlib.util.spec_from_file_location("qemu_install_test", DRIVER)
assert SPEC and SPEC.loader
install = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(install)


def extract_plan_python() -> str:
    """The plan job's matrix Python, verbatim from install-test.yml."""
    m = re.search(
        r"python3 - \"\$INPUT_FLAVORS\" \"\$PRESENT\" >> \"\$GITHUB_OUTPUT\" <<'PY'\n(.*?)\n          PY",
        WORKFLOW.read_text(encoding="utf-8"), re.S)
    assert m, "plan python block not found in install-test.yml"
    return "\n".join(ln[10:] if ln.startswith(" " * 10) else ln
                     for ln in m.group(1).splitlines())


# The Calamares window rect from the manual test's 1280x800
# screenshots (window 1024x570 at (128,140), boots 1/3/4 identical).
WIN = {"xid": "400001", "w": 1024, "h": 570, "x": 128, "y": 140,
       "map": 2, "name": "Faseela Installer (as superuser)"}


class FakeVM:
    """Minimal stand-in for the GUI driver's VM: records probes, plays
    canned output, and writes synthetic screendumps."""

    def __init__(self, run_script=None, tmp=None, ppm=None):
        self.commands: list[str] = []
        self.checks: list[dict] = []
        self.shots: list[str] = []
        self.keys: list[str] = []
        self.typed: list[str] = []
        self.out = Path(tmp or tempfile.mkdtemp())
        self._run_script = list(run_script or [])
        self._proc = None
        self._ppm = ppm  # bytes of a synthetic PPM, written by shot()

    def run(self, cmd, timeout=60):
        self.commands.append(cmd)
        if "systemctl is-active lightdm" in cmd:
            return 0, "active"
        if "py_compile /tmp/xwin.py" in cmd:
            return 0, "xwin-ok"
        if "py_compile /tmp/xtest.py" in cmd:
            return 0, "xtest-ok"
        if self._run_script:
            return 0, self._run_script.pop(0)
        return 0, ""

    def wait_shot(self, predicate, timeout, interval, label):
        return True, {"distinct": 50, "dominant_pct": 40,
                      "black_pct": 5}, f"poll-{label}-1"

    def shot(self, name):
        self.shots.append(name)
        if self._ppm is not None:
            (self.out / f"{name}.ppm").write_bytes(self._ppm)
        return {"distinct": 50, "black_pct": 5}

    def sendkey(self, key, hold_ms=500):
        self.keys.append(key)

    def type_text(self, text):
        self.typed.append(text)

    def check(self, name, ok, detail=""):
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})


def make_ppm(step: int | None) -> bytes:
    """A synthetic 1280x800 P6 screendump: lapis background, and a
    gold band across the sidebar column at the given wizard step's
    row (None = no highlight, e.g. a stale frame)."""
    w, h = 1280, 800
    lapis = bytes((15, 25, 108))
    gold = bytes((235, 193, 86))
    data = bytearray(lapis * (w * h))
    if step is not None:
        centre = 140 + int((0.175 + 0.105 * step) * 570)
        x0 = 128 + int(0.10 * 1024)
        for y in range(centre - 15, centre + 15):
            for x in range(x0 - 10, x0 + 11):
                off = (y * w + x) * 3
                data[off:off + 3] = gold
    return b"P6\n1280 800\n255\n" + bytes(data)


class WinLineTests(unittest.TestCase):
    def test_parse_real_probe_line(self):
        line = ("WIN 0x400001 1024x570+128+140 map=2 "
                "'Faseela Installer (as superuser)'")
        win = install._parse_win_line(line)
        self.assertEqual(win, {"xid": "400001", "w": 1024, "h": 570,
                               "x": 128, "y": 140, "map": 2,
                               "name": "Faseela Installer (as superuser)"})

    def test_parse_frame_line_with_negative_offset(self):
        # marco frames can sit partly off-screen; the regex must allow
        # a negative x/y and still parse.
        line = "WIN 0x200002 1030x600+-2+-1 map=2 'Faseela Installer'"
        win = install._parse_win_line(line)
        self.assertEqual((win["w"], win["h"], win["x"], win["y"]),
                         (1030, 600, -2, -1))

    def test_malformed_lines_are_none(self):
        for bad in ("", "WIN 0x1 100x100+0+0 map=2",
                    "NODISPLAY",
                    "WIN 0x400001 1024x570+128+140 map=2"):
            self.assertIsNone(install._parse_win_line(bad), bad)

    def test_calamares_window_picks_largest_match(self):
        # The walk lists the frame AND the client; the larger area
        # wins (the client is the one the fractions are calibrated
        # against when it is the larger mapped window).
        vm = FakeVM(run_script=[
            "WIN 0x200002 1030x600+125+135 map=2 'Faseela Installer'\n"
            "WIN 0x400001 1024x570+128+140 map=2 "
            "'Faseela Installer (as superuser)'\n"
            "WIN 0x600003 1280x800+0+0 map=2 'MATE Desktop'\n"])
        win = install.calamares_window(vm)
        self.assertEqual(win["w"], 1030)
        self.assertEqual(win["h"], 600)

    def test_calamares_window_none_when_absent(self):
        vm = FakeVM(run_script=["WIN 0x600003 1280x800+0+0 map=2 "
                                "'MATE Desktop'\n"])
        self.assertIsNone(install.calamares_window(vm))


class GoldTests(unittest.TestCase):
    def test_gold_vs_lapis_vs_white(self):
        self.assertTrue(install._is_gold((235, 193, 86)))   # #EBC156
        self.assertFalse(install._is_gold((15, 25, 108)))   # #0F196C
        self.assertFalse(install._is_gold((255, 255, 255)))  # label text
        self.assertFalse(install._is_gold((0, 0, 0)))
        self.assertIsNone(install._read_ppm(Path("/nonexistent.ppm")))
        self.assertIsNone(install._ppm_pixel(None, 0, 0))

    def test_ppm_pixel_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            ppm = Path(tmp) / "shot.ppm"
            ppm.write_bytes(b"P6\n4 3\n255\n" + bytes(range(36)))
            parsed = install._read_ppm(ppm)
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(install._ppm_pixel(parsed, 0, 0), (0, 1, 2))
            self.assertEqual(install._ppm_pixel(parsed, 3, 2), (33, 34, 35))
            self.assertIsNone(install._ppm_pixel(parsed, 4, 0))
            self.assertIsNone(install._ppm_pixel(parsed, 0, 3))


class SidebarStepTests(unittest.TestCase):
    def test_all_eight_steps_map(self):
        for i, step in enumerate(install.WIZARD_STEPS):
            with self.subTest(step=step):
                vm = FakeVM(ppm=make_ppm(i))
                with mock.patch.object(install, "calamares_window",
                                       return_value=dict(WIN)):
                    got = install._sidebar_step_from_shot(vm, "s")
                self.assertEqual(got, step)

    def test_no_highlight_is_none(self):
        vm = FakeVM(ppm=make_ppm(None))
        with mock.patch.object(install, "calamares_window",
                               return_value=dict(WIN)):
            self.assertIsNone(install._sidebar_step_from_shot(vm, "s"))

    def test_no_window_is_none(self):
        vm = FakeVM(ppm=make_ppm(0))
        with mock.patch.object(install, "calamares_window",
                               return_value=None):
            self.assertIsNone(install._sidebar_step_from_shot(vm, "s"))

    def test_wizard_step_requires_two_shots_to_agree(self):
        vm = FakeVM(ppm=make_ppm(4))
        with mock.patch.object(install, "calamares_window",
                               return_value=dict(WIN)), \
             mock.patch.object(install.time, "sleep", lambda s: None):
            self.assertEqual(install.wizard_step(vm), "Users")

    def test_wizard_step_disagreement_is_none(self):
        vm = FakeVM(ppm=make_ppm(4))
        calls = {"n": 0}

        def flaky(vm_, name):
            calls["n"] += 1
            return "Users" if calls["n"] == 1 else "Summary"

        with mock.patch.object(install, "_sidebar_step_from_shot",
                               side_effect=flaky), \
             mock.patch.object(install.time, "sleep", lambda s: None):
            self.assertIsNone(install.wizard_step(vm))


class GuestScriptTests(unittest.TestCase):
    def test_guest_sources_compile(self):
        for name, src in (("xwin", install.XWIN_SOURCE),
                          ("xtest", install.XTEST_SOURCE)):
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as tmp:
                    p = Path(tmp) / f"{name}.py"
                    p.write_text(src, encoding="utf-8")
                    py_compile.compile(str(p), doraise=True)

    def test_chunked_install_reassembles_exactly(self):
        # The serial tty truncates a single long echo; the driver
        # ships the base64 in 1000-char chunks. Reassemble the chunks
        # the FakeVM saw and compare with the source.
        vm = FakeVM()
        install._install_guest_script(vm, install.XWIN_SOURCE, "xwin")
        chunks = []
        for cmd in vm.commands:
            m = re.match(r"echo '([A-Za-z0-9+/=]+)' >>? /tmp/xwin\.b64$",
                         cmd)
            if m:
                chunks.append(m.group(1))
        self.assertTrue(chunks, "no base64 chunks were sent")
        self.assertTrue(all(len(c) <= 1000 for c in chunks),
                        "a chunk exceeds the 1000-char tty budget")
        self.assertEqual(base64.b64decode("".join(chunks)).decode(),
                         install.XWIN_SOURCE)


class FailureRegexTests(unittest.TestCase):
    # Recorded Calamares log lines from the manual install test.
    FAILING = [
        "2026-12-07 13:02:11 [6]: unpackfs: do_count failed: "
        "find: /sys/kernel/debug/pinctrl: No such file or directory",
        "2026-12-07 13:20:44 [6]: finalize: no kernel in /boot",
        "2026-12-07 13:21:02 [6]: rsync failed: exit code 23",
        "2026-12-07 13:21:02 [6]: External command finished with errors",
        "2026-12-07 13:21:02 [6]: CalledProcessError: Command "
        "'rsync ...' returned non-zero exit status 23.",
        "2026-12-07 13:02:11 [6]: Installation failed",
    ]
    PASSING = [
        "2026-12-07 13:02:11 [6]: unpackfs: copy complete",
        "2026-12-07 13:02:11 [6]: Installation complete",
        "2026-12-07 13:02:11 [6]: ... kernel in /boot found: vmlinuz",
        "2026-12-07 13:02:11 [6]: rsync finished successfully",
    ]

    def test_failing_lines_match(self):
        for line in self.FAILING:
            with self.subTest(line=line[:60]):
                self.assertTrue(any(rx.search(line)
                                    for rx in install.INSTALL_FAILURE_RES),
                                line)

    def test_success_lines_do_not_match(self):
        for line in self.PASSING:
            with self.subTest(line=line[:60]):
                self.assertFalse(any(rx.search(line)
                                     for rx in install.INSTALL_FAILURE_RES),
                                 line)

    def test_install_log_failures_returns_grep_lines(self):
        vm = FakeVM(run_script=["no kernel in /boot\nrsync failed\n"])
        self.assertEqual(len(install.install_log_failures(vm)), 2)

    def test_install_log_failures_empty_when_no_log(self):
        vm = FakeVM(run_script=[""])
        self.assertEqual(install.install_log_failures(vm), [])


class WizardWalkTests(unittest.TestCase):
    def setUp(self):
        self.steps = iter(["Location", "Keyboard", "Partitions",
                           "Users", "Summary", "Install"])

    def _patch_wizard(self, vm):
        def wizard_step(vm_, label="wizard"):
            return next(self.steps)
        ocr = {"erase-check": "After: erase disk\n",
               "summary": "This is an overview\nErase disk\n"}
        patches = [
            mock.patch.object(install, "wizard_step",
                              side_effect=wizard_step),
            mock.patch.object(install, "ocr_text",
                              side_effect=lambda v, n: ocr.get(n, "")),
            mock.patch.object(install, "calamares_window",
                              return_value=dict(WIN)),
            mock.patch.object(install, "xtest_click",
                              return_value="xtest click 335,360 x1 -> "
                              "pointer root=335,360"),
            mock.patch.object(install.time, "sleep", lambda s: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_full_walk_reaches_install(self):
        vm = FakeVM()
        self._patch_wizard(vm)
        self.assertTrue(install.walk_wizard(vm))
        self.assertTrue(all(c["ok"] for c in vm.checks),
                        [c for c in vm.checks if not c["ok"]])
        self.assertEqual(vm.keys.count("alt-n"), 5)
        self.assertEqual(vm.keys.count("alt-i"), 1)
        self.assertIn("ret", vm.keys)
        # Users form: name, login, password, repeat — Tab between
        # each, hostname left at its default.
        self.assertEqual(vm.typed, ["Test User", "test", "test", "test"])
        self.assertEqual(vm.keys.count("tab"), 4)

    def test_stuck_page_fails_the_walk(self):
        vm = FakeVM()
        with mock.patch.object(install, "wizard_step",
                               return_value="Welcome"), \
             mock.patch.object(install, "wait_wizard_step",
                               return_value=False), \
             mock.patch.object(install.time, "sleep", lambda s: None):
            self.assertFalse(install.walk_wizard(vm))
        self.assertTrue(any(not c["ok"] for c in vm.checks))


class WaitInstallTests(unittest.TestCase):
    def test_finish_with_clean_log_passes(self):
        vm = FakeVM()
        with mock.patch.object(install, "install_log_failures",
                               return_value=[]), \
             mock.patch.object(install, "wizard_step",
                               return_value="Finish"), \
             mock.patch.object(install, "ocr_text", return_value=""), \
             mock.patch.object(install.time, "sleep", lambda s: None):
            self.assertTrue(install.wait_install(vm))
        self.assertTrue(all(c["ok"] for c in vm.checks))

    def test_log_failure_fails_fast(self):
        vm = FakeVM()
        with mock.patch.object(install, "install_log_failures",
                               return_value=["finalize: no kernel "
                                             "in /boot"]), \
             mock.patch.object(install.time, "sleep", lambda s: None):
            self.assertFalse(install.wait_install(vm))
        failed = [c for c in vm.checks if not c["ok"]]
        self.assertEqual(len(failed), 1)
        self.assertIn("no kernel in /boot", failed[0]["detail"])


class GreeterLoginTests(unittest.TestCase):
    def test_login_as_installed_user(self):
        # loginctl answers "yes" for the installed user on seat0.
        vm = FakeVM(run_script=["yes"])
        self.assertTrue(install.greeter_login_user(vm, "test", "test"))
        self.assertTrue(all(c["ok"] for c in vm.checks),
                        [c for c in vm.checks if not c["ok"]])
        self.assertEqual(vm.typed, ["test", "test"])
        self.assertEqual(vm.keys.count("ret"), 2)

    def test_no_session_fails(self):
        vm = FakeVM(run_script=["no"] * 50)
        # Advance the monotonic clock 61 s per call so the 180 s poll
        # loop exits after a few iterations instead of spinning.
        clock = itertools.count(start=0, step=61)
        with mock.patch.object(install.time, "monotonic",
                               side_effect=lambda: next(clock)), \
             mock.patch.object(install.time, "sleep", lambda s: None):
            self.assertFalse(install.greeter_login_user(vm, "test",
                                                        "test"))
        self.assertTrue(any(not c["ok"] for c in vm.checks))


class PlanMatrixTests(unittest.TestCase):
    """The matrix is built from the artifacts the ISO build run really
    holds (same Bug-1 regression shape as gui-test.yml)."""

    def run_plan(self, requested, present):
        code = extract_plan_python()
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            summary.write_text("")
            env = {"GITHUB_STEP_SUMMARY": str(summary),
                   "PATH": "/usr/bin:/bin"}
            r = subprocess.run([sys.executable, "-c", code, requested,
                                present], capture_output=True, text=True,
                               env=env)
        return r

    def matrix_of(self, r):
        for line in r.stdout.splitlines():
            if line.startswith("matrix="):
                return [e["variant"] for e in
                        json.loads(line[len("matrix="):])["include"]]
        return None

    def test_mate_only_run(self):
        r = self.run_plan("", "iso-mate")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-mate"])
        self.assertIn("has_iso=true", r.stdout)

    def test_full_run_tests_only_mate(self):
        # v1 scope is MATE only even when the run holds all six.
        present = ("iso-cinnamon iso-cosmic iso-mate iso-nogui "
                   "iso-sway iso-xfce")
        r = self.run_plan("", present)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-mate"])

    def test_explicitly_missing_mate_fails_loudly(self):
        r = self.run_plan("iso-mate", "iso-cinnamon")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no artifact for: iso-mate", r.stdout + r.stderr)

    def test_unknown_flavor_rejected(self):
        r = self.run_plan("iso-xfce", "iso-mate")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown flavor(s): iso-xfce", r.stdout + r.stderr)


class WorkflowTests(unittest.TestCase):
    def test_workflow_triggers_and_job(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn('workflows: ["Build ISO (CD)"]', text)
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("iso_run_id:", text)
        self.assertIn("timeout-minutes: 240", text)
        self.assertIn("scripts/qemu-install-test.py", text)
        self.assertIn("install-test-${{ matrix.variant }}", text)
        self.assertIn("Free disk space", text)
        self.assertIn("tesseract-ocr", text)
        self.assertIn("/dev/kvm", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
