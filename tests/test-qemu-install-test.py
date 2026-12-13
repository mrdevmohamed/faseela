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
  (#EBC156) in the sidebar, not from OCR and not from the window
  title (which never changes). The gold test must reject lapis
  (#0F196C) and the white step labels, and the row mapping must
  land on the right step for all eight pages. The detector scans
  the sidebar band for the gold bar and reads the row grid off the
  frame's own white label rows (measured fractions only as a
  fallback); the window rect is in root coordinates (xwin.py
  translates via XTranslateCoordinates — the reparented client's
  parent-relative attributes put the old single-column sample on
  the desktop, install-test run 47960479838). RealFrameTests pins
  this against that run's failing frame
  (tests/fixtures/welcome-sidebar.ppm.gz, a cropped sidebar strip
  of step-welcome-a.ppm): the old column x=113 sees no gold, the
  fixed detector reports Welcome, and moving the bar to the Users
  row reports Users.
* Guest-script shipping: xwin.py / xtest.py are base64'd in 1000-char
  chunks over the serial console (a single echo longer than the tty
  input buffer is truncated). The chunks must reassemble exactly.
* Failure regexes: the install is failed fast on Calamares log lines
  proven in the manual test (F6 unpackfs do_count, P1 "no kernel in
  /boot", F7 rsync) — but a regex that also matches a success line
  would fail a good install.
* Click targets: the "Erase disk" radio and the Users name field
  are read off the live frame, not calibrated on one window — the
  wizard pages reflow with the window height, so the manual test's
  fractions (radio (0.202, 0.386), name field (0.295, 0.158) on a
  1024x570 window) missed on the CI window and run 47971447884
  clicked (335,367) at empty space, registering no partitioning
  choice. EraseRadioTests / UsersFieldTests pin the detectors
  against the real frames (the radio strip of
  step-partitions-b.ppm, the name-field strip of the manual Users
  screenshot): the fixed target lands ON the radio / inside the
  field, the old target does NOT, and the measured CI fractions
  survive only as fallbacks.
* Plan detection: the "After:" plan bar is a long segmented bar
  (red on BIOS; small red EFI + large orange root on UEFI), not an
  OCR substring — run 47985126246 clicked the detected radio and
  the bar rendered, but tesseract never returned "After:" and the
  run failed at exactly that check. AfterPlanTests pins the pixel
  detector against the real frames (the plan strip of
  erase-check.ppm and the no-plan strip of step-partitions-b.ppm
  from the same run): the bar is found on the former and absent on
  the latter, and the walk test proves the walk reaches the install
  with the real plan frame even when OCR returns nothing for it.
  The Summary check's log fallback (InstallChoice Config::Erase in
  the Calamares log) is pinned the same way: OCR without the
  keyword passes when the log has the choice, and fails the walk
  when neither has it.
* Install confirmation: Alt+I on the Summary page opens the
  "Continue with Installation?" dialog and the sidebar stays on
  Summary while it is up — run 47996620026 waited 180 s for the
  Install highlight and never reached the confirm. ConfirmDialogTests
  pins the pixel detector against the real frames (the dialog strip
  of step-install-b.ppm and the no-dialog strip of step-summary-b.ppm
  from the same run): the title bar is found on the former and absent
  on the latter, and the walk test proves the walk confirms the dialog
  and reaches the install instead of timing out — while the walk
  without a dialog still reaches the install without pressing Enter.
* Wizard walk: the Users form is filled by Tab navigation after one
  XTEST click + a 15 s wait (typing too soon races the serial proxy
  and garbles the form, proven live). The test pins the exact
  key/type sequence and that the walk advances through all six
  pages to the install — and that, given the real Partitions and
  Users frames, the two clicks land on the detected radio and
  field, not on the old fractions.
* Wait-install: success is Finish with no log failure; a log failure
  must fail fast instead of waiting out the 45 min timeout.
* Greeter login as the installed user: the live flow logs in
  passwordless `live` with a held Enter — the installed flow types
  a username + password at the LightDM greeter and waits for a
  loginctl session for that user on seat0.
* Disk login: the disk phase must log in on the serial console as
  the installed user (test/test), not the live user — run
  48130405799 typed `live` at the installed prompt, where no
  `live` user exists (#338 removed it), and agetty timed out
  waiting for a password the driver never sent.
* Plan matrix: the workflow's plan job builds the matrix from the
  artifacts the ISO build run really holds (same Bug-1 regression
  shape as gui-test.yml: a partial run must not produce jobs that
  die at download-artifact).
"""
from __future__ import annotations

import base64
import gzip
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
        r"python3 - \"\$INPUT_FLAVORS\" \"\$PRESENT\" \"\$INPUT_FIRMWARE\" >> \"\$GITHUB_OUTPUT\" <<'PY'\n(.*?)\n          PY",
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

    def __init__(self, run_script=None, tmp=None, ppm=None,
                 ppm_by_shot=None):
        self.commands: list[str] = []
        self.checks: list[dict] = []
        self.shots: list[str] = []
        self.keys: list[str] = []
        self.key_holds: list[tuple[str, int]] = []
        self.typed: list[str] = []
        self.out = Path(tmp or tempfile.mkdtemp())
        self._run_script = list(run_script or [])
        self._proc = None
        self._ppm = ppm  # bytes of a synthetic PPM, written by shot()
        # Per-shot PPMs, by shot name (falls back to self._ppm).
        self._ppm_by_shot = ppm_by_shot or {}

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
        ppm = self._ppm_by_shot.get(name, self._ppm)
        if ppm is not None:
            (self.out / f"{name}.ppm").write_bytes(ppm)
        return {"distinct": 50, "black_pct": 5}

    def sendkey(self, key, hold_ms=500):
        self.keys.append(key)
        self.key_holds.append((key, hold_ms))

    def type_text(self, text):
        self.typed.append(text)

    def check(self, name, ok, detail=""):
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})


def make_ppm(step: int | None, labels: bool = True) -> bytes:
    """A synthetic 1280x800 P6 screendump: lapis background, a gold
    band across the sidebar band at the given wizard step's row, and
    (unless labels=False) white label stubs at the other seven rows
    — the layout the detector reads off a real frame (first row
    0.19, step 0.075 of the WIN rect). None = no highlight, e.g. a
    stale frame. The active row's band carries a dark text stub in
    its middle, like the real frame's dark label on gold, so the
    gold fraction dips mid-bar and the run merge is exercised."""
    w, h = 1280, 800
    lapis = bytes((15, 25, 108))
    gold = bytes((235, 193, 86))
    white = bytes((255, 255, 255))
    dark = bytes((15, 25, 108))
    data = bytearray(lapis * (w * h))
    if step is not None:
        x0 = WIN["x"] + int(0.02 * WIN["w"])
        x1 = WIN["x"] + int(0.18 * WIN["w"])
        for i in range(len(install.WIZARD_STEPS)):
            centre = WIN["y"] + int((0.19 + 0.075 * i) * WIN["h"])
            if i == step:
                for y in range(centre - 19, centre + 20):
                    for x in range(x0, x1 + 1):
                        off = (y * w + x) * 3
                        data[off:off + 3] = gold
                for y in range(centre - 5, centre + 5):
                    for x in range(x0 + 52, x0 + 152):
                        off = (y * w + x) * 3
                        data[off:off + 3] = dark
            elif labels:
                for y in range(centre - 4, centre + 5):
                    for x in range(x0 + 37, x0 + 77):
                        off = (y * w + x) * 3
                        data[off:off + 3] = white
    return b"P6\n1280 800\n255\n" + bytes(data)


def paste_strip(fixture: Path, strip_x: int, strip_y: int) -> bytes:
    """Paste a cropped strip fixture onto a lapis 1280x800 canvas at
    its real coordinates, returning full-frame PPM bytes — the same
    construction RealFrameTests._canvas uses, without the bar swap."""
    raw = gzip.decompress(fixture.read_bytes())
    header, pixels = raw.split(b"255\n", 1)
    sw, sh = (int(v) for v in header.split()[1:3])
    w, h = 1280, 800
    canvas = bytearray(bytes((15, 25, 108)) * (w * h))
    for y in range(sh):
        off = ((strip_y + y) * w + strip_x) * 3
        canvas[off:off + sw * 3] = pixels[y * sw * 3:(y + 1) * sw * 3]
    return b"P6\n1280 800\n255\n" + bytes(canvas)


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
        # wins. The detector reads its row grid off the frame, so it
        # works with either rect — the pick only needs to be the
        # installer window, not one particular rect.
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

    def test_fallback_fractions_map_without_labels(self):
        # With no white labels to read a grid from, the detector
        # falls back to the fractions measured on the real frames
        # (first row 0.19, step 0.075 of the client rect) — all
        # eight steps must still map.
        for i, step in enumerate(install.WIZARD_STEPS):
            with self.subTest(step=step):
                vm = FakeVM(ppm=make_ppm(i, labels=False))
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


class RealFrameTests(unittest.TestCase):
    """Regression against the real failing frame of install-test run
    47960479838 (ISO build 47954809093, head f34014a): the verdict
    said "sidebar never showed Welcome" while the screenshot proves
    Welcome was reached. The fixture is a cropped sidebar strip of
    step-welcome-a.ppm (x 140..320, y 160..690), pasted onto a
    lapis 1280x800 canvas at its real coordinates; the window is
    mocked to the real client rect (128,167,1024,520)."""

    FIXTURE = REPO / "tests" / "fixtures" / "welcome-sidebar.ppm.gz"
    STRIP_X, STRIP_Y = 140, 160
    REAL_WIN = {"xid": "400001", "w": 1024, "h": 520, "x": 128, "y": 167,
                "map": 2, "name": "Faseela Installer (as superuser)"}
    # The gold bar's rows in the strip (abs y 247..285) and the
    # Users row's rows (abs y 405..443); both 39 px tall.
    BAR_ROWS = (247 - STRIP_Y, 285 - STRIP_Y)
    USERS_ROWS = (405 - STRIP_Y, 443 - STRIP_Y)

    def _canvas(self, swap_bar: bool = False) -> bytes:
        raw = gzip.decompress(self.FIXTURE.read_bytes())
        header, pixels = raw.split(b"255\n", 1)
        sw, sh = (int(v) for v in header.split()[1:3])
        strip = bytearray(pixels)
        if swap_bar:
            row = sw * 3
            b0, b1 = self.BAR_ROWS[0] * row, (self.BAR_ROWS[1] + 1) * row
            u0, u1 = self.USERS_ROWS[0] * row, (self.USERS_ROWS[1] + 1) * row
            bar, users = bytes(strip[b0:b1]), bytes(strip[u0:u1])
            strip[b0:b1] = users
            strip[u0:u1] = bar
        w, h = 1280, 800
        canvas = bytearray(bytes((15, 25, 108)) * (w * h))
        for y in range(sh):
            off = ((self.STRIP_Y + y) * w + self.STRIP_X) * 3
            canvas[off:off + sw * 3] = strip[y * sw * 3:(y + 1) * sw * 3]
        return b"P6\n1280 800\n255\n" + bytes(canvas)

    def _step_on_canvas(self, ppm: bytes) -> str | None:
        vm = FakeVM(ppm=ppm)
        with mock.patch.object(install, "calamares_window",
                               return_value=dict(self.REAL_WIN)):
            return install._sidebar_step_from_shot(vm, "s")

    def test_real_welcome_frame_reports_welcome(self):
        self.assertEqual(self._step_on_canvas(self._canvas()), "Welcome")

    def test_bar_moved_to_users_reports_users(self):
        # The same real frame with the gold bar swapped onto the
        # Users row must report Users — the detector reads the
        # frame, it does not hardcode the Welcome row.
        self.assertEqual(self._step_on_canvas(self._canvas(swap_bar=True)),
                         "Users")

    def test_old_column_sees_no_gold_on_real_frame(self):
        # The regression's mechanism, pinned: the old detector
        # sampled column x=113 (the reparented client's parent-
        # relative x=11 + 10% of 1024) — left of the window, which
        # starts at x=128 — and saw lapis throughout, while the
        # gold bar sits at x=129..318.
        ppm = self._canvas()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "real.ppm"
            p.write_bytes(ppm)
            parsed = install._read_ppm(p)
        assert parsed is not None
        old_col = sum(1 for y in range(167, 687)
                      if install._is_gold(install._ppm_pixel(parsed, 113, y)))
        band = sum(1 for y in range(167, 687)
                   if install._is_gold(install._ppm_pixel(parsed, 230, y)))
        self.assertEqual(old_col, 0)
        self.assertGreater(band, 0)


class EraseRadioTests(unittest.TestCase):
    """Regression against the real failing frame of install-test run
    47971447884 (ISO build 47965838664, head 911e6d2): the wizard
    reached Partitions but the harness clicked (335,367) — empty
    space on the 1024x520 CI window — and no partitioning choice was
    ever registered ("No partitioning choice has been made yet").
    The fixture is a cropped strip of step-partitions-b.ppm
    (x 300..400, y 200..320), pasted onto a lapis 1280x800 canvas
    at its real coordinates; the window is the real client rect
    (129,167,1024,520). The two rings are Erase (334,237) and
    Replace (334,296)."""

    FIXTURE = REPO / "tests" / "fixtures" / "partitions-radios.ppm.gz"
    STRIP_X, STRIP_Y = 300, 200
    REAL_WIN = {"xid": "400001", "w": 1024, "h": 520, "x": 129, "y": 167,
                "map": 2, "name": "Faseela Installer (as superuser)"}
    # The manual frame's window (128,167,1024,520): the Partitions
    # page there has three choices; the fixture is a strip of
    # shot-a3-3.ppm (x 300..400, y 200..480), which holds the
    # Alongside (338,241) and Replace (338,300) rings plus the
    # "Encrypt system" checkbox at (338,455) — Erase is not rendered
    # there because a choice was already made.
    CHECKBOX_FIXTURE = (REPO / "tests" / "fixtures"
                        / "partitions-checkbox.ppm.gz")
    MANUAL_WIN = {"xid": "400001", "w": 1024, "h": 520, "x": 128, "y": 167,
                  "map": 2, "name": "Faseela Installer (as superuser)"}

    def _parsed_canvas(self, fixture, strip_x, strip_y):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "frame.ppm"
            p.write_bytes(paste_strip(fixture, strip_x, strip_y))
            return install._read_ppm(p)

    def test_real_ci_frame_finds_both_rings_erase_on_top(self):
        ppm = self._parsed_canvas(self.FIXTURE, self.STRIP_X, self.STRIP_Y)
        assert ppm is not None
        self.assertEqual(install._radio_rings(ppm, self.REAL_WIN),
                         [(334, 237), (334, 296)])
        self.assertEqual(install._find_erase_radio(ppm, self.REAL_WIN),
                         (334, 237))

    def test_old_click_is_not_on_any_ring(self):
        # The regression's mechanism, pinned: the old target
        # (335,367) is 130 px below the Erase ring — empty space on
        # the CI window — so the click registered no choice.
        ppm = self._parsed_canvas(self.FIXTURE, self.STRIP_X, self.STRIP_Y)
        assert ppm is not None
        rings = install._radio_rings(ppm, self.REAL_WIN)
        self.assertTrue(rings)
        self.assertTrue(all(abs(367 - cy) > 20 for _, cy in rings))

    def test_no_rings_on_welcome_frame(self):
        # The ring detector is Partitions-page-specific: on the
        # Welcome frame the radio strip holds only lapis.
        ppm = self._parsed_canvas(RealFrameTests.FIXTURE,
                                  RealFrameTests.STRIP_X,
                                  RealFrameTests.STRIP_Y)
        assert ppm is not None
        self.assertEqual(install._radio_rings(ppm, self.REAL_WIN), [])
        self.assertIsNone(install._find_erase_radio(ppm, self.REAL_WIN))

    def test_manual_frame_finds_rings_and_rejects_checkbox(self):
        # Alongside and Replace are found; the "Encrypt system"
        # checkbox (a 14 px square whose top edge is a straight run,
        # not a circle arc) is rejected.
        ppm = self._parsed_canvas(self.CHECKBOX_FIXTURE,
                                  self.STRIP_X, self.STRIP_Y)
        assert ppm is not None
        rings = install._radio_rings(ppm, self.MANUAL_WIN)
        self.assertEqual(rings, [(338, 241), (338, 300)])
        self.assertTrue(all(abs(455 - cy) > 20 for _, cy in rings))

    def test_fallback_fraction_lands_on_detected_ring(self):
        # The measured CI fraction is a sane fallback: it lands
        # within 3 px of the detected Erase ring.
        ppm = self._parsed_canvas(self.FIXTURE, self.STRIP_X, self.STRIP_Y)
        assert ppm is not None
        detected = install._find_erase_radio(ppm, self.REAL_WIN)
        assert detected is not None
        fx = self.REAL_WIN["x"] + int(
            install._ERASE_RADIO_FRAC[0] * self.REAL_WIN["w"])
        fy = self.REAL_WIN["y"] + int(
            install._ERASE_RADIO_FRAC[1] * self.REAL_WIN["h"])
        self.assertLessEqual(abs(fx - detected[0]), 3)
        self.assertLessEqual(abs(fy - detected[1]), 3)

    def test_finders_return_none_without_a_frame(self):
        self.assertIsNone(install._find_erase_radio(None, self.REAL_WIN))
        self.assertIsNone(install._find_users_name_field(None, self.REAL_WIN))


class AfterPlanTests(unittest.TestCase):
    """Regression against the real failing frame of install-test run
    47985126246 (ISO build 47978024636, head 21749c4): the wizard
    reached Partitions, the Erase radio was detected and clicked at
    (334,237), the "After:" plan rendered (red bar, "Faseela,
    12.00 GiB ext4", bootloader line, Next enabled) and the
    Calamares log recorded InstallChoice Config::Erase "erase" —
    but the harness reported "no 'After:' plan" because it gated on
    tesseract OCR returning the literal string "After:". The
    fixtures are cropped strips of erase-check.ppm (plan present)
    and step-partitions-b.ppm from the same run (before the click:
    no plan) (x 320..1160, y 420..600), pasted onto a lapis
    1280x800 canvas at their real coordinates; the window is the
    real client rect (129,167,1024,520)."""

    PLAN_FIXTURE = REPO / "tests" / "fixtures" / "partitions-after-plan.ppm.gz"
    # UEFI variant: strip of erase-check.ppm from run 49095090077
    # (ISO 49089391320), same crop/coords. The plan bar there is a
    # 31 px red EFI segment + 722 px orange Faseela segment; the
    # red-only detector reported no plan on runs 49093621618 and
    # 49095090077 although Erase was selected and Next enabled.
    UEFI_PLAN_FIXTURE = (REPO / "tests" / "fixtures"
                         / "partitions-after-plan-uefi.ppm.gz")
    NO_PLAN_FIXTURE = REPO / "tests" / "fixtures" / "partitions-no-plan.ppm.gz"
    STRIP_X, STRIP_Y = 320, 420
    REAL_WIN = {"xid": "400001", "w": 1024, "h": 520, "x": 129, "y": 167,
                "map": 2, "name": "Faseela Installer (as superuser)"}

    def _parsed_canvas(self, fixture):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "frame.ppm"
            p.write_bytes(paste_strip(fixture, self.STRIP_X, self.STRIP_Y))
            return install._read_ppm(p)

    def test_real_frame_reports_plan_bar(self):
        ppm = self._parsed_canvas(self.PLAN_FIXTURE)
        assert ppm is not None
        self.assertEqual(install._after_plan_bar(ppm, self.REAL_WIN),
                         (381, 1143, 550, 579))

    def test_uefi_frame_reports_plan_bar(self):
        ppm = self._parsed_canvas(self.UEFI_PLAN_FIXTURE)
        assert ppm is not None
        # Bottom clipped by the strip (ends y=600; the live bar
        # runs to y=610).
        self.assertEqual(install._after_plan_bar(ppm, self.REAL_WIN),
                         (388, 1142, 581, 600))

    def test_uefi_segments_read_as_one_run(self):
        # The mechanism, pinned: on the UEFI frame the red EFI
        # segment alone is 31 px (why the red-only detector
        # missed), but red+orange read as one 755 px run; the
        # gold sidebar highlight is not a plan segment.
        ppm = self._parsed_canvas(self.UEFI_PLAN_FIXTURE)
        assert ppm is not None
        x0 = self.REAL_WIN["x"] + int(0.19 * self.REAL_WIN["w"])
        x1 = self.REAL_WIN["x"] + self.REAL_WIN["w"] - 1
        self.assertGreaterEqual(
            install._longest_plan_run(ppm, 590, x0, x1)[1],
            int(0.5 * self.REAL_WIN["w"]))
        self.assertTrue(install._is_plan_segment((192, 57, 43)))
        self.assertTrue(install._is_plan_segment((243, 156, 31)))
        self.assertFalse(install._is_plan_segment((235, 193, 86)))

    def test_pre_click_frame_reports_no_plan(self):
        ppm = self._parsed_canvas(self.NO_PLAN_FIXTURE)
        assert ppm is not None
        self.assertIsNone(install._after_plan_bar(ppm, self.REAL_WIN))

    def test_no_frame_is_none(self):
        self.assertIsNone(install._after_plan_bar(None, self.REAL_WIN))

    def test_plan_runs_separate_plan_from_noise(self):
        # The regression's mechanism, pinned: the plan bar's rows
        # each hold a plan run of ~760 px (>= half the window width),
        # while the no-plan strip holds no plan run longer than 1 px
        # (the red "delete" in the Erase description sits outside
        # the strip; the "Current:" bar is dark gray, not red).
        ppm = self._parsed_canvas(self.PLAN_FIXTURE)
        assert ppm is not None
        x0 = self.REAL_WIN["x"] + int(0.19 * self.REAL_WIN["w"])
        x1 = self.REAL_WIN["x"] + self.REAL_WIN["w"] - 1
        self.assertGreaterEqual(
            install._longest_plan_run(ppm, 552, x0, x1)[1],
            int(0.5 * self.REAL_WIN["w"]))
        ppm = self._parsed_canvas(self.NO_PLAN_FIXTURE)
        assert ppm is not None
        longest = max(install._longest_plan_run(ppm, y, x0, x1)[1]
                      for y in range(self.REAL_WIN["y"],
                                     self.REAL_WIN["y"] + self.REAL_WIN["h"]))
        self.assertLess(longest, 50)


class ConfirmDialogTests(unittest.TestCase):
    """Regression against the real failing frame of install-test run
    47996620026 (ISO build 47991700059, head 1ed1529): Alt+I opened
    the "Continue with Installation?" dialog and the sidebar stayed
    on Summary, so the old code waited 180 s for the Install
    highlight and never reached the confirm. The fixtures are
    cropped strips of step-install-b.ppm (dialog up) and
    step-summary-b.ppm from the same run (before Alt+I: no dialog)
    (x 380..900, y 355..395), pasted onto a lapis 1280x800 canvas
    at their real coordinates; the window is the real client rect
    (129,167,1024,520)."""

    FIXTURE = REPO / "tests" / "fixtures" / "install-confirm-dialog.ppm.gz"
    NO_DIALOG_FIXTURE = (REPO / "tests" / "fixtures"
                         / "install-confirm-no-dialog.ppm.gz")
    STRIP_X, STRIP_Y = 380, 355
    REAL_WIN = {"xid": "400001", "w": 1024, "h": 520, "x": 129, "y": 167,
                "map": 2, "name": "Faseela Installer (as superuser)"}

    def _parsed_canvas(self, fixture):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "frame.ppm"
            p.write_bytes(paste_strip(fixture, self.STRIP_X, self.STRIP_Y))
            return install._read_ppm(p)

    def test_real_frame_reports_dialog(self):
        ppm = self._parsed_canvas(self.FIXTURE)
        assert ppm is not None
        self.assertEqual(install._confirm_dialog(ppm, self.REAL_WIN),
                         (380, 890, 362, 386))

    def test_summary_frame_reports_no_dialog(self):
        # The same strip region on the dialog-free Summary frame
        # holds only text rows — the detector must not fire there.
        ppm = self._parsed_canvas(self.NO_DIALOG_FIXTURE)
        assert ppm is not None
        self.assertIsNone(install._confirm_dialog(ppm, self.REAL_WIN))

    def test_no_frame_is_none(self):
        self.assertIsNone(install._confirm_dialog(None, self.REAL_WIN))

    def test_title_bar_margin_is_pinned(self):
        # The regression's mechanism, pinned: the dialog's title
        # bar holds >= 250 near-black pixels on each of its 25 rows
        # (threshold: 15% of the window width = 153), while the
        # no-dialog strip holds at most 56 on any row in the scan
        # band — so the threshold sits between the two with margin
        # on both sides.
        ppm = self._parsed_canvas(self.FIXTURE)
        assert ppm is not None
        x0 = self.REAL_WIN["x"] + int(0.19 * self.REAL_WIN["w"])
        x1 = self.REAL_WIN["x"] + self.REAL_WIN["w"] - 1
        quietest = min(install._dark_pixel_span(ppm, y, x0, x1)[2]
                       for y in range(362, 387))
        self.assertGreaterEqual(quietest, 250)
        self.assertGreaterEqual(
            quietest, int(install._CONFIRM_DARK_FRAC
                          * self.REAL_WIN["w"]))
        ppm = self._parsed_canvas(self.NO_DIALOG_FIXTURE)
        assert ppm is not None
        y0 = self.REAL_WIN["y"] + int(
            install._CONFIRM_SCAN_Y0_FRAC * self.REAL_WIN["h"])
        y1 = self.REAL_WIN["y"] + int(
            install._CONFIRM_SCAN_Y1_FRAC * self.REAL_WIN["h"])
        busiest = max(install._dark_pixel_span(ppm, y, x0, x1)[2]
                      for y in range(y0, y1 + 1))
        self.assertLess(busiest, 100)
        self.assertLess(
            busiest, int(install._CONFIRM_DARK_FRAC
                         * self.REAL_WIN["w"]))


class UsersFieldTests(unittest.TestCase):
    """The Users name field on the real frame: the manual test's
    shot-a3-4.ppm has the 1024x520 window at (129,171), and the
    name field box is x 334..531, y 211..232 — centre (432,221).
    The old fraction (0.295, 0.158) clicked (431,249), 28 px below
    the field, on the login label. The fixture is a cropped strip
    of that screenshot (x 320..560, y 180..245), pasted onto a lapis
    1280x800 canvas at its real coordinates."""

    FIXTURE = REPO / "tests" / "fixtures" / "users-name-field.ppm.gz"
    STRIP_X, STRIP_Y = 320, 180
    REAL_WIN = {"xid": "400001", "w": 1024, "h": 520, "x": 129, "y": 171,
                "map": 2, "name": "Faseela Installer (as superuser)"}

    def _parsed_canvas(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "frame.ppm"
            p.write_bytes(paste_strip(self.FIXTURE, self.STRIP_X,
                                      self.STRIP_Y))
            return install._read_ppm(p)

    def test_real_frame_finds_name_field(self):
        ppm = self._parsed_canvas()
        assert ppm is not None
        self.assertEqual(install._users_field_box(ppm, self.REAL_WIN),
                         (334, 531, 211, 232))
        self.assertEqual(install._find_users_name_field(ppm, self.REAL_WIN),
                         (432, 221))

    def test_old_click_is_outside_the_field_box(self):
        # The regression's mechanism, pinned: the old target
        # (431,249) is below the field box (bottom y=232).
        ppm = self._parsed_canvas()
        assert ppm is not None
        box = install._users_field_box(ppm, self.REAL_WIN)
        assert box is not None
        x0, x1, y0, y1 = box
        self.assertFalse(x0 <= 431 <= x1 and y0 <= 249 <= y1)

    def test_no_field_on_welcome_frame(self):
        # The field detector is Users-page-specific: on the Welcome
        # frame the content area holds no pure-white field.
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "frame.ppm"
            p.write_bytes(paste_strip(RealFrameTests.FIXTURE,
                                      RealFrameTests.STRIP_X,
                                      RealFrameTests.STRIP_Y))
            ppm = install._read_ppm(p)
        assert ppm is not None
        self.assertIsNone(install._users_field_box(ppm, self.REAL_WIN))
        self.assertIsNone(
            install._find_users_name_field(ppm, self.REAL_WIN))

    def test_fallback_fraction_lands_inside_the_field_box(self):
        ppm = self._parsed_canvas()
        assert ppm is not None
        box = install._users_field_box(ppm, self.REAL_WIN)
        assert box is not None
        x0, x1, y0, y1 = box
        fx = self.REAL_WIN["x"] + int(
            install._USERS_NAME_FRAC[0] * self.REAL_WIN["w"])
        fy = self.REAL_WIN["y"] + int(
            install._USERS_NAME_FRAC[1] * self.REAL_WIN["h"])
        self.assertTrue(x0 <= fx <= x1 and y0 <= fy <= y1)


class GuestScriptTests(unittest.TestCase):
    def test_guest_sources_compile(self):
        for name, src in (("xwin", install.XWIN_SOURCE),
                          ("xtest", install.XTEST_SOURCE)):
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as tmp:
                    p = Path(tmp) / f"{name}.py"
                    p.write_text(src, encoding="utf-8")
                    py_compile.compile(str(p), doraise=True)

    def test_xwin_reports_root_coordinates(self):
        # XGetWindowAttributes x/y are parent-relative: the
        # reparented client reports its offset inside the marco
        # frame, which put the old sidebar sample on the desktop.
        # The WIN line must print the XTranslateCoordinates result.
        self.assertIn("XTranslateCoordinates", install.XWIN_SOURCE)
        self.assertIn("w, a.width, a.height, x, y, a.map_state,",
                      install.XWIN_SOURCE)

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
        # Seven values: the confirm step polls wizard_step once
        # before the Install wait when no dialog is seen, so the
        # no-dialog path consumes "Install" twice (once in the
        # poll, once in the wait); the dialog path consumes it once.
        self.steps = iter(["Location", "Keyboard", "Partitions",
                           "Users", "Summary", "Install", "Install"])

    def _patch_wizard(self, vm, clicks=None, mock_plan=True,
                      ocr_overrides=None, wizard_step_fn=None):
        if wizard_step_fn is None:
            def wizard_step(vm_, label="wizard"):
                return next(self.steps)
        else:
            wizard_step = wizard_step_fn
        # The walk no longer OCRs the "After:" check (it reads the
        # plan bar off the frame), so no erase-check entry: only the
        # Summary OCR remains.
        ocr = {"summary": "This is an overview\nErase disk\n"}
        if ocr_overrides:
            ocr.update(ocr_overrides)

        def xtest_click(vm_, x, y):
            if clicks is not None:
                clicks.append((x, y))
            return "xtest click 335,360 x1 -> pointer root=335,360"

        patches = [
            mock.patch.object(install, "wizard_step",
                              side_effect=wizard_step),
            mock.patch.object(install, "ocr_text",
                              side_effect=lambda v, n: ocr.get(n, "")),
            mock.patch.object(install, "calamares_window",
                              return_value=dict(WIN)),
            mock.patch.object(install, "xtest_click",
                              side_effect=xtest_click),
            mock.patch.object(install.time, "sleep", lambda s: None),
        ]
        if mock_plan:
            patches.append(mock.patch.object(
                install, "_after_plan_bar",
                return_value=(381, 1143, 550, 579)))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_full_walk_reaches_install(self):
        # The walk takes the dialog path here: the real dialog
        # frame is the install-confirm shot, so the confirm step
        # finds the dialog and presses Enter (Install Now is the
        # focused default) before waiting for Install.
        vm = FakeVM(ppm_by_shot={
            "install-confirm": paste_strip(
                ConfirmDialogTests.FIXTURE,
                ConfirmDialogTests.STRIP_X,
                ConfirmDialogTests.STRIP_Y)})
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

    def test_wizard_mnemonics_use_a_short_hold(self):
        # Regression: run 48110295034 — the 500 ms Alt+N hold sat
        # exactly on MATE's 500 ms key-repeat delay
        # (org.mate.peripherals-keyboard, repeat on), so one extra
        # Alt+N fired and the wizard overshot Location to Keyboard
        # before the Location wait ever saw Location. Mnemonics must
        # be sent with a hold far below the repeat delay.
        vm = FakeVM()
        self._patch_wizard(vm)
        self.assertTrue(install.walk_wizard(vm))
        mnemonics = [(k, h) for k, h in vm.key_holds
                     if k in ("alt-n", "alt-i")]
        self.assertTrue(mnemonics)
        for key, hold in mnemonics:
            self.assertLess(hold, 500, key)
            self.assertEqual(hold, install._MNEMONIC_HOLD_MS, key)

    def test_install_confirm_dialog_must_be_confirmed(self):
        # The regression: run 47996620026 — Alt+I opened the
        # "Continue with Installation?" dialog and the sidebar
        # stayed on Summary, so a walk that waits for the Install
        # highlight first never gets there. The sidebar mock below
        # models the real behaviour: Summary while the dialog is up,
        # Install only once it is confirmed. With the real dialog
        # frame as the install-confirm shot the walk must confirm
        # the dialog (Enter) and then reach Install; the fake clock
        # keeps the test fast if the walk ever waits out a timeout
        # (the old code would burn the full 180 s here).
        clock = [0.0]

        def fake_sleep(s):
            clock[0] += s

        steps = iter(["Location", "Keyboard", "Partitions",
                      "Users", "Summary"])

        vm = FakeVM(ppm_by_shot={
            "partitions": paste_strip(EraseRadioTests.FIXTURE,
                                     EraseRadioTests.STRIP_X,
                                     EraseRadioTests.STRIP_Y),
            "erase-check": paste_strip(AfterPlanTests.PLAN_FIXTURE,
                                      AfterPlanTests.STRIP_X,
                                      AfterPlanTests.STRIP_Y),
            "users": paste_strip(UsersFieldTests.FIXTURE,
                                 UsersFieldTests.STRIP_X,
                                 UsersFieldTests.STRIP_Y),
            "install-confirm": paste_strip(
                ConfirmDialogTests.FIXTURE,
                ConfirmDialogTests.STRIP_X,
                ConfirmDialogTests.STRIP_Y)})

        def wizard_step(vm_, label="wizard"):
            if "ret" in vm.keys:
                return "Install"
            try:
                return next(steps)
            except StopIteration:
                return "Summary"

        self._patch_wizard(vm, mock_plan=False,
                           wizard_step_fn=wizard_step)
        with mock.patch.object(install.time, "sleep", fake_sleep), \
             mock.patch.object(install.time, "monotonic",
                               lambda: clock[0]):
            self.assertTrue(install.walk_wizard(vm))
        self.assertIn("ret", vm.keys)
        self.assertEqual(vm.keys.count("alt-i"), 1)
        self.assertTrue(all(c["ok"] for c in vm.checks),
                        [c for c in vm.checks if not c["ok"]])

    def test_walk_reaches_install_without_dialog(self):
        # The robustness branch: a future Calamares without the
        # confirmation dialog. No install-confirm fixture, so the
        # dialog detector sees nothing and the walk must still
        # reach Install — without pressing Enter for a dialog that
        # never appeared.
        vm = FakeVM()
        self._patch_wizard(vm)
        self.assertTrue(install.walk_wizard(vm))
        self.assertTrue(all(c["ok"] for c in vm.checks),
                        [c for c in vm.checks if not c["ok"]])
        self.assertEqual(vm.keys.count("alt-i"), 1)
        self.assertNotIn("ret", vm.keys)

    def test_walk_clicks_detected_targets(self):
        # The walk reads the Erase radio and the Users name field off
        # the live frame: with the real Partitions and Users canvases
        # as the shots, the clicks land on the detected (334,237)
        # and (432,221) — not on the fallback fractions, which on
        # this mocked 1024x570 window would click (333,218) and
        # (431,194).
        clicks: list[tuple[int, int]] = []
        vm = FakeVM(ppm_by_shot={
            "partitions": paste_strip(EraseRadioTests.FIXTURE,
                                     EraseRadioTests.STRIP_X,
                                     EraseRadioTests.STRIP_Y),
            "users": paste_strip(UsersFieldTests.FIXTURE,
                                 UsersFieldTests.STRIP_X,
                                 UsersFieldTests.STRIP_Y)})
        self._patch_wizard(vm, clicks)
        self.assertTrue(install.walk_wizard(vm))
        self.assertEqual(clicks, [(334, 237), (432, 221)])

    def test_walk_detects_plan_from_pixels_not_ocr(self):
        # The regression: run 47985126246 clicked the detected radio
        # and the plan rendered, but the old OCR substring check
        # missed it. With the real plan frame as the erase-check
        # shot and OCR returning nothing for it, the walk must still
        # reach the install — the pixel detector, not OCR, decides.
        clicks: list[tuple[int, int]] = []
        vm = FakeVM(ppm_by_shot={
            "partitions": paste_strip(EraseRadioTests.FIXTURE,
                                     EraseRadioTests.STRIP_X,
                                     EraseRadioTests.STRIP_Y),
            "erase-check": paste_strip(AfterPlanTests.PLAN_FIXTURE,
                                      AfterPlanTests.STRIP_X,
                                      AfterPlanTests.STRIP_Y),
            "users": paste_strip(UsersFieldTests.FIXTURE,
                                 UsersFieldTests.STRIP_X,
                                 UsersFieldTests.STRIP_Y)})
        self._patch_wizard(vm, clicks, mock_plan=False)
        self.assertTrue(install.walk_wizard(vm))
        self.assertEqual(clicks, [(334, 237), (432, 221)])

    def test_summary_falls_back_to_log_when_ocr_misreads(self):
        # OCR reads the Summary page but misses "Erase disk" (the
        # same misread class as the old "After:" check); the
        # Calamares log recorded the Erase choice, so the walk must
        # still reach the install.
        vm = FakeVM(run_script=[
            "06:24:08 [6]: InstallChoice Config::Erase \"erase\"\n"])
        self._patch_wizard(
            vm, ocr_overrides={"summary": "This is an overview\n"})
        self.assertTrue(install.walk_wizard(vm))

    def test_summary_without_plan_evidence_fails_the_walk(self):
        # OCR reads the Summary page without "Erase disk" and the
        # log has no Erase choice: positive evidence the plan is
        # absent, so the walk must stop instead of installing blind.
        vm = FakeVM()
        self._patch_wizard(
            vm, ocr_overrides={"summary": "This is an overview\n"})
        self.assertFalse(install.walk_wizard(vm))
        self.assertTrue(any(not c["ok"] for c in vm.checks))

    def test_stuck_page_fails_the_walk(self):
        vm = FakeVM()
        with mock.patch.object(install, "wizard_step",
                               return_value="Welcome"), \
             mock.patch.object(install, "wait_wizard_step",
                               return_value=False), \
             mock.patch.object(install.time, "sleep", lambda s: None):
            self.assertFalse(install.walk_wizard(vm))
        self.assertTrue(any(not c["ok"] for c in vm.checks))


class LaunchCalamaresTests(unittest.TestCase):
    def test_calamares_launched_with_qemu_boot_test(self):
        # Regression: run 48120558407 — the install completed but
        # the disk phase never saw a serial login prompt: finalize.sh
        # only adds console=ttyS0 to the installed grub.cfg when
        # FASEELA_QEMU_BOOT_TEST=1, and the driver never set it, so
        # the installed kernel booted with no serial console and
        # systemd never spawned serial-getty@ttyS0. The var must ride
        # along in the `doas env ... calamares` launch (doas strips
        # the session env — the driver already passes the GUI vars
        # this way).
        vm = FakeVM(run_script=["4755", "launched"])
        with mock.patch.object(install, "calamares_window",
                               return_value=dict(WIN)), \
             mock.patch.object(install, "wizard_step",
                               return_value="Welcome"), \
             mock.patch.object(install, "ocr_text", return_value=""), \
             mock.patch.object(install.time, "sleep", lambda s: None):
            self.assertTrue(install.launch_calamares(vm))
        launch = [c for c in vm.commands if "calamares -d" in c]
        self.assertEqual(len(launch), 1)
        self.assertIn("FASEELA_QEMU_BOOT_TEST=1", launch[0])


class DiskLoginTests(unittest.TestCase):
    def test_disk_login_uses_installed_user(self):
        # Regression: run 48130405799 — the disk phase called the
        # shared wait_login() with its live-session defaults, so it
        # typed `live` at the installed system's prompt; the
        # installed system has no `live` user (#338 removed it),
        # agetty asked for a password the driver never sent and
        # timed out after 60 s, and the shell-prompt wait expired
        # on a system that had booted fine. The disk phase must log
        # in as the installed user (INSTALL_USER / INSTALL_PASS,
        # as filled in the Users form).
        vm = FakeVM()
        with mock.patch.object(install._gui, "wait_login") as login:
            install.disk_login(vm, 300)
        login.assert_called_once_with(vm, 300, user=install.INSTALL_USER,
                                      password=install.INSTALL_PASS)


class InstalledEnvTests(unittest.TestCase):
    """The disk phase must run in-session checks under the installed
    user's runtime dir, not the live user's. Install-test run
    48137937901 failed audio + theme in the disk phase because the
    driver hardcoded /run/user/1000 (live, uid 1000) while Calamares
    creates `test` with uid 1001 (useradd without -u, live still
    exists at that point), so /run/user/1000 never exists on the
    installed system and dconf + pactl both fail there."""

    def test_resolves_installed_uid(self):
        vm = FakeVM(run_script=["1001\n"])
        env = install._installed_env(vm)
        self.assertIn("XDG_RUNTIME_DIR=/run/user/1001", env)
        self.assertIn("DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1001/bus",
                      env)
        self.assertEqual(vm.commands, ["id -u test"])

    def test_unparseable_uid_falls_back_to_live_env(self):
        vm = FakeVM(run_script=["garbage"])
        self.assertEqual(install._installed_env(vm), install.GUEST_ENV)


class PowerManagerProbeTests(unittest.TestCase):
    """`pgrep -x mate-power-manager` can never match: the name is 19
    characters and pgrep -x compares the 15-character comm (pgrep
    itself warns). Run 48137937901 failed this check on a healthy
    system for exactly this reason."""

    def test_probe_uses_pgrep_f_with_bracket(self):
        probe = install._power_manager_probe()
        self.assertIn("pgrep -f '[m]ate-power-manager'", probe)
        self.assertNotIn("pgrep -x mate-power-manager", probe)
        self.assertIn("pgrep -x upowerd", probe)


class TestInstalledTests(unittest.TestCase):
    """End-to-end disk phase with a healthy installed system: every
    in-session check must run under the installed user's env
    (/run/user/1001), and the power-manager probe must use pgrep -f."""

    def test_disk_checks_use_installed_uid_env(self):
        script = [
            "yes",  # loginctl: greeter session for test on seat0
            "1001\n",  # id -u test
            "",  # _set_screensaver gsettings
            "yes", "yes", "yes", "yes",  # session procs
            "AUDIO-OK",  # audio
            "'Faseela-Dark'\n'Faseela'\n",  # theme
            "",  # failed units: none
            "NM=active EN=enabled ND=inactive NDE=disabled",  # network
            "",  # Marco: no theme-load errors
            "'Faseela-Dark'\n",  # Marco theme setting
            "yes",  # power manager + upowerd
            "id: 'live': no such user\ntest",  # live removed
            "/boot/grub/grub.cfg\n/boot/vmlinuz\n/boot/initramfs.img",
            "layout:     us,ara",  # setxkbmap
        ]
        vm = FakeVM(run_script=script)
        with mock.patch.object(install.time, "sleep", lambda s: None):
            install.test_installed(vm)
        self.assertTrue(all(c["ok"] for c in vm.checks),
                        [c for c in vm.checks if not c["ok"]])
        session_cmds = [c for c in vm.commands
                        if "gsettings" in c or "pactl" in c
                        or "setxkbmap" in c]
        self.assertTrue(session_cmds)
        for cmd in session_cmds:
            self.assertIn("/run/user/1001", cmd, cmd)
            self.assertNotIn("/run/user/1000", cmd, cmd)
        probes = [c for c in vm.commands if "ate-power-manager" in c]
        self.assertEqual(len(probes), 1)
        self.assertIn("pgrep -f '[m]ate-power-manager'", probes[0])
        # Session-process probes must target the installed user:
        # session_procs_alive defaults to "live", which does not
        # exist on the installed system (run 49097372957, 33/34).
        proc_probes = [c for c in vm.commands if "pgrep -u" in c]
        self.assertEqual(len(proc_probes), 4)
        for cmd in proc_probes:
            self.assertIn("pgrep -u test -x", cmd, cmd)
            self.assertNotIn("pgrep -u live", cmd, cmd)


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

    def run_plan(self, requested, present, firmware="bios"):
        code = extract_plan_python()
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            summary.write_text("")
            env = {"GITHUB_STEP_SUMMARY": str(summary),
                   "PATH": "/usr/bin:/bin"}
            r = subprocess.run([sys.executable, "-c", code, requested,
                                present, firmware],
                               capture_output=True, text=True, env=env)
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


    def firmware_of(self, r):
        for line in r.stdout.splitlines():
            if line.startswith("matrix="):
                return [e["firmware"] for e in
                        json.loads(line[len("matrix="):])["include"]]
        return None

    def test_firmware_uefi_matrix(self):
        r = self.run_plan("iso-mate", "iso-mate", firmware="uefi")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-mate"])
        self.assertEqual(self.firmware_of(r), ["uefi"])

    def test_firmware_both_matrix(self):
        r = self.run_plan("iso-mate", "iso-mate", firmware="both")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.firmware_of(r), ["bios", "uefi"])

    def test_firmware_default_is_bios(self):
        r = self.run_plan("iso-mate", "iso-mate")
        self.assertEqual(self.firmware_of(r), ["bios"])

    def test_unknown_firmware_rejected(self):
        r = self.run_plan("iso-mate", "iso-mate", firmware="coreboot")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown firmware", r.stdout + r.stderr)


class OvmfTests(unittest.TestCase):
    """--firmware uefi OVMF lookup + VARS copy + UEFI boot check."""

    def test_env_override_wins(self):
        code, vars_ = install.resolve_ovmf(
            {"OVMF_CODE": "/x/CODE.fd", "OVMF_VARS": "/x/VARS.fd"},
            exists=lambda p: True)
        self.assertEqual((str(code), str(vars_)),
                         ("/x/CODE.fd", "/x/VARS.fd"))

    def test_env_override_missing_fails_loudly(self):
        with self.assertRaises(install.GuiTestError):
            install.resolve_ovmf({"OVMF_CODE": "/nope.fd"},
                                 exists=lambda p: False)

    def test_candidate_fallback(self):
        present = {"/usr/share/OVMF/OVMF_CODE.fd",
                   "/usr/share/OVMF/OVMF_VARS.fd"}
        code, vars_ = install.resolve_ovmf(
            {}, exists=lambda p: str(p) in present)
        self.assertEqual(str(code), "/usr/share/OVMF/OVMF_CODE.fd")
        self.assertEqual(str(vars_), "/usr/share/OVMF/OVMF_VARS.fd")

    def test_no_ovmf_anywhere_raises(self):
        with self.assertRaises(install.GuiTestError):
            install.resolve_ovmf({}, exists=lambda p: False)

    def test_vars_copy_beside_disk_fresh_each_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            template = Path(tmp) / "OVMF_VARS.fd"
            template.write_bytes(b"template")
            disk = Path(tmp) / "install-disk.qcow2"
            copy = install.prepare_ovmf_vars(template, disk)
            self.assertEqual(copy.name, "install-disk-ovmf-vars.fd")
            copy.write_bytes(b"stale nvram")
            again = install.prepare_ovmf_vars(template, disk)
            self.assertEqual(again.read_bytes(), b"template")

    def test_uefi_booted_check(self):
        vm = FakeVM(run_script=["efi-yes\n64"])
        install.uefi_booted_check(vm, "live session booted via UEFI")
        self.assertTrue(vm.checks[-1]["ok"])
        vm = FakeVM(run_script=["efi-no"])
        install.uefi_booted_check(vm, "live session booted via UEFI")
        self.assertFalse(vm.checks[-1]["ok"])


class WorkflowTests(unittest.TestCase):
    def test_workflow_triggers_and_job(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn('workflows: ["Build ISO (CD)"]', text)
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("iso_run_id:", text)
        self.assertIn("timeout-minutes: 240", text)
        self.assertIn("scripts/qemu-install-test.py", text)
        self.assertIn("install-test-${{ matrix.variant }}-${{ matrix.firmware }}", text)
        self.assertIn("--firmware", text)
        self.assertIn("firmware:", text)
        self.assertIn("Free disk space", text)
        self.assertIn("tesseract-ocr", text)
        self.assertIn("/dev/kvm", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
