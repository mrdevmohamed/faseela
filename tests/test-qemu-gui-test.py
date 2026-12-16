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
* Bug 6 (retest-13-firefox deep-dive, ISO 47746164748): Firefox does
  NOT freeze — two stacked input blockers. (a) The desktop
  screensaver grabs the keyboard after minutes idle (XGrabKeyboard
  -> AlreadyGrabbed, GetActive true, zero events in 30 s; deactivating
  restores input instantly). Disabling it only around the Firefox
  check is too late: the session idles for minutes before the check
  and a saver that already activated is not cleared by flipping the
  idle key — so the driver disables it at session start (both
  idle-activation-enabled AND lock-enabled) and deactivates any
  already-running saver before launching Firefox. (b) Firefox's
  first-run "Welcome to Firefox" modal eats all input until
  dismissed — the check now sends Enter (the modal's default
  Continue button) once the window maps, before Ctrl+T. (c) At
  768 MiB guest RAM Firefox thrashes on squashfs page faults (map
  ~7 min, startup never completes in 27 min); at 1280 MiB the
  thrash collapses (map ~4.5 min, startup completes) — the driver
  floors guest RAM at 1280 MiB (CI already runs at 2048).
* Bug 7 (live QEMU 2026-12-07): NetworkManager down while the
  internet works, and the GUI test passed anyway — failed_units()
  only flags units in a *failed* state, so a disabled/inactive NM
  is invisible to it (round-14 retest went 13/14 with NM broken).
  network_check() now asserts the intended stack per flavor: NM
  active + enabled and networkd inactive on desktops, networkd
  active on nogui.
* Bug 8 (install-test run 48130405799): wait_login() hardcoded the
  live user — the install test's disk phase called it on the
  installed system, where no `live` user exists (#338 removed it),
  so agetty asked for a password the driver never sent and timed
  out after 60 s. wait_login() now takes user/password (defaults:
  live, passwordless) and fails fast on "Login incorrect".
* Bug 9 (gui-test run 48445777152, iso-gnome): the first check failed
  even though GDM was active — `greeter: gdm active` saw `D\n\nactive`
  instead of `active`. The serial terminal re-renders the long echoed
  command (cursor movements + 80-col wrap), so after strip_ansi the
  echo spans several leading lines; the old skip only dropped line 0.
  VM.run() now accumulates stripped leading lines while they extend
  the sent line (stripping a leading shell prompt from line 0) and
  drops a re-rendered duplicate of the echo's tail.
* Bug 10 (gui-test run 48449549073, iso-gnome): `greeter paints`
  PASSED on a frame that was 98.1% black with 2 distinct colours —
  a black screen with sparse kernel text, while GDM had never
  painted. The old rule (distinct >= 2 and black < 99%) cannot tell
  a dead screen from a greeter. is_painted() now also requires a
  real non-black share (black < 90%), and the greeter checks use
  is_greeter_painted(), which additionally requires >= 10 distinct
  colours (a painted greeter has ~40+; kernel text has 2). The
  desktop keeps the looser rule: a flat-lapis Sway desktop
  legitimately has only 2-3 colours.
* Bug 11 (gui-test run 48563325529, iso-kde): the driver misjudged a
  DEAD session as alive. `session_procs_alive` ran an unfiltered
  `pgrep -x kwin_wayland`, which matched the GREETER's compositor
  (user sddm) after the live session died, and `kde_wayland_display`
  fell back to wayland-0 — the greeter's socket — so the Dolphin /
  Konsole / Firefox launches ran against a display the live user
  cannot reach and each burned its whole 600 s wait. The probe now
  scopes to the session user (`pgrep -u live`), `kde_wayland_display`
  returns "" when no live compositor exists, and
  `launch_wayland_app` fails fast on an empty display.
"""
from __future__ import annotations

import importlib.util
import itertools
import json
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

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
        self.typed: list[str] = []
        self.clicks: list[tuple[int, int]] = []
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
        return True, {"distinct": 42, "dominant_pct": 35, "black_pct": 12}, label

    def shot(self, name):
        self.shots.append(name)
        return {"distinct": 42, "black_pct": 12}

    def sendkey(self, key, hold_ms=500):
        self.keys.append(key)

    def type_text(self, text):
        self.typed.append(text)

    def mouse_click(self, x, y):
        self.clicks.append((x, y))

    def check(self, name, ok, detail=""):
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})


class BlackThenPaintedVM(FakeVM):
    """FakeVM whose first idle-poll frame is solid black (the
    screensaver activated) and every later frame is painted."""

    def shot(self, name):
        self.shots.append(name)
        if name == "idle-poll":
            return {"distinct": 1, "black_pct": 100.0}
        return {"distinct": 42, "black_pct": 12}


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
        ok, detail = driver.session_procs_alive(vm, ["~cinnamon-session-binary"],
                                                wait=0)
        self.assertFalse(ok)
        self.assertIn("pgrep -u live -f '[c]innamon-session-binary'",
                      vm.commands[0])
        self.assertNotIn("'cinnamon-session-binary'", vm.commands[0])

    def test_session_procs_alive_exact_match_unchanged(self):
        vm = FakeVM(run_script=["yes"])
        ok, _ = driver.session_procs_alive(vm, ["cinnamon"], wait=0)
        self.assertTrue(ok)
        self.assertIn("pgrep -u live -x cinnamon", vm.commands[0])

    def test_session_procs_alive_scoped_to_session_user(self):
        # gui-test 48563325529: the greeter runs the same compositor
        # as another user (SDDM's kwin_wayland), so an unfiltered
        # pgrep passed on a dead session. The probe must scope to the
        # session user, and the caller can override it.
        vm = FakeVM(run_script=["yes"])
        ok, _ = driver.session_procs_alive(vm, ["kwin_wayland"], wait=0)
        self.assertTrue(ok)
        self.assertIn("pgrep -u live -x kwin_wayland", vm.commands[0])
        vm = FakeVM(run_script=["yes"])
        ok, _ = driver.session_procs_alive(vm, ["kwin_wayland"], wait=0,
                                           user="sddm")
        self.assertTrue(ok)
        self.assertIn("pgrep -u sddm -x kwin_wayland", vm.commands[0])
        self.assertNotIn("pgrep -u live", vm.commands[0])


class SessionProcsRetryTests(unittest.TestCase):
    """Bug 5b (run 47751828821): the session-process check sampled
    once, 1 s after "desktop paints", but xfdesktop spawns ~64 s
    after session start under TCG — the last session component. The
    check now polls until every process is alive or the timeout
    expires; a wait of 0 keeps the old single-sample behaviour."""

    def test_retries_until_all_alive(self):
        # First poll: not yet; second poll: up. (The live XFCE run:
        # xfwm4 + panel up, xfdesktop ~17 s later.)
        vm = FakeVM(run_script=["no", "yes"])
        ok, detail = driver.session_procs_alive(
            vm, ["xfdesktop"], wait=60, poll_interval=0.01)
        self.assertTrue(ok)
        self.assertIn("all 1 session processes alive", detail)
        self.assertEqual(len(vm.commands), 2)

    def test_timeout_reports_missing(self):
        vm = FakeVM(run_script=["no"])
        ok, detail = driver.session_procs_alive(
            vm, ["xfdesktop"], wait=0.05, poll_interval=0.01)
        self.assertFalse(ok)
        self.assertEqual(detail, "missing: xfdesktop")

    def test_zero_wait_is_a_single_sample(self):
        vm = FakeVM(run_script=["no"])
        ok, _ = driver.session_procs_alive(vm, ["xfdesktop"], wait=0)
        self.assertFalse(ok)
        self.assertEqual(len(vm.commands), 1)

    def test_retry_reports_only_the_still_missing(self):
        # xfwm4 comes up on round 2; xfdesktop never does. The script
        # repeats the steady state so the outcome does not depend on
        # how many rounds fit in the timeout.
        vm = FakeVM(run_script=["no", "no"] + ["yes", "no"] * 50)
        ok, detail = driver.session_procs_alive(
            vm, ["xfwm4", "xfdesktop"], wait=0.05, poll_interval=0.01)
        self.assertFalse(ok)
        self.assertIn("xfdesktop", detail)
        self.assertNotIn("xfwm4", detail)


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


# GNOME visual-proof fixtures (320x200): plain desktop corners are
# lapis wallpaper, overview corners are grey; app windows are centred
# rects x 55-265 / y 35-175 over the wallpaper; Firefox is full-frame.
_GNOME_LAPIS = (15, 25, 108)
_GNOME_DARK = (28, 28, 28)
_GNOME_GREY = (52, 52, 52)
_GNOME_LIGHT = (245, 245, 245)
_GNOME_GOLD = (235, 193, 86)


def _gnome_frame_plain(x, y):
    if y < 8:
        return _GNOME_DARK
    if 145 <= x < 175 and 80 <= y < 120:
        return _GNOME_GOLD
    return _GNOME_LAPIS


def _gnome_frame_overview(x, y):
    if 110 <= x < 210 and 12 <= y < 22:
        return (70, 70, 70)
    if 105 <= x < 215 and 172 <= y < 192:
        return (70, 70, 70)
    if 45 <= x < 275 and 25 <= y < 165:
        return _GNOME_LAPIS
    return (34, 34, 34)


def _gnome_frame_window(x, y, bg, sidebar=None):
    if not (55 <= x < 265 and 35 <= y < 175):
        return _gnome_frame_plain(x, y)
    if y < 50:
        return _GNOME_GREY
    if sidebar is not None and x < 105:
        return sidebar
    return bg


def _gnome_frame_nautilus(x, y):
    if 120 <= x < 145 and 70 <= y < 90:
        return (147, 169, 207)
    return _gnome_frame_window(x, y, _GNOME_DARK, sidebar=(38, 38, 38))


def _gnome_frame_nautilus_light(x, y):
    return _gnome_frame_window(x, y, _GNOME_LIGHT, sidebar=(230, 230, 230))


def _gnome_glyph_pixels(tofu):
    pixels = set()
    for row in range(5):
        for col in range(10):
            ox, oy = 70 + col * 18, 62 + row * 20
            if tofu:
                for dx in range(10):
                    pixels.add((ox + dx, oy))
                    pixels.add((ox + dx, oy + 13))
                for dy in range(14):
                    pixels.add((ox, oy + dy))
                    pixels.add((ox + 9, oy + dy))
            else:
                for dx, dy in ((0, 8), (1, 7), (2, 7), (3, 8), (4, 9),
                               (5, 9), (6, 8), (7, 7), (8, 7), (9, 8),
                               (4, 2), (5, 2), (4, 3), (5, 3)):
                    pixels.add((ox + dx, oy + dy))
    return pixels


_GNOME_ARABIC_PIXELS = _gnome_glyph_pixels(tofu=False)
_GNOME_TOFU_PIXELS = _gnome_glyph_pixels(tofu=True)


def _gnome_frame_kgx(x, y, pixels):
    if (x, y) in pixels:
        return (235, 235, 235)
    return _gnome_frame_window(x, y, (24, 24, 24))


def _gnome_frame_kgx_arabic(x, y):
    return _gnome_frame_kgx(x, y, _GNOME_ARABIC_PIXELS)


def _gnome_frame_kgx_tofu(x, y):
    return _gnome_frame_kgx(x, y, _GNOME_TOFU_PIXELS)


def _gnome_frame_kgx_blank(x, y):
    return _gnome_frame_kgx(x, y, set())


def _gnome_frame_firefox_dark(x, y):
    if y < 8:
        return _GNOME_DARK
    if y < 36:
        return (45, 45, 45)
    return _GNOME_DARK


def _gnome_frame_firefox_light(x, y):
    if y < 8:
        return _GNOME_DARK
    return _GNOME_LIGHT


def _gnome_frame_settings(x, y):
    if 120 <= x < 250 and 65 <= y < 75:
        return (70, 70, 70)
    if 120 <= x < 250 and 85 <= y < 95:
        return (70, 70, 70)
    return _gnome_frame_window(x, y, _GNOME_DARK, sidebar=(38, 38, 38))


def _gnome_frame_store_maximized(x, y):
    # Faseela Store as painted in run 48950295839 (1280x800, scaled
    # to this 320x200 fixture): the egui window opens maximised, so
    # it covers the frame corners the centred-window rule expects to
    # stay wallpaper — measured corner lapis 99.3% before -> 6.6%
    # after, corners 93.0% changed, interior lapis 0%, centre region
    # only 5.9% changed (the pre-launch Software window was already
    # dark there). This frame reproduces those characteristics:
    # dark full-frame body, titlebar strip, right nav rail with the
    # lapis logo tile, search box, blue retry button. Against the
    # settings before-frame it measures region ~10% changed, corner
    # lapis 100% -> ~7%, corners ~94% changed.
    if y < 8:
        return _GNOME_DARK
    if y < 16:
        return _GNOME_GREY
    if 284 <= x < 308 and 20 <= y < 44:
        return _GNOME_LAPIS
    if x >= 272:
        return (32, 32, 32)
    if 148 <= x < 172 and 56 <= y < 64:
        return (30, 110, 230)
    if 90 <= x < 230 and 24 <= y < 38:
        return (38, 38, 38)
    if y < 50:
        return (42, 42, 42)
    return (30, 30, 30)


def _gnome_frame_lock(x, y):
    if 130 <= x < 190 and 45 <= y < 60:
        return (220, 220, 220)
    if 120 <= x < 200 and 90 <= y < 125:
        return _GNOME_GREY
    return (32, 34, 58)


class GnomeFakeVM(FakeVM):
    """FakeVM that answers GNOME guest probes by command content
    (same style as FakeVM's lightdm/xprobe special cases)."""

    def shot(self, name):
        self.shots.append(name)
        frames = {
            "plain-desktop": _gnome_frame_plain,
            "before-app-nautilus": _gnome_frame_plain,
            "app-nautilus": _gnome_frame_nautilus,
            "before-app-kgx": _gnome_frame_nautilus,
            "app-kgx": _gnome_frame_kgx_arabic,
            "before-app-firefox": _gnome_frame_kgx_arabic,
            "app-firefox": _gnome_frame_firefox_dark,
            "before-app-settings": _gnome_frame_firefox_dark,
            "app-settings": _gnome_frame_settings,
            "before-app-calculator": _gnome_frame_settings,
            "app-calculator": _gnome_frame_nautilus,
            "before-app-disks": _gnome_frame_nautilus,
            "app-disks": _gnome_frame_settings,
            "before-app-system-monitor": _gnome_frame_settings,
            "app-system-monitor": _gnome_frame_nautilus,
            "before-app-software": _gnome_frame_nautilus,
            "app-software": _gnome_frame_settings,
            "before-app-faseela-store": _gnome_frame_settings,
            "app-faseela-store": _gnome_frame_store_maximized,
            "before-app-faseela-store-en": _gnome_frame_settings,
            "app-faseela-store-en": _gnome_frame_store_maximized,
            "before-app-faseela-store-updated": _gnome_frame_settings,
            "app-faseela-store-updated": _gnome_frame_store_maximized,
            "before-lock": _gnome_frame_nautilus,
            "lock-screen": _gnome_frame_lock,
            "after-unlock": _gnome_frame_settings,
        }
        fn = frames.get(name, _gnome_frame_plain)
        (self.out / f"{name}.ppm").write_bytes(_ppm_bytes(320, 200, fn))
        return {"distinct": 42, "black_pct": 12}

    def run(self, cmd, timeout=60):
        self.commands.append(cmd)
        if "color-scheme" in cmd:
            return 0, "'prefer-dark'\n"
        if "OverviewActive" in cmd:
            return 0, "b false"
        if "GetActive" in cmd:
            return 0, "b true"
        if "systemctl is-active gdm" in cmd:
            return 0, "active"
        if "WAYLAND_DISPLAY" in cmd:
            return 0, "wayland-0\n"
        if "LockedHint" in cmd:
            return 0, "LockedHint=no"
        if "-p Type" in cmd:
            return 0, "Type=wayland"
        if "lock-session" in cmd:
            return 0, "locked"
        if "PasswordMode" in cmd:
            return 0, "i 0"
        if "passwd" in cmd:
            return 0, "password updated successfully"
        if "gdm-password" in cmd:
            return 0, "yes"
        if "command -v firefox" in cmd:
            return 0, "/usr/bin/firefox"
        if "ip route" in cmd:
            return 0, ("default via 10.0.2.2 dev eth0\n"
                       "140.82.121.4 github.com")
        if "nawa group list" in cmd:
            return 0, ('NAWA_RC=0\n{"schema":1,"groups":'
                       '[{"name":"Internet","name_en":"Internet"}]}\n'
                       "NAWA_ERR_BEGIN\n")
        if "nawa repoquery" in cmd:
            return 0, ('NAWA_RC=0\n{"schema":1,"results":'
                       '[{"name":"make","version":"4.4.1","rel":2}]}\n'
                       "NAWA_ERR_BEGIN\n")
        if "nawa query" in cmd:
            # Installed-state queue: candidate pick (make absent),
            # install verify (make present), update verify (store
            # at 0.1.0-4), remove verify (make gone).
            queue = getattr(self, "_query_queue", None)
            if queue is None:
                queue = self._query_queue = [
                    [],
                    [{"name": "make", "version": "4.4.1", "rel": 2}],
                    [{"name": "faseela-store", "version": "0.1.0",
                      "rel": 4}],
                    [],
                ]
            packages = queue.pop(0) if len(queue) > 1 else queue[0]
            import json as _json
            return 0, ("NAWA_RC=0\n" + _json.dumps(
                {"schema": 1, "packages": packages})
                + "\nNAWA_ERR_BEGIN\n")
        if "nawa outdated" in cmd:
            return 0, ('NAWA_RC=0\n{"schema":1,"updates":'
                       '[{"name":"faseela-store",'
                       '"installed":{"version":"0.1.0","rel":3},'
                       '"available":{"version":"0.1.0","rel":4}}]}\n'
                       "NAWA_ERR_BEGIN\n")
        if "flatpak list" in cmd:
            # Flathub flow queue: pre-check absent, install verify
            # present, remove verify absent.
            queue = getattr(self, "_flatpak_queue", None)
            if queue is None:
                queue = self._flatpak_queue = [
                    "", "io.bassi.Amberol\n", ""]
            ids = queue.pop(0) if len(queue) > 1 else queue[0]
            return 0, ids + "FLATPAK_RC=0\n"
        if "command -v make" in cmd:
            return 0, "/usr/bin/make"
        if "pkill -x faseela-store" in cmd:
            return 0, "store-closed"
        if "NetworkManager" in cmd:
            return 0, "NM=active EN=enabled ND=inactive NDE=disabled"
        if "systemctl --failed" in cmd:
            return 0, ""
        if "gtk-theme" in cmd:
            return 0, "'Faseela-Dark'\n'Faseela'\n"
        if "enabled-extensions" in cmd:
            return 0, "['ding@rastersoft.com']\n"
        if "pactl info" in cmd:
            return 0, "AUDIO-OK"
        if "pgrep" in cmd:
            return 0, "yes"
        return 0, ""


class KdeFakeVM(FakeVM):
    """FakeVM that answers KDE guest probes by command content
    (same style as FakeVM's lightdm/xprobe special cases)."""

    def shot(self, name):
        # Real VM.shot() always writes the PPM; the applet checks diff
        # two shots, so the fake must write real files too. Flat colour
        # changing per shot (unless changing_shots is False), so a
        # region poll sees the popup open on its first poll.
        self.shots.append(name)
        self._shot_n = getattr(self, "_shot_n", 0) + 1
        n = self._shot_n if getattr(self, "changing_shots", True) else 1
        color = ((n * 37) % 256, (n * 91) % 256, (n * 53) % 256)
        (self.out / f"{name}.ppm").write_bytes(
            _ppm_bytes(64, 48, lambda x, y, c=color: c))
        return {"distinct": 42, "black_pct": 12}

    def run(self, cmd, timeout=60):
        self.commands.append(cmd)
        if "systemctl is-active sddm" in cmd:
            return 0, "active"
        if "WAYLAND_DISPLAY" in cmd:
            return 0, "wayland-0\n"
        if "XDG_SESSION_DESKTOP" in cmd:
            return 0, "KDE\n"
        if "LockedHint" in cmd:
            return 0, "LockedHint=no"
        if "-p Type" in cmd:
            return 0, "Type=wayland"
        if "lock-session" in cmd:
            return 0, "locked"
        if "/etc/pam.d/sddm" in cmd:
            return 0, "yes"
        if "kdeglobals" in cmd:
            return 0, "Name=FaseelaDark\nTheme=Faseela\n"
        if "command -v firefox" in cmd:
            return 0, "/usr/bin/firefox"
        if "NetworkManager" in cmd:
            return 0, "NM=active EN=enabled ND=inactive NDE=disabled"
        if "systemctl --failed" in cmd:
            return 0, ""
        if "gtk-theme" in cmd:
            return 0, "'Faseela-Dark'\n'Faseela'\n"
        if "pactl info" in cmd:
            return 0, "AUDIO-OK"
        if "invokeShortcut" in cmd:
            return 0, "method return sender=:1.1\nSHORTCUT_RC=0"
        if "command -v plasmawindowed" in cmd:
            return 0, "/usr/bin/plasmawindowed"
        if "/tmp/app-battery.log" in cmd:
            return 0, ""
        if "pgrep" in cmd:
            return 0, "yes"
        return 0, ""


class KdePollingFakeVM(KdeFakeVM):
    """KdeFakeVM whose wait_shot polls scripted frames with the real
    predicate, like VM.wait_shot — frames that never satisfy it fail."""

    def __init__(self, frames, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.frames = list(frames)

    def wait_shot(self, predicate, timeout, interval, label):
        for i, stats in enumerate(self.frames, 1):
            if predicate(stats):
                return True, stats, f"poll-{label}-{i}"
        return False, self.frames[-1], f"poll-{label}-{len(self.frames)}"


class SteppedClock:
    """time.monotonic() replacement returning scripted values, so a
    deadline loop can be driven through exactly the polls a test
    wants (past the end it stays far in the future)."""

    def __init__(self, values):
        self._it = iter(values)

    def __call__(self):
        return next(self._it, 1e9)


class PollingFakeVM(GnomeFakeVM):
    """GnomeFakeVM whose wait_shot polls scripted frames with the real
    predicate, like VM.wait_shot — frames that never satisfy it fail."""

    def __init__(self, frames, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.frames = list(frames)

    def wait_shot(self, predicate, timeout, interval, label):
        for i, stats in enumerate(self.frames, 1):
            if predicate(stats):
                return True, stats, f"poll-{label}-{i}"
        return False, self.frames[-1], f"poll-{label}-{len(self.frames)}"


class PaintPredicateTests(unittest.TestCase):
    """Bug 10 (run 48449549073): a 98.1%-black frame with 2 colours
    passed as a painted greeter. The predicates now require a real
    non-black share, and the greeter one requires colour diversity."""

    # The exact frame stats from the failed run's checks.json.
    BLACK_KERNEL_TEXT = {"distinct": 2, "dominant_pct": 98.1,
                         "black_pct": 98.1}
    # A painted greeter per the round-12 calibration (~40+ colours).
    PAINTED_GREETER = {"distinct": 42, "dominant_pct": 35.0,
                       "black_pct": 12.0}
    # A flat-lapis Sway desktop: 2-3 colours, ~0% black.
    FLAT_DESKTOP = {"distinct": 3, "black_pct": 0.0}
    SOLID_BLACK = {"distinct": 1, "dominant_pct": 100,
                   "black_pct": 100.0}

    def test_black_kernel_text_frame_is_not_painted(self):
        self.assertFalse(driver.is_painted(self.BLACK_KERNEL_TEXT))
        self.assertFalse(
            driver.is_greeter_painted(self.BLACK_KERNEL_TEXT))

    def test_dense_kernel_text_frame_is_not_a_greeter(self):
        # Even if the boot log were dense enough to pass the black
        # share, 2 colours is kernel text, not a greeter. The desktop
        # predicate stays lenient here on purpose (flat desktops).
        dense = {"distinct": 2, "black_pct": 85.0}
        self.assertFalse(driver.is_greeter_painted(dense))
        self.assertTrue(driver.is_painted(dense))

    def test_realistic_greeter_frame_paints(self):
        self.assertTrue(driver.is_painted(self.PAINTED_GREETER))
        self.assertTrue(driver.is_greeter_painted(self.PAINTED_GREETER))

    def test_flat_lapis_desktop_still_paints(self):
        self.assertTrue(driver.is_painted(self.FLAT_DESKTOP))
        # ...but a flat desktop is not a greeter: the predicates are
        # split for exactly this reason.
        self.assertFalse(driver.is_greeter_painted(self.FLAT_DESKTOP))

    def test_solid_black_frame_is_not_painted(self):
        self.assertFalse(driver.is_painted(self.SOLID_BLACK))
        self.assertFalse(driver.is_greeter_painted(self.SOLID_BLACK))
        self.assertTrue(driver.is_solid_black(self.SOLID_BLACK))


def _ocr_word(text, x, y):
    return {"text": text, "x": x, "y": y, "w": 60, "h": 20,
            "conf": 90.0}


STORE_OCR_WORDS = [
    _ocr_word("Home", 20, 200), _ocr_word("Categories", 20, 280),
    _ocr_word("Library", 20, 360), _ocr_word("Updates", 20, 440),
    _ocr_word("Flathub", 20, 520), _ocr_word("apps", 300, 320),
    _ocr_word("Amberol", 400, 400),
    _ocr_word("io.bassi.Amberol", 400, 650),
    _ocr_word("Search", 400, 95), _ocr_word("Internet", 300, 300),
    _ocr_word("Featured", 300, 250), _ocr_word("packages", 300, 350),
    _ocr_word("View", 300, 500), _ocr_word("make", 400, 400),
    _ocr_word("faseela-store", 400, 400),
    _ocr_word("Description", 300, 600),
    _ocr_word("Install", 1080, 190), _ocr_word("Remove", 1080, 270),
    _ocr_word("Update", 1080, 190), _ocr_word("Installed", 400, 95),
    _ocr_word("available", 400, 300), _ocr_word("Confirm", 640, 200),
    _ocr_word("Install", 770, 590), _ocr_word("Remove", 770, 590),
    _ocr_word("Update", 770, 590),
]


def _fake_store_ocr(vm, shot_name):
    return list(STORE_OCR_WORDS)


class GnomeTests(unittest.TestCase):
    """iso-gnome driver support, modelled on test_cosmic (Wayland),
    not test_x11. No QEMU, no network: sleeps are stubbed out, so
    the full-flow test exercises wiring, not wall-clock waits."""

    def _check(self, name, vm):
        return next(c for c in vm.checks if c["name"] == name)

    def test_flavors_entry(self):
        self.assertEqual(driver.FLAVORS["iso-gnome"],
                         ("gnome", driver.test_gnome))
        self.assertIn("iso-gnome", sorted(driver.FLAVORS))
        # Modelled on test_cosmic, not aliased to it (and not X11).
        self.assertIsNot(driver.test_gnome, driver.test_cosmic)
        self.assertIsNot(driver.test_gnome, driver.test_x11)

    def test_no_screensaver_entry(self):
        # GNOME's lock is the shell shield, not a separate saver, and
        # the X11 gsettings pair cannot gate it (idle-activation-
        # enabled is deprecated/ignored upstream) — so iso-gnome must
        # NOT be in _SCREENSAVER and the helpers must be no-ops for it.
        self.assertNotIn("iso-gnome", driver._SCREENSAVER)
        vm = FakeVM()
        driver._set_screensaver(vm, "iso-gnome", False)
        driver._deactivate_screensaver(vm, "iso-gnome")
        self.assertEqual(vm.commands, [])

    def test_idle_delay_helper(self):
        vm = FakeVM()
        driver._set_gnome_idle_delay(vm, 0)
        self.assertEqual(len(vm.commands), 1)
        self.assertIn("gsettings set org.gnome.desktop.session "
                      "idle-delay 0", vm.commands[0])
        driver._set_gnome_idle_delay(vm, 300)
        self.assertIn("idle-delay 300", vm.commands[1])

    def test_wayland_display_read_from_shell_environ(self):
        # Fixture is the guest command's output AFTER its
        # `grep ^WAYLAND_DISPLAY= | cut -d= -f2` (bare display name).
        vm = FakeVM(run_script=["wayland-0\n"])
        self.assertEqual(driver.gnome_wayland_display(vm), "wayland-0")
        self.assertIn("gnome-shell", vm.commands[0])
        self.assertIn("environ", vm.commands[0])
        # Whatever the session reports is used, not a hardcoded name.
        vm = FakeVM(run_script=["wayland-1\n"])
        self.assertEqual(driver.gnome_wayland_display(vm), "wayland-1")
        # Unreadable -> mutter's default.
        vm = FakeVM(run_script=[""])
        self.assertEqual(driver.gnome_wayland_display(vm), "wayland-0")

    def test_launch_wayland_app_display_param(self):
        # Default stays wayland-1 (Cosmic unchanged); GNOME passes
        # the display gnome_wayland_display read.
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            vm = FakeVM()
            driver.launch_wayland_app(vm, "cosmic-files", "cosmic-files",
                                      "app-cosmic-files", wait=0.01)
            self.assertIn("WAYLAND_DISPLAY=wayland-1", vm.commands[0])
            vm = FakeVM()
            driver.launch_wayland_app(vm, "nautilus", "nautilus",
                                      "app-nautilus", wait=0.01,
                                      display="wayland-0")
            self.assertIn("WAYLAND_DISPLAY=wayland-0", vm.commands[0])
            self.assertNotIn("WAYLAND_DISPLAY=wayland-1", vm.commands[0])

    def test_greeter_login_gnome_happy_path(self):
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            vm = FakeVM(run_script=["active", "yes"])
            self.assertTrue(driver.greeter_login_gnome(vm))
        self.assertIn("systemctl is-active gdm", vm.commands[0])
        # Two Enters: pick the user, then submit the empty password.
        self.assertEqual(vm.keys, ["ret", "ret"])
        probe = next(c for c in vm.commands if "loginctl" in c)
        # The fallback must match the long-running session manager,
        # gnome-session-service — /usr/bin/gnome-session is only a
        # transient leader (proving run 48468454485: no process has
        # comm gnome-session in a healthy session).
        self.assertIn("[g]nome-session-service", probe)
        check = self._check("greeter login starts a session", vm)
        self.assertTrue(check["ok"])
        self.assertIn("live session on seat0", check["detail"])

    def test_greeter_login_gnome_gdm_inactive(self):
        vm = FakeVM(run_script=["inactive"])
        self.assertFalse(driver.greeter_login_gnome(vm))
        check = self._check("greeter: gdm active", vm)
        self.assertFalse(check["ok"])
        self.assertEqual(vm.keys, [])
        self.assertFalse(any(c["name"] == "greeter login starts a session"
                             for c in vm.checks))

    def test_greeter_login_gnome_never_paints(self):
        vm = GnomeFakeVM()
        vm.wait_shot = lambda *a: (
            False, {"distinct": 1, "dominant_pct": 100, "black_pct": 100},
            "greeter")
        self.assertFalse(driver.greeter_login_gnome(vm))
        self.assertFalse(self._check("greeter paints", vm)["ok"])
        self.assertEqual(vm.keys, [])

    def test_greeter_login_gnome_black_frames_only_fails(self):
        # Bug 10 replay (run 48449549073): every polled frame is the
        # 98.1%-black kernel-text frame, so the greeter never paints
        # and no keys go in.
        vm = PollingFakeVM([
            PaintPredicateTests.BLACK_KERNEL_TEXT,
            PaintPredicateTests.BLACK_KERNEL_TEXT,
        ])
        self.assertFalse(driver.greeter_login_gnome(vm))
        check = self._check("greeter paints", vm)
        self.assertFalse(check["ok"])
        self.assertIn("98.1", check["detail"])
        self.assertEqual(vm.keys, [])

    def test_greeter_login_gnome_black_then_painted_passes(self):
        vm = PollingFakeVM([
            PaintPredicateTests.BLACK_KERNEL_TEXT,
            PaintPredicateTests.PAINTED_GREETER,
        ])
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            self.assertTrue(driver.greeter_login_gnome(vm))
        self.assertTrue(self._check("greeter paints", vm)["ok"])
        self.assertEqual(vm.keys, ["ret", "ret"])

    def test_gnome_extras(self):
        # ding is enabled for the live user only (installer desktop
        # icon, faseela-repo PR #423) and is the only extension on.
        vm = FakeVM(run_script=["Type=wayland\n",
                                "['ding@rastersoft.com']\n"])
        driver.test_gnome_extras(vm)
        self.assertTrue(self._check("session type is wayland", vm)["ok"])
        self.assertTrue(
            self._check("only ding shell extension enabled by default",
                        vm)["ok"])

    def test_gnome_extras_x11_session_fails(self):
        vm = FakeVM(run_script=["Type=x11\n",
                                "['ding@rastersoft.com']\n"])
        driver.test_gnome_extras(vm)
        self.assertFalse(self._check("session type is wayland", vm)["ok"])

    def test_gnome_extras_no_extension_fails(self):
        # No ding: the live-only autostart did not run, so the
        # installer desktop icon would be missing.
        vm = FakeVM(run_script=["Type=wayland\n", "@as []\n"])
        driver.test_gnome_extras(vm)
        self.assertFalse(
            self._check("only ding shell extension enabled by default",
                        vm)["ok"])

    def test_gnome_extras_extension_enabled_fails(self):
        vm = FakeVM(run_script=["Type=wayland\n",
                                "['dash-to-dock@micxgx.gmail.com']\n"])
        driver.test_gnome_extras(vm)
        self.assertFalse(
            self._check("only ding shell extension enabled by default",
                        vm)["ok"])

    def test_gnome_extras_ding_plus_other_extension_fails(self):
        vm = FakeVM(run_script=[
            "Type=wayland\n",
            "['ding@rastersoft.com', "
            "'dash-to-dock@micxgx.gmail.com']\n"])
        driver.test_gnome_extras(vm)
        self.assertFalse(
            self._check("only ding shell extension enabled by default",
                        vm)["ok"])

    def test_full_gnome_flow(self):
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver, "ocr_words", _fake_store_ocr):
            vm = GnomeFakeVM()
            driver.test_gnome(vm)
        self.assertEqual(
            [c["name"] for c in vm.checks],
            ["greeter paints",
             "greeter login starts a session",
             "desktop paints",
             "plain desktop paints",
             "session processes alive",
             "audio stack answers (pactl/wpctl)",
             "theme Faseela-Dark / Faseela",
             "color scheme prefer-dark",
             "systemd: 0 failed units",
             "NetworkManager active + enabled, networkd inactive",
             "nautilus opens",
             "nautilus dark",
             "kgx opens",
             "arabic renders in kgx",
             "firefox installed",
             "firefox opens (firefox-bin alive)",
             "firefox dark",
             "settings opens",
             "calculator opens",
             "disks opens",
             "system monitor opens",
             "software opens",
             "faseela store opens",
             "store groups loaded",
             "store categories browse",
             "store search finds package",
             "store detail opens",
             "store install completes",
             "store installed lists package",
             "store updates page",
             "store update applies",
             "store remove completes",
             "store flathub catalog loads",
             "store flathub search finds app",
             "store flathub detail opens",
             "store flathub install completes",
             "store flathub remove completes",
             "PAM gdm-password service exists (nullok)",
             "lock screen paints",
             "lock screen unlocks with password",
             "session type is wayland",
             "only ding shell extension enabled by default"])
        self.assertTrue(all(c["ok"] for c in vm.checks))
        # Two Enters at the greeter; Escape closes the overview for
        # the plain-desktop shot and before each app launch; a Shift
        # wake while locked (the locked display blanks to save
        # power); Enter lifts the shield curtain, the throwaway
        # password is typed, Enter submits it (the shell will not
        # lock the passwordless live user — run 48903731871).
        # +2 esc for the store E2E English relaunch and the
        # post-update relaunch.
        self.assertEqual(vm.keys, ["ret", "ret", "esc", "esc", "esc",
                                   "esc", "esc", "esc", "esc", "esc",
                                   "esc", "esc", "esc",
                                   "ctrl-a", "ctrl-a", "esc", "ctrl-a",
                                   "ctrl-a",
                                   "shift", "ret", "ret"])
        self.assertEqual(vm.typed, ["make", "make", "faseela-store",
                                    "make", "Amberol",
                                    driver._GNOME_LOCK_PASSWORD])
        # Store E2E clicks: nav, group, Home+search, result, detail
        # Install, plan Install, Library, filter, Updates,
        # Home+search, result, detail Update, plan Update,
        # Home+search, result, detail Remove, plan Remove.
        # (Search goes Home first: typing on Updates does not
        # navigate to results, GUI 49030711730.)
        self.assertEqual(len(vm.clicks), 28)
        self.assertEqual(vm.shots, ["greeter", "plain-desktop",
                                    "before-app-nautilus", "app-nautilus",
                                    "before-app-kgx", "app-kgx",
                                    "before-app-firefox", "app-firefox",
                                    "before-app-settings", "app-settings",
                                    "before-app-calculator",
                                    "app-calculator",
                                    "before-app-disks", "app-disks",
                                    "before-app-system-monitor",
                                    "app-system-monitor",
                                    "before-app-software", "app-software",
                                    "before-app-faseela-store",
                                    "app-faseela-store",
                                    "store-e2e-home-ar",
                                    "before-app-faseela-store-en",
                                    "app-faseela-store-en",
                                    "store-e2e-home-en",
                                    "store-e2e-nav-categories",
                                    "store-e2e-nav-categories-after",
                                    "store-e2e-categories-page",
                                    "store-e2e-categories-group",
                                    "store-e2e-categories-group-after",
                                    "store-e2e-categories-group-after",
                                    "store-e2e-nav-home",
                                    "store-e2e-nav-home-after",
                                    "store-e2e-nav-home",
                                    "store-e2e-nav-home-after",
                                    "store-e2e-search-box",
                                    "store-e2e-search-box-after",
                                    "store-e2e-search-results",
                                    "store-e2e-search-result",
                                    "store-e2e-search-result-after",
                                    "store-e2e-detail",
                                    "store-e2e-install-button",
                                    "store-e2e-install-button-after",
                                    "store-e2e-install-plan",
                                    "store-e2e-install-plan-after",
                                    "store-e2e-install-done",
                                    "store-e2e-nav-library",
                                    "store-e2e-nav-library-after",
                                    "store-e2e-library",
                                    "store-e2e-library-filter",
                                    "store-e2e-library-filter-after",
                                    "store-e2e-library-list",
                                    "store-e2e-nav-updates",
                                    "store-e2e-nav-updates-after",
                                    "store-e2e-updates-page",
                                    "store-e2e-nav-home",
                                    "store-e2e-nav-home-after",
                                    "store-e2e-update-search-box",
                                    "store-e2e-update-search-box-after",
                                    "store-e2e-update-result",
                                    "store-e2e-update-result-after",
                                    "store-e2e-update-button",
                                    "store-e2e-update-button-after",
                                    "store-e2e-update-plan",
                                    "store-e2e-update-plan-after",
                                    "store-e2e-update-done",
                                    "before-app-faseela-store-updated",
                                    "app-faseela-store-updated",
                                    "store-e2e-nav-home",
                                    "store-e2e-nav-home-after",
                                    "store-e2e-remove-search-box",
                                    "store-e2e-remove-search-box-after",
                                    "store-e2e-remove-result",
                                    "store-e2e-remove-result-after",
                                    "store-e2e-remove-button",
                                    "store-e2e-remove-button-after",
                                    "store-e2e-remove-plan",
                                    "store-e2e-remove-plan-after",
                                    "store-e2e-remove-done",
                                    "store-flathub-nav-flathub",
                                    "store-flathub-nav-flathub-after",
                                    "store-flathub-catalog",
                                    "store-flathub-search-box",
                                    "store-flathub-search-box-after",
                                    "store-flathub-search-results",
                                    "store-flathub-search-result",
                                    "store-flathub-search-result-after",
                                    "store-flathub-detail",
                                    "store-flathub-install-button",
                                    "store-flathub-install-button-after",
                                    "store-flathub-install-plan",
                                    "store-flathub-install-plan-after",
                                    "store-flathub-install-done",
                                    "store-flathub-remove-button",
                                    "store-flathub-remove-button-after",
                                    "store-flathub-remove-plan",
                                    "store-flathub-remove-plan-after",
                                    "store-flathub-remove-done",
                                    "before-lock", "lock-screen",
                                    "after-unlock"])
        joined = "\n".join(vm.commands)
        self.assertIn("systemctl is-active gdm", joined)
        self.assertIn("idle-delay 0", joined)
        self.assertIn("idle-delay 300", joined)
        self.assertIn("WAYLAND_DISPLAY=wayland-0", joined)
        self.assertIn("MOZ_ENABLE_WAYLAND=1 firefox about:blank", joined)
        self.assertIn("firefox-bin", joined)
        self.assertIn("color-scheme", joined)
        self.assertIn("مرحبا فاسيلا", joined)
        # dbus-daemon-activated apps (nautilus, Settings, Disks,
        # System Monitor) exec bare with session identity vars:
        # `gio launch` from the serial console (no activation
        # token) starts their --gapplication-service but no window
        # ever presents (runs 48910424878, 48918055216). Calculator
        # (no DBusActivatable) and Software (systemd Type=dbus)
        # paint via gio launch and keep it.
        self.assertIn("nautilus --new-window", joined)
        self.assertIn("gnome-control-center", joined)
        self.assertIn("gnome-disks", joined)
        self.assertIn("gnome-system-monitor", joined)
        # Faseela Store is not DBusActivatable: bare exec, never
        # gio launch of its desktop file.
        self.assertIn("faseela-store", joined)
        self.assertNotIn("org.faseela.Store.desktop", joined)
        self.assertNotIn("org.gnome.Nautilus.desktop", joined)
        self.assertNotIn("org.gnome.Settings.desktop", joined)
        self.assertIn("XDG_CURRENT_DESKTOP=GNOME", joined)
        self.assertIn("gnome-control-c", joined)
        for desktop_id, proc in (
                ("org.gnome.Calculator.desktop", "gnome-calculato"),
                ("org.gnome.Software.desktop", "gnome-software")):
            self.assertIn(f"gio launch /usr/share/applications/"
                          f"{desktop_id}", joined)
            self.assertIn(proc, joined)
        # Maximised Firefox is closed before Settings so it cannot
        # cover the Settings window for the whole poll.
        self.assertIn("pkill -x firefox-bin", joined)
        # A throwaway password is set before locking (the shell
        # will not lock the passwordless live user) and Accounts
        # Service must register it (PasswordMode == 0/REGULAR;
        # NONE is 2). Root chpasswd is the robust path; the old
        # self-service passwd input had a leading empty line that
        # nullok turned into a failed "New password:".
        self.assertIn("chpasswd", joined)
        self.assertNotIn(r"printf '\n%s", joined)
        self.assertIn("PasswordMode", joined)
        self.assertIn("OverviewActive", joined)
        self.assertIn("GetActive", joined)
        self.assertIn("gdm-password", joined)
        # The session-manager probe is pgrep -f on the 21-char
        # gnome-session-service comm (pgrep -x can never match it);
        # the transient gnome-session leader must not be probed.
        self.assertIn("pgrep -u live -f '[g]nome-session-service'", joined)
        self.assertNotIn("pgrep -x gnome-session", joined)
        # The lock awk takes the live session on seat0 explicitly —
        # session numbering varies between boots.
        self.assertIn("$3==\"live\" && $4==\"seat0\"", joined)
        self.assertIn("lock-session", joined)
        # GNOME is Wayland + GDM: nothing X11/LightDM-shaped may run.
        self.assertNotIn("lightdm", joined)
        self.assertNotIn("xprobe", joined)
        self.assertNotIn("wayland-1", joined)
        self.assertNotIn("org.mate", joined)
        self.assertNotIn("xfconf", joined)


    def test_unlock_evidenced_by_frame_not_locked_hint(self):
        # Live proof (proving run 48468454485 follow-up): LockedHint
        # reads "no" even while the shield is visibly up, so it can
        # never prove an unlock — the after-unlock painted frame is
        # the evidence. The unlock check must pass on a painted frame
        # even if LockedHint (wrongly) still reads "yes".
        class LockedHintYesVM(GnomeFakeVM):
            def run(self, cmd, timeout=60):
                if "LockedHint" in cmd:
                    self.commands.append(cmd)
                    return 0, "LockedHint=yes"
                return super().run(cmd, timeout)

        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver, "ocr_words", _fake_store_ocr):
            vm = LockedHintYesVM()
            driver.test_gnome(vm)
        check = self._check("lock screen unlocks with password", vm)
        self.assertTrue(check["ok"])
        self.assertIn("LockedHint=yes", check["detail"])


class GnomeVisualProofTests(unittest.TestCase):
    """The lagging-screenshot gaps (runs 48497037879, 48504101791,
    48872144869, 48879787019): process-alive checks passed while
    app-nautilus showed the overview, app-firefox showed KGX, and
    lock-screen showed the unlocked Firefox. The visual checks must
    judge the named frame — and fail on the lagging frame."""

    def _vm_with_frame(self, label, fn):
        vm = GnomeFakeVM()
        (vm.out / f"{label}.ppm").write_bytes(_ppm_bytes(320, 200, fn))
        return vm

    def test_plain_desktop_passes(self):
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            vm = GnomeFakeVM()
            ok, detail = driver.gnome_plain_desktop(vm)
        self.assertTrue(ok, detail)
        self.assertEqual(vm.keys, ["esc"])
        self.assertEqual(vm.shots, ["plain-desktop"])

    def test_overview_frame_is_not_plain_desktop(self):
        class OverviewVM(GnomeFakeVM):
            def shot(self, name):
                self.shots.append(name)
                (self.out / f"{name}.ppm").write_bytes(
                    _ppm_bytes(320, 200, _gnome_frame_overview))
                return {"distinct": 42, "black_pct": 12}

        clock = SteppedClock([0, 0, 1000])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            ok, detail = driver.gnome_plain_desktop(OverviewVM())
        self.assertFalse(ok)
        self.assertIn("never captured", detail)

    def test_color_scheme_prefer_dark(self):
        vm = FakeVM(run_script=["'prefer-dark'\n"])
        ok, detail = driver.gnome_color_scheme_check(vm)
        self.assertTrue(ok, detail)
        self.assertIn("prefer-dark", detail)
        vm = FakeVM(run_script=["'default'\n"])
        ok, detail = driver.gnome_color_scheme_check(vm)
        self.assertFalse(ok)
        self.assertIn("default", detail)

    def test_nautilus_dark_and_light(self):
        vm = self._vm_with_frame("app-nautilus", _gnome_frame_nautilus)
        ok, detail = driver.nautilus_dark(vm)
        self.assertTrue(ok, detail)
        vm = self._vm_with_frame("app-nautilus",
                                 _gnome_frame_nautilus_light)
        ok, detail = driver.nautilus_dark(vm)
        self.assertFalse(ok)
        self.assertIn("LIGHT", detail)
        # The overview frame (the lagging shot) must not pass either.
        vm = self._vm_with_frame("app-nautilus", _gnome_frame_overview)
        ok, detail = driver.nautilus_dark(vm)
        self.assertFalse(ok)
        self.assertIn("not in frame", detail)

    def test_firefox_dark_and_light(self):
        vm = self._vm_with_frame("app-firefox",
                                 _gnome_frame_firefox_dark)
        ok, detail = driver.firefox_dark(vm)
        self.assertTrue(ok, detail)
        vm = self._vm_with_frame("app-firefox",
                                 _gnome_frame_firefox_light)
        ok, detail = driver.firefox_dark(vm)
        self.assertFalse(ok)
        self.assertIn("LIGHT", detail)

    def test_arabic_glyphs_pass_tofu_and_blank_fail(self):
        vm = self._vm_with_frame("app-kgx", _gnome_frame_kgx_arabic)
        ok, detail = driver.arabic_renders_in_kgx(vm)
        self.assertTrue(ok, detail)
        vm = self._vm_with_frame("app-kgx", _gnome_frame_kgx_tofu)
        ok, detail = driver.arabic_renders_in_kgx(vm)
        self.assertFalse(ok, detail)
        self.assertIn("tofu=", detail)
        vm = self._vm_with_frame("app-kgx", _gnome_frame_kgx_blank)
        ok, detail = driver.arabic_renders_in_kgx(vm)
        self.assertFalse(ok, detail)

    def test_launch_polls_until_window_paints(self):
        # First poll is the lagging overview frame; the window paints
        # on the second. The named shot must end up the window.
        class LaggingVM(GnomeFakeVM):
            def __init__(self):
                super().__init__()
                self._app_shots = 0

            def shot(self, name):
                if name == "app-nautilus":
                    self._app_shots += 1
                    fn = (_gnome_frame_overview if self._app_shots == 1
                          else _gnome_frame_nautilus)
                    self.shots.append(name)
                    (self.out / f"{name}.ppm").write_bytes(
                        _ppm_bytes(320, 200, fn))
                    return {"distinct": 42, "black_pct": 12}
                return super().shot(name)

        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            vm = LaggingVM()
            ok, detail = driver.launch_gnome_app(
                vm, "nautilus", "nautilus", "app-nautilus",
                display="wayland-0")
        self.assertTrue(ok, detail)
        self.assertEqual(vm.shots, ["before-app-nautilus",
                                    "app-nautilus", "app-nautilus"])
        self.assertEqual(vm.keys, ["esc"])

    def test_launch_window_never_paints_fails(self):
        class OverviewVM(GnomeFakeVM):
            def shot(self, name):
                if name == "app-nautilus":
                    self.shots.append(name)
                    (self.out / f"{name}.ppm").write_bytes(
                        _ppm_bytes(320, 200, _gnome_frame_overview))
                    return {"distinct": 42, "black_pct": 12}
                return super().shot(name)

        clock = SteppedClock([0, 0, 0, 0, 1000])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            ok, detail = driver.launch_gnome_app(
                OverviewVM(), "nautilus", "nautilus", "app-nautilus",
                display="wayland-0")
        self.assertFalse(ok)
        self.assertIn("never painted", detail)

    def test_launch_maximized_store_window_paints(self):
        # Run 48950295839: Faseela Store painted maximised (corner
        # lapis 99.3% -> 6.6%, corners 93.0% changed, region 5.9%,
        # interior lapis 0%) but the wallpaper-corner rule failed it
        # for 300 s. With allow_maximized_window the same measured
        # characteristics pass on corner-cover evidence; without it
        # (every other app's default) the identical frames still
        # fail, so the centred-window rule is not weakened.
        vm = GnomeFakeVM()
        vm.shot("before-app-faseela-store")
        vm.shot("app-faseela-store")
        before = vm.out / "before-app-faseela-store.ppm"
        after = vm.out / "app-faseela-store.ppm"
        fraction, _d = driver.ppm_region_changed(
            before, after, driver._GNOME_WINDOW_BOX, threshold=15)
        fb = driver._read_ppm(before)
        fa = driver._read_ppm(after)
        corner_before = driver._gnome_corner_lapis(fb[2], fb[0], fb[1])
        corner_after = driver._gnome_corner_lapis(fa[2], fa[0], fa[1])
        corner_changed = driver._gnome_corner_changed(before, after)
        interior = driver._ppm_box_stats(
            fa[2], fa[0], fa[1], driver._GNOME_INTERIOR_BOX)[1]
        # Synthetic values derived from the real frames above.
        self.assertGreaterEqual(fraction, 0.02)
        self.assertLess(fraction, 0.15)
        self.assertEqual(interior, 0.0)
        self.assertGreater(corner_before, 0.90)
        self.assertLess(corner_after, 0.25)
        self.assertGreater(corner_changed, 0.50)

        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            ok, detail = driver.launch_gnome_app(
                GnomeFakeVM(), "faseela-store", "faseela-store",
                "app-faseela-store", display="wayland-0",
                reactivate_cmd="faseela-store",
                allow_maximized_window=True)
        self.assertTrue(ok, detail)
        self.assertIn("window painted", detail)
        self.assertIn("corner changed", detail)

        clock = SteppedClock([0, 0, 0, 0, 1000])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            ok, detail = driver.launch_gnome_app(
                GnomeFakeVM(), "faseela-store", "faseela-store",
                "app-faseela-store", display="wayland-0")
        self.assertFalse(ok)
        self.assertIn("never painted", detail)

    def test_launch_maximized_no_window_still_fails(self):
        # Negative: the store process is alive but no window ever
        # appears — every poll returns the pre-launch frame itself
        # (region 0% changed, corners 0% changed, corner lapis
        # unchanged). Maximised-cover evidence must stay negative.
        class NoWindowVM(GnomeFakeVM):
            def shot(self, name):
                if name == "app-faseela-store":
                    self.shots.append(name)
                    (self.out / f"{name}.ppm").write_bytes(
                        _ppm_bytes(320, 200, _gnome_frame_settings))
                    return {"distinct": 42, "black_pct": 12}
                return super().shot(name)

        vm = NoWindowVM()
        vm.shot("before-app-faseela-store")
        vm.shot("app-faseela-store")
        before = vm.out / "before-app-faseela-store.ppm"
        after = vm.out / "app-faseela-store.ppm"
        fraction, _d = driver.ppm_region_changed(
            before, after, driver._GNOME_WINDOW_BOX, threshold=15)
        self.assertEqual(fraction, 0.0)
        self.assertEqual(driver._gnome_corner_changed(before, after),
                         0.0)

        # Extra zeros: the reactivate check reads the clock each poll.
        clock = SteppedClock([0] * 8 + [1000])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            ok, detail = driver.launch_gnome_app(
                NoWindowVM(), "faseela-store", "faseela-store",
                "app-faseela-store", display="wayland-0",
                reactivate_cmd="faseela-store",
                allow_maximized_window=True)
        self.assertFalse(ok)
        self.assertIn("never painted", detail)
        self.assertIn("corner changed 0%", detail)

    def test_launch_maximized_overview_still_fails(self):
        # Negative: an overview frame also covers the corners
        # (corner lapis 100% -> 0%, corners ~100% changed), but its
        # interior is the wallpaper thumbnail, so the interior gate
        # keeps maximised-cover from passing it as a window.
        class OverviewVM(GnomeFakeVM):
            def shot(self, name):
                if name == "before-app-faseela-store":
                    self.shots.append(name)
                    (self.out / f"{name}.ppm").write_bytes(
                        _ppm_bytes(320, 200, _gnome_frame_plain))
                    return {"distinct": 42, "black_pct": 12}
                if name == "app-faseela-store":
                    self.shots.append(name)
                    (self.out / f"{name}.ppm").write_bytes(
                        _ppm_bytes(320, 200, _gnome_frame_overview))
                    return {"distinct": 42, "black_pct": 12}
                return super().shot(name)

        clock = SteppedClock([0, 0, 0, 0, 1000])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            ok, detail = driver.launch_gnome_app(
                OverviewVM(), "faseela-store", "faseela-store",
                "app-faseela-store", display="wayland-0",
                allow_maximized_window=True)
        self.assertFalse(ok)
        self.assertIn("never painted", detail)

    def test_launch_reactivates_once_when_window_never_presents(self):
        # Run 48903731871: nautilus alive, frame byte-unchanged for
        # 300 s. With a reactivate command the driver re-activates
        # through the desktop file once after the grace period; the
        # window painting after that passes, and only one
        # reactivation is sent.
        class ReactivateVM(GnomeFakeVM):
            def __init__(self):
                super().__init__()
                self.reactivated = False

            def shot(self, name):
                if name == "app-nautilus":
                    fn = (_gnome_frame_nautilus if self.reactivated
                          else _gnome_frame_plain)
                    self.shots.append(name)
                    (self.out / f"{name}.ppm").write_bytes(
                        _ppm_bytes(320, 200, fn))
                    return {"distinct": 42, "black_pct": 12}
                return super().shot(name)

            def run(self, cmd, timeout=60):
                if "echo reactivated" in cmd:
                    self.reactivated = True
                return super().run(cmd, timeout)

        # Clock calls: _launch_app deadline+loop, then deadline,
        # reactivate_at base (0+60), poll-1 loop, reactivate check
        # at 70, poll-2 loop — the window paints on poll 2.
        clock = SteppedClock([0, 0, 0, 0, 0, 70, 80])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            vm = ReactivateVM()
            cmd = ("gio launch /usr/share/applications/"
                   "org.gnome.Nautilus.desktop")
            ok, detail = driver.launch_gnome_app(
                vm, cmd, "nautilus", "app-nautilus",
                display="wayland-0", reactivate_cmd=cmd)
        self.assertTrue(ok, detail)
        reactivations = [c for c in vm.commands
                         if "echo reactivated" in c]
        self.assertEqual(len(reactivations), 1)
        self.assertIn("org.gnome.Nautilus.desktop", reactivations[0])

    def test_set_live_password_registers(self):
        # PasswordMode is REGULAR (0) once accounts-daemon notices
        # the shadow change; NONE is 2 (round 2 read the enum
        # backwards and false-passed on NONE).
        class PasswordVM(GnomeFakeVM):
            def __init__(self):
                super().__init__()
                self.modes = ["i 2", "i 0"]

            def run(self, cmd, timeout=60):
                if "PasswordMode" in cmd:
                    self.commands.append(cmd)
                    return 0, self.modes.pop(0)
                return super().run(cmd, timeout)

        vm = PasswordVM()
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            ok, detail = driver.gnome_set_live_password(vm)
        self.assertTrue(ok, detail)
        self.assertIn("PasswordMode=0", detail)
        # doas chpasswd works in the fake (permit nopass live),
        # so neither su nor self-service passwd runs.
        joined = "\n".join(vm.commands)
        self.assertIn("doas chpasswd", joined)
        self.assertIn("live:", joined)
        self.assertNotIn("su root", joined)
        self.assertNotIn("| passwd", joined)
        self.assertIn("doas chpasswd rc=0", detail)

    def test_set_live_password_su_then_passwd_fallback(self):
        # doas and su chpasswd both fail (e.g. an ISO
        # predating the shadow use_authtok fix): fall back to
        # self-service passwd with exactly new+retype — nullok
        # skips the current-password prompt, so a leading empty
        # line would land in "New password:" and fail.
        class FallbackVM(GnomeFakeVM):
            def run(self, cmd, timeout=60):
                self.commands.append(cmd)
                if "chpasswd" in cmd:
                    return 1, "Authentication token manipulation error"
                if "PasswordMode" in cmd:
                    return 0, "i 0"
                if "| passwd" in cmd:
                    return 0, "password updated successfully"
                return super().run(cmd, timeout)

        vm = FallbackVM()
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            ok, detail = driver.gnome_set_live_password(vm)
        self.assertTrue(ok, detail)
        joined = "\n".join(vm.commands)
        self.assertIn("doas chpasswd", joined)
        self.assertIn("su root -c chpasswd", joined)
        self.assertIn(r"printf '%s\n%s\n'", joined)
        self.assertNotIn(r"printf '\n%s", joined)
        self.assertIn("passwd rc=0", detail)

    def test_set_live_password_never_registers_fails(self):
        # Still NONE (2) at the deadline: fail honestly — the shell
        # would not lock, so the lock checks must not pass.
        class NoPasswordVM(GnomeFakeVM):
            def run(self, cmd, timeout=60):
                if "PasswordMode" in cmd:
                    self.commands.append(cmd)
                    return 0, "i 2"
                return super().run(cmd, timeout)

        clock = SteppedClock([0, 0, 1000])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            ok, detail = driver.gnome_set_live_password(NoPasswordVM())
        self.assertFalse(ok)
        self.assertIn("PasswordMode=2", detail)
        self.assertIn("doas chpasswd rc=0", detail)

    def test_launch_app_exits_before_paint_fails_promptly(self):
        # Round 3: nautilus/Settings started then exited (missing
        # localsearch schema / inactivity) while the driver polled
        # screenshots for 300 s and reported them "alive". The
        # launch must notice the exit, fail promptly, and attach
        # journal evidence.
        class ExitingVM(GnomeFakeVM):
            def __init__(self):
                super().__init__()
                self._pgreps = 0

            def run(self, cmd, timeout=60):
                if "journalctl" in cmd:
                    self.commands.append(cmd)
                    return 0, "Settings schema is not installed"
                if "pgrep" in cmd and "echo yes" in cmd:
                    self.commands.append(cmd)
                    self._pgreps += 1
                    # Alive for the launch probe, dead by the poll.
                    return 0, "yes" if self._pgreps == 1 else "no"
                return super().run(cmd, timeout)

        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            ok, detail = driver.launch_gnome_app(
                ExitingVM(), "nautilus", "nautilus", "app-nautilus",
                display="wayland-0")
        self.assertFalse(ok)
        self.assertIn("exited before its window painted", detail)
        self.assertIn("Settings schema is not installed", detail)

    def test_lock_screen_while_locked(self):
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            vm = GnomeFakeVM()
            vm.shot("before-lock")
            ok, detail = driver.gnome_lock_screen(vm)
        self.assertTrue(ok, detail)
        self.assertEqual(vm.keys, ["shift"])
        self.assertEqual(vm.shots, ["before-lock", "lock-screen"])

    def test_lock_screen_unchanged_frame_fails(self):
        # The lagging evidence: lock-screen identical to the pre-lock
        # frame and the shell says the saver is not active.
        class UnlockedVM(GnomeFakeVM):
            def shot(self, name):
                self.shots.append(name)
                (self.out / f"{name}.ppm").write_bytes(
                    _ppm_bytes(320, 200, _gnome_frame_settings))
                return {"distinct": 42, "black_pct": 12}

            def run(self, cmd, timeout=60):
                if "GetActive" in cmd:
                    self.commands.append(cmd)
                    return 0, "b false"
                return super().run(cmd, timeout)

        clock = SteppedClock([0, 0, 1000])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            vm = UnlockedVM()
            vm.shot("before-lock")
            ok, detail = driver.gnome_lock_screen(vm)
        self.assertFalse(ok)
        self.assertIn("never painted while locked", detail)

    def test_after_unlock_requires_frame_change(self):
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            vm = GnomeFakeVM()
            vm.shot("lock-screen")
            ok, detail = driver.gnome_after_unlock(vm)
        self.assertTrue(ok, detail)

        class StillLockedVM(GnomeFakeVM):
            def shot(self, name):
                self.shots.append(name)
                (self.out / f"{name}.ppm").write_bytes(
                    _ppm_bytes(320, 200, _gnome_frame_lock))
                return {"distinct": 42, "black_pct": 12}

        clock = SteppedClock([0, 0, 1000])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            vm = StillLockedVM()
            vm.shot("lock-screen")
            ok, detail = driver.gnome_after_unlock(vm)
        self.assertFalse(ok)
        self.assertIn("never changed", detail)


class FaseelaStoreCheckTests(unittest.TestCase):
    """faseela-store 0.1.0 ships in every flavor (faseela-repo
    PR #406), so every GUI flavor flow carries the same-named
    "faseela store opens" check with the app-faseela-store shot.
    GNOME/KDE wiring is exercised by their full-flow tests; X11
    (xfce/mate/cinnamon) and Cosmic have no full-flow harness, so
    their wiring is asserted on the flow source. Sway has no
    generic app-launch helper (swaymsg/tree wiring) and nogui has
    no GUI, so neither carries the check yet."""

    def test_store_check_in_gui_flows(self):
        import inspect
        for fn in (driver.test_gnome, driver.test_x11,
                   driver.test_kde, driver.test_cosmic,
                   driver.test_sway, driver.test_hyprland):
            src = inspect.getsource(fn)
            self.assertIn('"faseela store opens"', src, fn.__name__)
            self.assertIn('"app-faseela-store"', src, fn.__name__)
            self.assertIn('"faseela-store"', src, fn.__name__)
        # nogui is the only flavor without the store check.
        self.assertNotIn("faseela store opens",
                         inspect.getsource(driver.test_nogui),
                         "test_nogui")
        # Sway also proves its polkit agent authenticates.
        self.assertIn('"sway polkit agent authenticates"',
                      inspect.getsource(driver.test_sway))
        # Hyprland proves the same via hyprctl Lua dispatcher.
        self.assertIn('"hyprland polkit agent authenticates"',
                      inspect.getsource(driver.test_hyprland))
        # Cinnamon proves its shell agent accepts an empty password.
        self.assertIn('"cinnamon polkit agent authenticates '
                      '(empty password)"',
                      inspect.getsource(driver.test_cinnamon_extras))


class KdeTests(unittest.TestCase):
    """iso-kde driver support, modelled on test_gnome (Wayland),
    not test_x11. No QEMU, no network: sleeps are stubbed out, so
    the full-flow test exercises wiring, not wall-clock waits."""

    def _check(self, name, vm):
        return next(c for c in vm.checks if c["name"] == name)

    def test_flavors_entry(self):
        self.assertEqual(driver.FLAVORS["iso-kde"],
                         ("kde", driver.test_kde))
        self.assertIn("iso-kde", sorted(driver.FLAVORS))
        # Modelled on test_gnome, not aliased to it (and not X11).
        self.assertIsNot(driver.test_kde, driver.test_gnome)
        self.assertIsNot(driver.test_kde, driver.test_cosmic)
        self.assertIsNot(driver.test_kde, driver.test_x11)

    def test_no_screensaver_entry(self):
        # Plasma's lock is kscreenlocker, not a separate saver, and
        # the X11 gsettings pair cannot gate it — the driver disables
        # idle auto-lock via kscreenlockerrc instead — so iso-kde
        # must NOT be in _SCREENSAVER and the helpers must be no-ops
        # for it.
        self.assertNotIn("iso-kde", driver._SCREENSAVER)
        vm = FakeVM()
        driver._set_screensaver(vm, "iso-kde", False)
        driver._deactivate_screensaver(vm, "iso-kde")
        self.assertEqual(vm.commands, [])

    def test_autolock_helper(self):
        vm = FakeVM()
        driver._set_kde_autolock(vm, False)
        self.assertEqual(len(vm.commands), 1)
        self.assertIn("kscreenlockerrc", vm.commands[0])
        self.assertIn("Autolock=false", vm.commands[0])
        self.assertIn("org.kde.screensaver.configure", vm.commands[0])
        driver._set_kde_autolock(vm, True)
        self.assertIn("Autolock=true", vm.commands[1])
        # No kwriteconfig6 dependency: plain shell + dbus-send.
        self.assertNotIn("kwriteconfig", "\n".join(vm.commands))
        self.assertNotIn("qdbus", "\n".join(vm.commands))

    def test_wayland_display_read_from_shell_environ(self):
        # Fixture is the guest command's output AFTER its
        # `grep ^WAYLAND_DISPLAY= | cut -d= -f2` (bare display name).
        # The probe reads plasmashell's environ, NOT kwin_wayland's:
        # kwin never carries WAYLAND_DISPLAY (it creates the socket),
        # so the old probe returned "" on a healthy session
        # (gui-test 48602965375: session alive, wayland-1 present).
        vm = FakeVM(run_script=["wayland-1\n"])
        self.assertEqual(driver.kde_wayland_display(vm), "wayland-1")
        self.assertIn("plasmashell", vm.commands[0])
        self.assertIn("environ", vm.commands[0])
        self.assertNotIn("kwin_wayland", "\n".join(vm.commands))
        # Whatever the session reports is used, not a hardcoded name.
        vm = FakeVM(run_script=["wayland-0\n"])
        self.assertEqual(driver.kde_wayland_display(vm), "wayland-0")
        # Fallback: plasmashell alive but the var missing from its
        # environ -> the wayland-* socket in /run/user/1000/.
        vm = FakeVM(run_script=["", "wayland-1\n"])
        self.assertEqual(driver.kde_wayland_display(vm), "wayland-1")
        self.assertEqual(len(vm.commands), 2)
        self.assertIn("wayland-*", vm.commands[1])
        # Dead session -> "" (no live compositor): both probes empty,
        # and the old wayland-0 fallback was the GREETER's display, so
        # app launches ran against a socket the live user cannot reach
        # and each burned its whole wait (gui-test 48563325529).
        vm = FakeVM(run_script=["", ""])
        self.assertEqual(driver.kde_wayland_display(vm), "")
        self.assertEqual(len(vm.commands), 2)

    def test_launch_wayland_app_fails_fast_without_display(self):
        # An empty display means no live compositor: the launch must
        # fail immediately instead of waiting out APP_WAIT against a
        # guessed display. No guest command is sent at all.
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            vm = FakeVM()
            ok, detail = driver.launch_wayland_app(
                vm, "dolphin", "dolphin", "app-dolphin", wait=600,
                display="")
            self.assertFalse(ok)
            self.assertIn("no live Wayland display", detail)
            self.assertEqual(vm.commands, [])

    def test_kde_theme_check(self):
        vm = KdeFakeVM()
        ok, detail = driver.kde_theme_check(vm)
        self.assertTrue(ok, detail)
        self.assertIn("FaseelaDark", detail)
        self.assertIn("Faseela-Dark", detail)
        # Plasma side wrong -> fails even when GTK is right.
        vm = FakeVM(run_script=["Name=BreezeLight\nTheme=Papirus\n",
                                "'Faseela-Dark'\n'Faseela'\n"])
        ok, _ = driver.kde_theme_check(vm)
        self.assertFalse(ok)
        self.assertIn("kdeglobals", vm.commands[0])

    def test_greeter_login_sddm_autologin_path(self):
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            vm = KdeFakeVM()
            self.assertTrue(driver.greeter_login_sddm(vm))
        self.assertIn("systemctl is-active sddm", vm.commands[0])
        # Autologin: no greeter, no keys, no greeter-paints check.
        self.assertEqual(vm.keys, [])
        self.assertEqual(vm.typed, [])
        self.assertFalse(any(c["name"] == "greeter paints"
                             for c in vm.checks))
        check = self._check("sddm autologin starts a session", vm)
        self.assertTrue(check["ok"])
        self.assertIn("live session on seat0", check["detail"])
        # The session-manager probe is pgrep -f over the Plasma
        # session binaries (kwin_wayland / plasmashell / ksmserver),
        # bracketed so it cannot match its own command line.
        probe = next(c for c in vm.commands if "loginctl" in c)
        self.assertIn("[k]win_wayland", probe)
        self.assertIn("[p]lasmashell", probe)
        self.assertIn("[k]smserver", probe)

    def test_greeter_login_sddm_inactive(self):
        vm = FakeVM(run_script=["inactive"])
        self.assertFalse(driver.greeter_login_sddm(vm))
        check = self._check("greeter: sddm active", vm)
        self.assertFalse(check["ok"])
        self.assertEqual(vm.keys, [])
        self.assertFalse(any(c["name"] == "sddm autologin starts a session"
                             for c in vm.checks))

    def test_greeter_login_sddm_autologin_fails_then_greeter_login(self):
        # Autologin failed (SDDM fell back to the greeter): the
        # session poll answers "no" until the autologin deadline
        # passes, then the greeter login succeeds. The autologin
        # check must still fail — manual login must not mask that
        # the shipped live behavior broke — while the greeter-login
        # check passes. The clock is stepped: the autologin poll
        # runs once, then the deadline is already past.
        class AutologinFailsVM(KdeFakeVM):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.polls = 0

            def run(self, cmd, timeout=60):
                if "list-sessions --no-legend" in cmd:
                    self.polls += 1
                    if self.polls <= 1:
                        self.commands.append(cmd)
                        return 0, "no"
                return super().run(cmd, timeout)

        clock = SteppedClock([0.0, 0.0, 1000.0,  # autologin: compute, check, check
                              1000.0, 1000.0])   # greeter login: compute, check
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            vm = AutologinFailsVM()
            self.assertTrue(driver.greeter_login_sddm(vm))
        self.assertFalse(
            self._check("sddm autologin starts a session", vm)["ok"])
        self.assertTrue(self._check("greeter paints", vm)["ok"])
        self.assertTrue(
            self._check("sddm greeter login starts a session", vm)["ok"])
        # Type `live`, then two Enters: username, empty password.
        self.assertEqual(vm.typed, ["live"])
        self.assertEqual(vm.keys, ["ret", "ret"])

    def test_greeter_login_sddm_never_paints(self):
        # Autologin never starts a session AND the greeter never
        # paints: fail fast (the stepped clock ends the autologin
        # poll after one "no" — the real 180 s deadline would spin
        # the test for three minutes).
        class NoSessionVM(KdePollingFakeVM):
            def run(self, cmd, timeout=60):
                if "list-sessions --no-legend" in cmd:
                    self.commands.append(cmd)
                    return 0, "no"
                return super().run(cmd, timeout)

        clock = SteppedClock([0.0, 0.0, 1000.0])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            vm = NoSessionVM([
                PaintPredicateTests.BLACK_KERNEL_TEXT,
                PaintPredicateTests.BLACK_KERNEL_TEXT,
            ])
            self.assertFalse(driver.greeter_login_sddm(vm))
        self.assertFalse(self._check("greeter paints", vm)["ok"])
        self.assertEqual(vm.keys, [])
        self.assertEqual(vm.typed, [])

    def test_kde_extras(self):
        vm = KdeFakeVM()
        driver.test_kde_extras(vm)
        self.assertTrue(self._check("session type is wayland", vm)["ok"])
        self.assertTrue(self._check("session desktop is KDE", vm)["ok"])

    def test_kde_extras_x11_session_fails(self):
        class X11VM(KdeFakeVM):
            def run(self, cmd, timeout=60):
                if "-p Type" in cmd:
                    self.commands.append(cmd)
                    return 0, "Type=x11"
                return super().run(cmd, timeout)

        vm = X11VM()
        driver.test_kde_extras(vm)
        self.assertFalse(self._check("session type is wayland", vm)["ok"])

    def test_kde_extras_non_kde_desktop_fails(self):
        class GnomeDesktopVM(KdeFakeVM):
            def run(self, cmd, timeout=60):
                if "XDG_SESSION_DESKTOP" in cmd:
                    self.commands.append(cmd)
                    return 0, "GNOME\n"
                return super().run(cmd, timeout)

        vm = GnomeDesktopVM()
        driver.test_kde_extras(vm)
        self.assertFalse(self._check("session desktop is KDE", vm)["ok"])

    def test_full_kde_flow(self):
        # The flat-colour frames AppletFakeVM writes cannot pass the
        # Dolphin check (no icon column, arbitrary luminance), so the
        # poll-dolphin shots carry a real dark-with-icons frame.
        class FullKdeDolphinVM(AppletFakeVM):
            def shot(self, name):
                if name.startswith("poll-dolphin-"):
                    self.shots.append(name)
                    (self.out / f"{name}.ppm").write_bytes(
                        _ppm_bytes(320, 200, _dolphin_frame_dark_icons))
                    return {"distinct": 42, "black_pct": 12}
                return super().shot(name)

        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            vm = FullKdeDolphinVM()
            driver.test_kde(vm)
        self.assertEqual(
            [c["name"] for c in vm.checks],
            ["sddm autologin starts a session",
             "desktop paints",
             "session processes alive",
             "audio stack answers (pactl/wpctl)",
             "theme Faseela-Dark / Faseela",
             "systemd: 0 failed units",
             "NetworkManager active + enabled, networkd inactive",
             "dolphin opens",
             "dolphin dark with icons",
             "konsole opens",
             "faseela store opens",
             "firefox installed",
             "firefox opens (firefox-bin alive)",
             "no QML shell-load errors (panel/overview load)",
             "application launcher (kickoff) opens",
             "power & battery applet opens",
             "PAM sddm + kde services exist (nullok)",
             "lock screen paints",
             "lock screen unlocks with empty password",
             "session type is wayland",
             "session desktop is KDE"])
        self.assertTrue(all(c["ok"] for c in vm.checks))
        # Autologin path: no greeter keys. Esc closes the launcher
        # after the kickoff check; a Shift wake before the lock shot,
        # two Enters at the lock screen.
        self.assertEqual(vm.keys, ["esc", "shift", "ret", "ret"])
        self.assertEqual(vm.typed, [])
        self.assertEqual(vm.shots, ["app-dolphin", "poll-dolphin-1",
                                    "app-konsole", "app-faseela-store",
                                    "app-firefox", "before-kickoff",
                                    "poll-kickoff-1", "after-kickoff-close",
                                    "before-battery", "poll-battery-1",
                                    "after-battery-close", "lock-screen",
                                    "after-unlock"])
        joined = "\n".join(vm.commands)
        self.assertIn("systemctl is-active sddm", joined)
        self.assertIn("Autolock=false", joined)
        self.assertIn("Autolock=true", joined)
        self.assertIn("WAYLAND_DISPLAY=wayland-0", joined)
        self.assertIn("MOZ_ENABLE_WAYLAND=1 firefox about:blank", joined)
        self.assertIn("firefox-bin", joined)
        self.assertIn("kdeglobals", joined)
        self.assertIn("kwin_wayland", joined)
        self.assertIn("plasmashell", joined)
        self.assertIn("ksmserver", joined)
        self.assertIn("kded6", joined)
        self.assertIn("dolphin", joined)
        self.assertIn("konsole", joined)
        self.assertIn("faseela-store", joined)
        self.assertIn("/etc/pam.d/sddm", joined)
        self.assertIn("/etc/pam.d/kde", joined)
        self.assertIn("journalctl -b", joined)
        self.assertIn("invokeShortcut", joined)
        self.assertIn("activate application launcher", joined)
        self.assertIn("plasmawindowed org.kde.plasma.battery", joined)
        self.assertIn("pkill -x plasmawindowed", joined)
        # The session-manager probe is pgrep -f on the Plasma
        # session binaries; the transient startplasma leader must
        # not be probed, and no other flavor's session binary may
        # appear.
        self.assertIn("pgrep -u live -f '[k]win_wayland|[p]lasmashell|"
                      "[k]smserver'", joined)
        self.assertNotIn("startplasma", joined)
        self.assertNotIn("gnome-session", joined)
        # The lock awk takes the live session on seat0 explicitly —
        # session numbering varies between boots.
        self.assertIn("$3==\"live\" && $4==\"seat0\"", joined)
        self.assertIn("lock-session", joined)
        # KDE is Wayland + SDDM: nothing X11/LightDM/GDM-shaped may run.
        self.assertNotIn("lightdm", joined)
        self.assertNotIn("gdm", joined)
        self.assertNotIn("xprobe", joined)
        self.assertNotIn("wayland-1", joined)
        self.assertNotIn("org.mate", joined)
        self.assertNotIn("xfconf", joined)

    def test_unlock_evidenced_by_frame_not_locked_hint(self):
        # Same lesson as GNOME (proving run 48468454485): LockedHint
        # is not unlock evidence — the after-unlock painted frame
        # is. The unlock check must pass on a painted frame even if
        # LockedHint (wrongly) still reads "yes".
        class LockedHintYesVM(KdeFakeVM):
            def run(self, cmd, timeout=60):
                if "LockedHint" in cmd:
                    self.commands.append(cmd)
                    return 0, "LockedHint=yes"
                return super().run(cmd, timeout)

        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            vm = LockedHintYesVM()
            driver.test_kde(vm)
        check = self._check("lock screen unlocks with empty password", vm)
        self.assertTrue(check["ok"])
        self.assertIn("LockedHint=yes", check["detail"])


class LxqtTests(unittest.TestCase):
    """iso-lxqt driver support: LightDM + X11 like xfce/mate/cinnamon
    (test_x11 flow), with LXQt-specific extras. No QEMU, no network."""

    def _check(self, name, vm):
        return next(c for c in vm.checks if c["name"] == name)

    def test_flavors_entry(self):
        self.assertEqual(driver.FLAVORS["iso-lxqt"], ("lxqt", None))
        self.assertIn("iso-lxqt", sorted(driver.FLAVORS))
        # Greeter-login fallback must know the session binary.
        self.assertIn("lxqt-session", driver.SESSION_BINARIES)

    def test_no_screensaver_entry(self):
        # lxqt-powermanagement's idleness watcher is disabled by
        # default (isIdlenessWatcherEnabled default false), so there
        # is no saver to grab the keyboard mid-test and iso-lxqt must
        # NOT be in _SCREENSAVER; the helpers are no-ops for it.
        self.assertNotIn("iso-lxqt", driver._SCREENSAVER)
        vm = FakeVM()
        driver._set_screensaver(vm, "iso-lxqt", False)
        driver._deactivate_screensaver(vm, "iso-lxqt")
        self.assertEqual(vm.commands, [])

    def test_polkit_dialog_detection(self):
        # GUI 49503532262: dialog painted, OCR read the body and
        # the Identity label, but the old Cinnamon detection
        # (Authenticate word / blue blob) never matched LXQt's
        # dark OK button. Markers + Identity -> entry point;
        # markers alone or label alone -> no dialog.
        def word(text, x, y, w=60, h=16):
            return {"text": text, "x": x, "y": y, "w": w, "h": h,
                    "conf": 90.0}
        words = [word("Authentication", 498, 268, 110),
                 word("is", 612, 268, 14), word("needed", 630, 268),
                 word("super", 760, 268), word("user", 805, 268),
                 word("Identity:", 418, 326, 55)]
        self.assertEqual(driver._lxqt_polkit_dialog(words),
                         (670, 361))
        self.assertIsNone(driver._lxqt_polkit_dialog(words[:-1]))
        self.assertIsNone(driver._lxqt_polkit_dialog(words[-1:]))
        self.assertIsNone(driver._lxqt_polkit_dialog([]))

    def test_extras_fail_honestly_on_empty_guest(self):
        # Every extras check must FAIL (not skip/pass) when the guest
        # reports nothing: no defaults, no wallpaper, no layout, no
        # daemons, no installer icon, no tools, no polkit agent.
        vm = FakeVM()
        # session_procs_alive polls until its wait expires; with
        # sleep stubbed that is a busy loop, so stub the poll itself.
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver, "session_procs_alive",
                                  return_value=(False, "missing: all")):
            driver.test_lxqt_extras(vm)
        names = [c["name"] for c in vm.checks]
        self.assertEqual(len(names), 10)
        for c in vm.checks:
            self.assertFalse(c["ok"], c["name"])

    def test_extras_pass_on_healthy_guest(self):
        vm = FakeVM(run_script=[
            "theme=dark\nicon_theme=Faseela\nwindow_color=#2b2b2b\n",
            "Wallpaper=/usr/share/backgrounds/faseela/default.png\n"
            "wallpaper-file-ok\n",
            "layout:     us,ara\noptions:    grp:alt_shift_toggle\n",
            "plugins=fancymenu,kbindicator,worldclock\n"
            "panelSize=40\n1\n",
            "installer-icon-ok\nfaseela-install.desktop\n",
            "2\nhelp-entry-ok\n",
            "/usr/bin/lpstat\n/usr/bin/system-config-printer\n"
            "/usr/bin/blueman-manager\n/usr/bin/bluetoothctl\n"
            "enabled\nenabled\ndone\n",
            "<name>Faseela-Dark</name>\nthemerc-ok\n",
            # lxqt_polkit_check: agent missing -> honest failure is
            # covered above; here stub it out via agent-no path is
            # not wanted, so this entry is the agent probe and the
            # check is asserted separately below.
            "agent-no\n",
        ])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(
                    driver, "session_procs_alive",
                    return_value=(True, "all 4 session processes alive")):
            driver.test_lxqt_extras(vm)
        for c in vm.checks[:-1]:
            self.assertTrue(c["ok"], c["name"] + ": " + c["detail"])
        # Polkit check fails honestly when the agent is absent.
        self.assertFalse(vm.checks[-1]["ok"])
        self.assertIn("not running", vm.checks[-1]["detail"])

    def test_shortcut_help_fails_when_file_missing(self):
        # iso-openbox GUI 49599722861: shortcuts.txt lived under
        # /usr/share/doc, split into an uninstalled -doc subpackage.
        # The LXQt check passed anyway because grep printed nothing
        # and the first line was help-entry-ok. It must fail now.
        vm = FakeVM(run_script=[
            "theme=dark\nicon_theme=Faseela\nwindow_color=#2b2b2b\n",
            "Wallpaper=/usr/share/backgrounds/faseela/default.png\n"
            "wallpaper-file-ok\n",
            "layout:     us,ara\noptions:    grp:alt_shift_toggle\n",
            "plugins=fancymenu,kbindicator,worldclock\n"
            "panelSize=40\n1\n",
            "installer-icon-ok\nfaseela-install.desktop\n",
            "help-entry-ok\n",
            "/usr/bin/lpstat\n/usr/bin/system-config-printer\n"
            "/usr/bin/blueman-manager\n/usr/bin/bluetoothctl\n"
            "enabled\nenabled\ndone\n",
            "<name>Faseela-Dark</name>\nthemerc-ok\n",
            "agent-no\n",
        ])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(
                    driver, "session_procs_alive",
                    return_value=(True, "all 4 session processes alive")):
            driver.test_lxqt_extras(vm)
        help_checks = [c for c in vm.checks
                       if c["name"] == "keyboard-shortcut help (EN/AR) installed"]
        self.assertEqual(len(help_checks), 1)
        self.assertFalse(help_checks[0]["ok"])


class QmlShellErrorsTests(unittest.TestCase):
    """Bug 12 (gui-test run 48636351052, iso-kde): the driver passed
    16/16 with a dead panel — Panel.qml failed to load (missing
    org.kde.kwindowsystem QML module) and the KWin overview failed
    (missing org.kde.milou), but every check only tested that
    processes exist. The journal is the reliable signal:
    org.kde.PlasmaShell.evaluateScript does NOT exist in Plasma
    6.8.4, so panels().length cannot be probed that way."""

    def test_clean_journal_passes(self):
        vm = FakeVM(run_script=[""])
        ok, detail = driver.qml_shell_errors(vm)
        self.assertTrue(ok, detail)
        self.assertIn("journalctl -b", vm.commands[0])

    def test_panel_qml_error_fails(self):
        vm = FakeVM(run_script=[
            "Dec 10 23:03:24 faseela plasmashell[465]: There was a problem "
            "loading QUrl(\"file:///usr/share/plasma/shells/org.kde.plasma.desktop/contents/views/Panel.qml\") "
            "Please check your installation. QList(file:///usr/share/plasma/shells/org.kde.plasma.desktop/contents/views/Panel.qml:15:1: "
            "module \"org.kde.kwindowsystem\" is not installed\n"])
        ok, detail = driver.qml_shell_errors(vm)
        self.assertFalse(ok)
        self.assertIn("kwindowsystem", detail)

    def test_overview_milou_error_fails(self):
        vm = FakeVM(run_script=[
            "Dec 10 23:01:42 faseela kwin_wayland_wrapper[441]: Failed to load overview: "
            "\"qrc:/qt/qml/org/kde/kwin/overview/Main.qml:15:1: module \"org.kde.milou\" is not installed\"\n"])
        ok, detail = driver.qml_shell_errors(vm)
        self.assertFalse(ok)
        self.assertIn("milou", detail)


def _ppm_bytes(w, h, fn):
    """A tiny P6 PPM: fn(x, y) -> (r, g, b)."""
    hdr = f"P6\n{w} {h}\n255\n".encode()
    body = bytearray()
    for y in range(h):
        for x in range(w):
            body += bytes(fn(x, y))
    return hdr + bytes(body)


class AppletFakeVM(KdeFakeVM):
    """KdeFakeVM for the applet checks: scripted journal + battery log
    and scripted dbus-send result. shot() (inherited) writes real PPMs
    whose flat colour changes every shot, so a region poll sees the
    popup open on its first poll — or never, when changing_shots is
    False."""

    def __init__(self, *args, journal="", battery_log="",
                 shortcut_rc=0, changing_shots=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.journal = journal
        self.battery_log = battery_log
        self.shortcut_rc = shortcut_rc
        self.changing_shots = changing_shots

    def run(self, cmd, timeout=60):
        if "invokeShortcut" in cmd:
            self.commands.append(cmd)
            if self.shortcut_rc == 0:
                return 0, "method return sender=:1.1\nSHORTCUT_RC=0"
            return 1, ("Error org.freedesktop.DBus.Error.ServiceUnknown: "
                       "The name org.kde.kglobalaccel was not provided\n"
                       "SHORTCUT_RC=1")
        if "journalctl -b" in cmd:
            self.commands.append(cmd)
            return 0, self.journal
        if "/tmp/app-battery.log" in cmd:
            self.commands.append(cmd)
            return 0, self.battery_log
        return super().run(cmd, timeout)


class PpmRegionChangedTests(unittest.TestCase):
    """Region-diff helper: the applet checks judge 'it opened' by a
    pixel change in the popup's region, never by the process alone."""

    def _write(self, tmp, name, w, h, fn):
        p = Path(tmp) / name
        p.write_bytes(_ppm_bytes(w, h, fn))
        return p

    def test_identical_frames_do_not_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = self._write(tmp, "a.ppm", 64, 48, lambda x, y: (10, 20, 30))
            b = self._write(tmp, "b.ppm", 64, 48, lambda x, y: (10, 20, 30))
            frac, _ = driver.ppm_region_changed(a, b, (0.0, 0.0, 1.0, 1.0))
            self.assertEqual(frac, 0.0)

    def test_change_inside_box_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = self._write(tmp, "a.ppm", 64, 48, lambda x, y: (10, 20, 30))
            b = self._write(tmp, "b.ppm", 64, 48,
                            lambda x, y: (200, 20, 30) if x < 32 else (10, 20, 30))
            frac, _ = driver.ppm_region_changed(a, b, (0.0, 0.0, 0.5, 1.0))
            self.assertGreater(frac, 0.9)

    def test_change_outside_box_does_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = self._write(tmp, "a.ppm", 64, 48, lambda x, y: (10, 20, 30))
            b = self._write(tmp, "b.ppm", 64, 48,
                            lambda x, y: (200, 20, 30) if x >= 32 else (10, 20, 30))
            frac, _ = driver.ppm_region_changed(a, b, (0.0, 0.0, 0.5, 1.0))
            self.assertEqual(frac, 0.0)

    def test_small_change_below_threshold_does_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = self._write(tmp, "a.ppm", 64, 48, lambda x, y: (100, 100, 100))
            b = self._write(tmp, "b.ppm", 64, 48, lambda x, y: (110, 100, 100))
            frac, _ = driver.ppm_region_changed(a, b, (0.0, 0.0, 1.0, 1.0))
            self.assertEqual(frac, 0.0)

    def test_missing_file_is_zero_not_an_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = self._write(tmp, "a.ppm", 64, 48, lambda x, y: (10, 20, 30))
            frac, detail = driver.ppm_region_changed(
                a, Path(tmp) / "nope.ppm", (0.0, 0.0, 1.0, 1.0))
            self.assertEqual(frac, 0.0)
            self.assertIn("unreadable", detail)

    def test_different_sizes_are_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = self._write(tmp, "a.ppm", 64, 48, lambda x, y: (10, 20, 30))
            b = self._write(tmp, "b.ppm", 32, 48, lambda x, y: (10, 20, 30))
            frac, detail = driver.ppm_region_changed(
                a, b, (0.0, 0.0, 1.0, 1.0))
            self.assertEqual(frac, 0.0)
            self.assertIn("size changed", detail)


class PrimaryButtonBlobTests(unittest.TestCase):
    """GUI 49003266616: OCR read the detail page's white-on-blue
    Install button as 'aysall' for the full poll, so install /
    installed / remove failed without a click. The button is now
    located by its accent fill. Fixture geometry is the evidence
    frame's: 190x42 button at (1043,223), centre (1137,243)."""

    DARK = (30, 30, 30)
    ACCENT_DARK = (10, 111, 248)   # #0A6FF8
    ACCENT_LIGHT = (0, 113, 227)   # #0071E3
    REGION = (700, 100, 1280, 400)

    def _frame(self, tmp, button=None, extra=None):
        def fn(x, y):
            if button and button[0] <= x < button[0] + button[2] \
                    and button[1] <= y < button[1] + button[3]:
                # White label glyphs inside the fill.
                if button[1] + 16 <= y < button[1] + 26 \
                        and button[0] + 60 <= x < button[0] + 130 \
                        and x % 7 < 4:
                    return (255, 255, 255)
                return button[4]
            if extra:
                got = extra(x, y)
                if got:
                    return got
            return self.DARK
        p = Path(tmp) / "frame.ppm"
        p.write_bytes(_ppm_bytes(1280, 800, fn))
        return p

    def test_evidence_geometry_button_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._frame(tmp, button=(1043, 223, 190, 42,
                                         self.ACCENT_DARK))
            blob = driver.find_primary_button(p, self.REGION)
            self.assertIsNotNone(blob)
            self.assertEqual((blob["cx"], blob["cy"]), (1137, 243))
            self.assertEqual((blob["w"], blob["h"]), (190, 42))

    def test_light_accent_and_red_remove_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            for colour in (self.ACCENT_LIGHT, (220, 60, 50)):
                p = self._frame(tmp, button=(1043, 223, 190, 42, colour))
                blob = driver.find_primary_button(p, self.REGION)
                self.assertIsNotNone(blob, colour)
                self.assertEqual(blob["cx"], 1137)

    def test_no_button_no_blob(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Accent link text strokes + lapis wallpaper patch only.
            def extra(x, y):
                if 286 <= x < 397 and 256 <= y < 265 and x % 5 < 3:
                    return (64, 156, 255)
                if x >= 1100 and y < 200:
                    return (15, 25, 108)
                return None
            p = self._frame(tmp, extra=extra)
            self.assertIsNone(
                driver.find_primary_button(p, (140, 100, 1280, 400)))

    def test_button_outside_region_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._frame(tmp, button=(1043, 223, 190, 42,
                                         self.ACCENT_DARK))
            # Plan-dialog region excludes the detail button behind it.
            self.assertIsNone(driver.find_primary_button(
                p, (320, 120, 960, 700), pick="lowest"))

    def test_lowest_picks_dialog_button(self):
        with tempfile.TemporaryDirectory() as tmp:
            def extra(x, y):
                if 760 <= x < 880 and 180 <= y < 222:
                    return self.ACCENT_DARK
                return None
            p = self._frame(tmp, button=(760, 560, 120, 42,
                                         self.ACCENT_DARK),
                            extra=extra)
            blob = driver.find_primary_button(
                p, (320, 120, 960, 700), pick="lowest")
            self.assertEqual(blob["cy"], 580)

    def test_small_dialog_confirm_found(self):
        # GUI 49026326995: plan dialog confirm measured 50x26 at
        # (853,657), centre (877,669); the old 70px width floor
        # excluded it and the dialog sat open for 900 s.
        with tempfile.TemporaryDirectory() as tmp:
            p = self._frame(tmp, button=(853, 657, 50, 26,
                                         self.ACCENT_DARK))
            blob = driver.find_primary_button(
                p, (320, 120, 960, 700), pick="lowest")
            self.assertIsNotNone(blob)
            self.assertEqual((blob["cx"], blob["cy"]), (877, 669))
            self.assertEqual((blob["w"], blob["h"]), (50, 26))

    def test_square_letter_tile_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._frame(tmp, button=(760, 560, 64, 64,
                                         self.ACCENT_DARK))
            self.assertIsNone(driver.find_primary_button(
                p, (320, 120, 960, 700), pick="lowest"))

    def test_ocr_fallback_ignores_plan_row_verb(self):
        # GUI 49026326995: with no blob found, OCR fallback clicked
        # "Install" in the plan row (y=285), not the confirm.
        vm = FakeVM()
        words = [_ocr_word("Install", 465, 285),
                 _ocr_word("Cancel", 800, 660)]
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver, "ocr_words",
                                  lambda v, s: list(words)):
            ok, detail = driver.click_primary(
                vm, "Install", 0, "install-plan",
                region=(320, 120, 960, 700), pick="lowest")
        self.assertFalse(ok)
        self.assertEqual(vm.clicks, [])

    def test_error_dialog_fails_fast_and_dismisses(self):
        # GUI 49007415270: the plan dry-run error dialog stayed
        # modal and sank the updates-page check behind it.
        vm = FakeVM()
        words = [_ocr_word("Something", 500, 200),
                 _ocr_word("wrong", 700, 200),
                 _ocr_word("OK", 850, 620)]
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver, "ocr_words",
                                  lambda v, s: list(words)):
            ok, detail = driver.click_primary(
                vm, "Install", 180, "install-plan",
                region=(320, 120, 960, 700), pick="lowest")
        self.assertFalse(ok)
        self.assertIn("error dialog", detail)
        self.assertEqual(vm.clicks, [(880, 630)])

    def test_norm_word_strips_curly_quotes(self):
        # GUI 49011042749 OCR: the dialog button read as "“OK".
        self.assertEqual(driver._norm_word("“OK"), "ok")
        self.assertEqual(driver._norm_word("(Install)."), "install")
        self.assertEqual(driver._norm_word("faseela-store"),
                         "faseela-store")


class KickoffTests(unittest.TestCase):
    """Bug 13 (gui-test 48681147573 passed 17/17 without ever opening
    kickoff; Jana found it broken live 2026-12-11): the launcher must
    be opened for real, and the check must fail when the menu never
    appears — not pass on the absence of an error dialog alone."""

    COREADDONS_LINE = (
        "Dec 11 00:35:11 faseela plasmashell[465]: "
        "qrc:/qt/qml/plasma/applet/org/kde/plasma/kickoff/Header.qml:18:1: "
        "module \"org.kde.coreaddons\" is not installed\n")

    def _run(self, vm):
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            return driver.kickoff_opens(vm)

    def test_menu_opens_and_journal_clean_passes(self):
        ok, detail = self._run(AppletFakeVM())
        self.assertTrue(ok, detail)
        self.assertIn("region changed", detail)

    def test_coreaddons_error_fails(self):
        ok, detail = self._run(AppletFakeVM(journal=self.COREADDONS_LINE))
        self.assertFalse(ok)
        self.assertIn("coreaddons", detail)

    def test_shortcut_failure_fails(self):
        ok, detail = self._run(AppletFakeVM(shortcut_rc=1))
        self.assertFalse(ok)
        self.assertIn("invokeShortcut failed", detail)

    def test_menu_never_opens_fails(self):
        clock = SteppedClock(list(range(0, 200, 10)))
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            ok, detail = driver.kickoff_opens(
                AppletFakeVM(changing_shots=False))
        self.assertFalse(ok)
        self.assertIn("never opened", detail)

    def test_error_dialog_still_closes_the_menu(self):
        # Even on failure the menu/dialog is dismissed with Esc, so the
        # lock-flow screenshots that follow stay clean.
        vm = AppletFakeVM(journal=self.COREADDONS_LINE)
        ok, _ = self._run(vm)
        self.assertFalse(ok)
        self.assertIn("esc", vm.keys)
        self.assertIn("after-kickoff-close", vm.shots)


class BatteryTests(unittest.TestCase):
    """Bug 13 (same run): the battery applet must be opened for real.
    Its QML errors go to plasmawindowed's stderr, not the journal, so
    the log file is the error signal."""

    COREADDONS_LINE = (
        "qrc:/qt/qml/plasma/applet/org/kde/plasma/battery/main.qml:15:1: "
        "module \"org.kde.coreaddons\" is not installed\n")

    def _run(self, vm):
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            return driver.battery_applet_opens(vm, "wayland-0")

    def test_window_opens_and_logs_clean_passes(self):
        ok, detail = self._run(AppletFakeVM())
        self.assertTrue(ok, detail)
        self.assertIn("region changed", detail)

    def test_coreaddons_error_in_log_fails(self):
        ok, detail = self._run(
            AppletFakeVM(battery_log=self.COREADDONS_LINE))
        self.assertFalse(ok)
        self.assertIn("coreaddons", detail)

    def test_coreaddons_error_in_journal_fails(self):
        ok, detail = self._run(AppletFakeVM(journal=self.COREADDONS_LINE))
        self.assertFalse(ok)
        self.assertIn("coreaddons", detail)

    def test_no_display_fails_fast(self):
        # A dead session must not burn the whole plasmawindowed wait.
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            ok, detail = driver.battery_applet_opens(AppletFakeVM(), "")
        self.assertFalse(ok)
        self.assertIn("no live Wayland display", detail)

    def test_plasmawindowed_missing_fails(self):
        class NoWindowedVM(AppletFakeVM):
            def run(self, cmd, timeout=60):
                if "command -v plasmawindowed" in cmd:
                    self.commands.append(cmd)
                    return 0, "none"
                return super().run(cmd, timeout)

        ok, detail = self._run(NoWindowedVM())
        self.assertFalse(ok)
        self.assertIn("plasmawindowed not installed", detail)

    def test_window_never_opens_fails(self):
        clock = SteppedClock(list(range(0, 400, 10)))
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            ok, detail = driver.battery_applet_opens(
                AppletFakeVM(changing_shots=False), "wayland-0")
        self.assertFalse(ok)
        self.assertIn("never opened", detail)

    def test_window_is_killed_afterwards(self):
        vm = AppletFakeVM()
        ok, _ = self._run(vm)
        self.assertTrue(ok)
        self.assertIn("pkill -x plasmawindowed",
                      "\n".join(vm.commands))
        self.assertIn("after-battery-close", vm.shots)


# Dolphin dark-with-icons fixtures (320x200): window rect x 64-255,
# y 22-165; title bar y 22-30; sidebar x 64-100; icon column x 68-84;
# interior box (0.40-0.70, 0.30-0.70) = x 128-224, y 60-140. The
# geometry mirrors the real 1280x800 captures (window left edge
# 64/320 = 255/1280).
_DOLPHIN_LAPIS = (15, 25, 108)
_DOLPHIN_DARK = (22, 22, 22)
_DOLPHIN_LIGHT = (245, 245, 245)
_DOLPHIN_TITLE = (35, 35, 35)
_DOLPHIN_ICON = (58, 123, 213)  # folder blue, 16px Breeze folder
# Faseela's own folder blue (folder.svg #93a9cf) and its near-white
# detail (#ffffff blended): Faseela icons are PALE (saturation 60),
# which is why the first saturation-based metric could not see them
# (gui-test 48851031144: interior lum 22, 0 dense cells at sat > 80
# although the icons visibly render). Two-tone fixtures mirror the
# real icons, which always carry white details on the blue body.
_DOLPHIN_FASEELA_ICON = (147, 169, 207)
_DOLPHIN_ICON_DETAIL = (235, 240, 245)
# Light-theme selection band (Breeze): the selected Places row in
# the iconless frames, pale blue (194,224,245) across the sidebar.
_DOLPHIN_SELECTION = (194, 224, 245)
_DOLPHIN_ICON_ROWS = (70, 95, 120, 145)


def _dolphin_frame_window(x, y, bg, icons, icon=_DOLPHIN_ICON):
    if not (64 <= x < 256 and 22 <= y < 166):
        return _DOLPHIN_LAPIS
    if y < 31:
        return _DOLPHIN_TITLE
    if icons and 68 <= x < 84 and any(
            yc - 8 <= y < yc + 8 for yc in _DOLPHIN_ICON_ROWS):
        # White front-face detail, like the real folder icons:
        # without it a solid block fills its cell, the cell mode
        # becomes the icon colour, and the contrast metric sees
        # only a few background pixels (see _dolphin_icon_cells).
        if 70 <= x < 82 and any(
                yc - 2 <= y < yc + 6 for yc in _DOLPHIN_ICON_ROWS):
            return _DOLPHIN_ICON_DETAIL
        return icon
    return bg


def _dolphin_frame_bare(x, y):
    return _DOLPHIN_LAPIS


def _dolphin_frame_light(x, y):
    return _dolphin_frame_window(x, y, _DOLPHIN_LIGHT, False)


def _dolphin_frame_light_icons(x, y):
    return _dolphin_frame_window(x, y, _DOLPHIN_LIGHT, True)


def _dolphin_frame_dark(x, y):
    return _dolphin_frame_window(x, y, _DOLPHIN_DARK, False)


def _dolphin_frame_dark_icons(x, y):
    return _dolphin_frame_window(x, y, _DOLPHIN_DARK, True)


def _dolphin_frame_dark_faseela_icons(x, y):
    return _dolphin_frame_window(
        x, y, _DOLPHIN_DARK, True, icon=_DOLPHIN_FASEELA_ICON)


def _dolphin_frame_light_selection(x, y):
    """Light frame, no icons, with the selected Home row painted as
    a flat pale-blue band across the sidebar — the confounder in
    the iconless runs (gui-tests 48804294013/48843572085). A flat
    band must not fake dense icon cells."""
    if not (64 <= x < 256 and 22 <= y < 166):
        return _DOLPHIN_LAPIS
    if y < 31:
        return _DOLPHIN_TITLE
    if 64 <= x < 100 and 62 <= y < 78:
        return _DOLPHIN_SELECTION
    return _DOLPHIN_LIGHT


class DolphinFakeVM(KdeFakeVM):
    """KdeFakeVM whose shots are scripted Dolphin frames (320x200)
    and whose serial answers the diagnostics probes."""

    def __init__(self, frames, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._frames = list(frames)
        self._frame_i = 0

    def shot(self, name):
        self.shots.append(name)
        fn = self._frames[min(self._frame_i, len(self._frames) - 1)]
        self._frame_i += 1
        (self.out / f"{name}.ppm").write_bytes(
            _ppm_bytes(320, 200, fn))
        return {"distinct": 42, "black_pct": 12}

    def run(self, cmd, timeout=60):
        if "pgrep -x dolphin" in cmd:
            self.commands.append(cmd)
            return 0, ""
        if "plasmashell" in cmd and "environ" in cmd:
            self.commands.append(cmd)
            return 0, ("QT_QPA_PLATFORMTHEME=kde\n"
                       "XDG_CONFIG_DIRS=/home/live/.config/kdedefaults:"
                       "/etc/xdg\n")
        if "dolphin" in cmd and "environ" in cmd:
            # Dolphin's OWN environ: the launched app inherits the
            # session env once the launcher copies it (see
            # _session_env_prefix).
            self.commands.append(cmd)
            return 0, ("QT_QPA_PLATFORMTHEME=kde\n"
                       "XDG_CONFIG_DIRS=/home/live/.config/kdedefaults:"
                       "/etc/xdg\n")
        if "kreadconfig6" in cmd:
            self.commands.append(cmd)
            return 0, "FaseelaDark\nFaseelaDark\nFaseela\n"
        if "KDEPlasmaPlatformTheme6.so" in cmd:
            self.commands.append(cmd)
            return 0, "platformtheme=yes\nbreeze=yes\n"
        return super().run(cmd, timeout)


class DolphinNoKreadconfigVM(DolphinFakeVM):
    """kreadconfig6 is not installed: the diagnostics fall back to
    reading kdeglobals files in priority order."""

    def run(self, cmd, timeout=60):
        if "kreadconfig6" in cmd:
            self.commands.append(cmd)
            return 0, "kreadconfig6: command not found\n"
        if "kdeglobals" in cmd and "for f in" in cmd:
            self.commands.append(cmd)
            return 0, ("== /home/live/.config/kdedefaults/kdeglobals\n"
                       "[General]\n"
                       "ColorScheme=FaseelaDark\n"
                       "Name=FaseelaDark\n"
                       "[Icons]\n"
                       "Theme=Faseela\n")
        return super().run(cmd, timeout)


class DolphinUnsetEnvVM(DolphinFakeVM):
    """The launch-env artifact (gui-test 48843572085): the SESSION
    has QT_QPA_PLATFORMTHEME=kde, but Dolphin itself was launched
    from the serial console without it, so its own environ is empty.
    The detail must report the contrast, not hide it."""

    def run(self, cmd, timeout=60):
        if "dolphin" in cmd and "environ" in cmd:
            self.commands.append(cmd)
            return 0, ""
        return super().run(cmd, timeout)


class DolphinDarkWithIconsTests(unittest.TestCase):
    """The Dolphin light-interior + missing-icons bug (gui-test
    48804294013, 19/19 PASS): Dolphin must render dark inside with
    its icons visible. The buggy ISO's interior luminance is 254.7
    with 0 dense icon cells; a dark interior with icons is ~22 with
    6 cells in these fixtures (8 on the real fixed frame)."""

    def _run(self, vm):
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            return driver.dolphin_dark_with_icons(vm)

    def test_buggy_iso_light_interior_no_icons_fails(self):
        ok, detail = self._run(DolphinFakeVM(
            [_dolphin_frame_bare, _dolphin_frame_light]))
        self.assertFalse(ok)
        self.assertIn("interior LIGHT", detail)
        self.assertIn("lum=245", detail)
        self.assertIn("icons missing", detail)
        self.assertIn("0 dense cells", detail)

    def test_dark_with_icons_passes(self):
        ok, detail = self._run(DolphinFakeVM(
            [_dolphin_frame_bare, _dolphin_frame_dark_icons]))
        self.assertTrue(ok, detail)
        self.assertIn("lum=22", detail)
        self.assertIn("icons=6", detail)
        # Diagnostics are the session-effective values.
        self.assertIn("ColorScheme=FaseelaDark", detail)
        self.assertIn("Name=FaseelaDark", detail)
        self.assertIn("Icons=Faseela", detail)
        self.assertIn("QT_QPA_PLATFORMTHEME=kde", detail)
        self.assertIn("XDG_CONFIG_DIRS=/home/live/.config/kdedefaults:"
                      "/etc/xdg", detail)
        self.assertIn("platformtheme=yes", detail)
        self.assertIn("breeze=yes", detail)

    def test_faseela_pale_blue_icons_pass(self):
        # Regression for the metric recalibration (gui-test
        # 48851031144): Faseela's own folder blue #93a9cf has
        # saturation 60, so the first saturation-based metric
        # (> 80) read 0 dense cells on the real fixed frame
        # although the icons visibly render. Pale icons must pass
        # the contrast metric.
        ok, detail = self._run(DolphinFakeVM(
            [_dolphin_frame_bare, _dolphin_frame_dark_faseela_icons]))
        self.assertTrue(ok, detail)
        self.assertIn("lum=22", detail)
        self.assertIn("icons=6", detail)

    def test_light_selection_band_does_not_fake_icons(self):
        # The iconless frames carry a flat pale-blue selection
        # band across the sidebar (the selected Home row). A flat
        # band holds ~0 pixels differing from its own dominant
        # colour, so it must read 0 dense cells, not icons.
        ok, detail = self._run(DolphinFakeVM(
            [_dolphin_frame_bare, _dolphin_frame_light_selection]))
        self.assertFalse(ok)
        self.assertIn("0 dense cells", detail)
        self.assertIn("interior LIGHT", detail)
        # Dolphin's OWN environ, next to the session's: after the
        # launcher copies the session env, both must read kde.
        self.assertIn("dolphinQT_QPA_PLATFORMTHEME=kde", detail)
        self.assertIn("dolphinXDG_CONFIG_DIRS=/home/live/.config/"
                      "kdedefaults:/etc/xdg", detail)

    def test_dolphin_environ_unset_reported_alongside_session(self):
        # The launch-env artifact (gui-test 48843572085): the frame
        # is dark, so the check passes — but the detail must still
        # show that Dolphin itself ran WITHOUT the session vars while
        # the session had them. That contrast is the proof.
        ok, detail = self._run(DolphinUnsetEnvVM(
            [_dolphin_frame_bare, _dolphin_frame_dark_icons]))
        self.assertTrue(ok, detail)
        self.assertIn("QT_QPA_PLATFORMTHEME=kde", detail)
        self.assertIn("dolphinQT_QPA_PLATFORMTHEME=unset", detail)
        self.assertIn("dolphinXDG_CONFIG_DIRS=unset", detail)

    def test_dark_without_icons_fails(self):
        ok, detail = self._run(DolphinFakeVM(
            [_dolphin_frame_bare, _dolphin_frame_dark]))
        self.assertFalse(ok)
        self.assertIn("icons missing", detail)
        self.assertNotIn("LIGHT", detail)

    def test_light_with_icons_fails(self):
        ok, detail = self._run(DolphinFakeVM(
            [_dolphin_frame_bare, _dolphin_frame_light_icons]))
        self.assertFalse(ok)
        self.assertIn("interior LIGHT", detail)
        self.assertNotIn("icons missing", detail)

    def test_slow_paint_passes_after_polling(self):
        ok, detail = self._run(DolphinFakeVM(
            [_dolphin_frame_bare, _dolphin_frame_bare,
             _dolphin_frame_dark_icons]))
        self.assertTrue(ok, detail)
        self.assertIn("poll-dolphin-3", detail)

    def test_window_never_paints_fails(self):
        clock = SteppedClock(list(range(0, 400, 10)))
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            ok, detail = driver.dolphin_dark_with_icons(
                DolphinFakeVM([_dolphin_frame_bare]))
        self.assertFalse(ok)
        self.assertIn("never painted", detail)

    def test_dolphin_not_running_fails_fast(self):
        class DolphinDeadVM(DolphinFakeVM):
            def run(self, cmd, timeout=60):
                if "pgrep -x dolphin" in cmd:
                    self.commands.append(cmd)
                    return 1, ""
                return super().run(cmd, timeout)

        vm = DolphinDeadVM([_dolphin_frame_dark_icons])
        ok, detail = self._run(vm)
        self.assertFalse(ok)
        self.assertIn("not running", detail)
        self.assertEqual(vm.shots, [])

    def test_kreadconfig6_missing_falls_back_to_files(self):
        ok, detail = self._run(DolphinNoKreadconfigVM(
            [_dolphin_frame_bare, _dolphin_frame_dark_icons]))
        self.assertTrue(ok, detail)
        self.assertIn("ColorScheme=FaseelaDark", detail)
        self.assertIn("Icons=Faseela", detail)


class SessionEnvLaunchTests(unittest.TestCase):
    """The launch-env gap (gui-test 48843572085): apps are started
    from the serial console, whose shell never sees the session env,
    so driver-launched Dolphin ran with QT_QPA_PLATFORMTHEME unset
    even though the session had it set (kde-session-0.1-8). The
    launcher must copy the session's allowlisted vars into the
    launch env — and only when they are actually present."""

    def _launch(self, vm):
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            return driver.launch_wayland_app(
                vm, "dolphin", "dolphin", "app-dolphin", wait=0.01,
                display="wayland-0", session_proc="plasmashell")

    def test_session_env_copied_into_launch(self):
        vm = FakeVM(run_script=[
            "QT_QPA_PLATFORMTHEME=kde\n"
            "XDG_CONFIG_DIRS=/home/live/.config/kdedefaults:/etc/xdg\n"])
        self._launch(vm)
        # commands[0] is the session-environ probe, commands[1] the
        # launch: the probe reads plasmashell's environ, the launch
        # carries the vars ahead of the base env.
        self.assertIn("plasmashell", vm.commands[0])
        self.assertIn("environ", vm.commands[0])
        self.assertTrue(
            vm.commands[1].startswith(
                "export QT_QPA_PLATFORMTHEME=kde "
                "XDG_CONFIG_DIRS=/home/live/.config/kdedefaults:"
                "/etc/xdg; "),
            vm.commands[1])
        self.assertIn("WAYLAND_DISPLAY=wayland-0", vm.commands[1])

    def test_launch_unchanged_when_session_proc_absent(self):
        # No session process (probe returns nothing): the launch
        # must proceed with the base env only, no crash, no vars.
        # (The probe command itself names the vars in its grep, so
        # assert on the launch command, commands[1], not the probe.)
        vm = FakeVM(run_script=[""])
        self._launch(vm)
        self.assertNotIn("QT_QPA_PLATFORMTHEME", vm.commands[1])
        self.assertNotIn("XDG_CONFIG_DIRS", vm.commands[1])
        self.assertIn("WAYLAND_DISPLAY=wayland-0", vm.commands[1])

    def test_no_session_proc_means_no_probe(self):
        # Callers that do not opt in (every other flavor) must not
        # pay for — or be changed by — a session-environ probe.
        with mock.patch.object(driver.time, "sleep", lambda _s: None):
            vm = FakeVM()
            driver.launch_wayland_app(vm, "nautilus", "nautilus",
                                      "app-nautilus", wait=0.01,
                                      display="wayland-0")
        self.assertFalse(any("plasmashell" in c for c in vm.commands))
        self.assertFalse(any("environ" in c for c in vm.commands))
        self.assertIn("WAYLAND_DISPLAY=wayland-0", vm.commands[0])

    def test_session_env_value_is_shell_quoted(self):
        # A value with a space must not break the launch command or
        # inject a second one: _session_env_prefix shell-quotes.
        vm = FakeVM(run_script=[
            "QT_QPA_PLATFORMTHEME=kde\n"
            "XDG_CONFIG_DIRS=/tmp/a b:/etc/xdg\n"])
        prefix = driver._session_env_prefix(vm, "plasmashell")
        self.assertEqual(
            prefix,
            "export QT_QPA_PLATFORMTHEME=kde "
            "XDG_CONFIG_DIRS='/tmp/a b:/etc/xdg'; ")

    def test_session_env_prefix_empty_when_unset(self):
        vm = FakeVM(run_script=[""])
        self.assertEqual(driver._session_env_prefix(vm, "plasmashell"),
                         "")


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


class NetworkCheckTests(unittest.TestCase):
    """Jana, live QEMU 2026-12-07: NetworkManager down while the
    internet works — and failed_units() never caught it, because it
    only flags units in a *failed* state, so a disabled/inactive NM
    passed silently (round-14 retest went 13/14 with NM broken). The
    check asserts the intended network stack per flavor: NM active +
    enabled and networkd inactive + disabled on desktops; networkd active on
    nogui, which has no NetworkManager."""

    def test_desktop_pass(self):
        vm = FakeVM(run_script=["NM=active EN=enabled ND=inactive NDE=disabled"])
        ok, detail = driver.network_check(vm)
        self.assertTrue(ok)
        self.assertEqual(detail, "NetworkManager active/enabled, "
                                 "networkd inactive/disabled")
        self.assertIn("systemctl is-active NetworkManager", vm.commands[0])
        self.assertIn("systemctl is-enabled NetworkManager",
                      vm.commands[0])
        self.assertIn("systemctl is-active systemd-networkd",
                      vm.commands[0])
        self.assertIn("systemctl is-enabled systemd-networkd",
                      vm.commands[0])

    def test_desktop_nm_inactive_fails(self):
        vm = FakeVM(run_script=["NM=inactive EN=enabled ND=inactive NDE=disabled"])
        ok, _ = driver.network_check(vm)
        self.assertFalse(ok)

    def test_desktop_nm_disabled_fails(self):
        vm = FakeVM(run_script=["NM=active EN=disabled ND=inactive NDE=disabled"])
        ok, _ = driver.network_check(vm)
        self.assertFalse(ok)

    def test_desktop_networkd_active_fails(self):
        vm = FakeVM(run_script=["NM=active EN=enabled ND=active NDE=disabled"])
        ok, _ = driver.network_check(vm)
        self.assertFalse(ok)

    def test_desktop_networkd_enabled_fails(self):
        # The pr327 MATE fault: networkd.service was already disabled
        # while its sockets were still enabled, so an active-only probe
        # could not tell the story. is-enabled must read disabled too.
        vm = FakeVM(run_script=["NM=active EN=enabled ND=inactive NDE=enabled"])
        ok, _ = driver.network_check(vm)
        self.assertFalse(ok)

    def test_desktop_unreadable_output_fails(self):
        vm = FakeVM(run_script=["garbage"])
        ok, detail = driver.network_check(vm)
        self.assertFalse(ok)
        self.assertIn("could not read network state", detail)

    def test_nogui_networkd_active_passes(self):
        vm = FakeVM(run_script=["active"])
        ok, _ = driver.network_check(vm, "iso-nogui")
        self.assertTrue(ok)
        self.assertIn("systemctl is-active systemd-networkd",
                      vm.commands[0])
        self.assertNotIn("NetworkManager", vm.commands[0])

    def test_nogui_networkd_inactive_fails(self):
        vm = FakeVM(run_script=["inactive"])
        ok, _ = driver.network_check(vm, "iso-nogui")
        self.assertFalse(ok)


class ThemeCheckTests(unittest.TestCase):
    """Proof ISO gui-test 48110294703 went 14/15: the only failure was
    the theme check — the ISO read icon-theme='Faseela' while the
    driver still expected Papirus-Dark. faseela-repo PR #320 switched
    the GTK flavors to icon-theme=Faseela, so the driver's default
    expectation is Faseela now; Cosmic keeps its own icon="Cosmic"
    (cosmic-desktop hardcodes cosmic-icons)."""

    def test_faseela_icons_pass(self):
        vm = FakeVM(run_script=["'Faseela-Dark'\n'Faseela'\n"])
        ok, detail = driver.theme_check(vm)
        self.assertTrue(ok, detail)
        self.assertEqual(detail, "gtk-theme='Faseela-Dark' "
                                 "icon-theme='Faseela'")

    def test_old_papirus_icons_fail(self):
        vm = FakeVM(run_script=["'Faseela-Dark'\n'Papirus-Dark'\n"])
        ok, _ = driver.theme_check(vm)
        self.assertFalse(ok)

    def test_wrong_gtk_theme_fails(self):
        vm = FakeVM(run_script=["'Adwaita-dark'\n'Faseela'\n"])
        ok, _ = driver.theme_check(vm)
        self.assertFalse(ok)

    def test_cosmic_keeps_own_icon(self):
        vm = FakeVM(run_script=["'Faseela-Dark'\n'Cosmic'\n"])
        ok, _ = driver.theme_check(vm, icon="Cosmic")
        self.assertTrue(ok)
        vm = FakeVM(run_script=["'Faseela-Dark'\n'Faseela'\n"])
        ok, _ = driver.theme_check(vm, icon="Cosmic")
        self.assertFalse(ok)

    def test_dconf_warnings_before_values_are_ignored(self):
        # Regression: install-test run 48137937901 — in the disk phase
        # dconf warned (unable to create /run/user/1000/dconf) before
        # each gsettings value, and the check read the first warning
        # as gtk-theme while 'Faseela-Dark' / 'Faseela' were present
        # further down. Only quoted lines are values.
        warning = ("(process:710): dconf-CRITICAL **: 21:24:39.835: "
                   "unable to create directory '/run/user/1000/dconf': "
                   "Permission denied.  dconf will not work properly.\n")
        vm = FakeVM(run_script=[warning + "'Faseela-Dark'\n" + warning
                                + "'Faseela'\n"])
        ok, detail = driver.theme_check(vm)
        self.assertTrue(ok, detail)
        self.assertEqual(detail, "gtk-theme='Faseela-Dark' "
                                 "icon-theme='Faseela'")

    def test_warnings_without_values_fail(self):
        warning = ("(process:710): dconf-CRITICAL **: 21:24:39.835: "
                   "unable to create directory '/run/user/1000/dconf': "
                   "Permission denied.\n")
        vm = FakeVM(run_script=[warning + warning])
        ok, detail = driver.theme_check(vm)
        self.assertFalse(ok)
        self.assertEqual(detail, "gtk-theme='?' icon-theme='?'")


class GuestEnvTests(unittest.TestCase):
    """The runtime dir is per-UID: the live user is uid 1000, the
    installed user is uid 1001 (Calamares useradd without -u while
    live still exists). Install-test run 48137937901 failed audio +
    theme in the disk phase because the checks used /run/user/1000,
    which never exists on the installed system."""

    def test_default_env_is_live_uid_1000(self):
        self.assertIn("/run/user/1000", driver.GUEST_ENV)
        self.assertEqual(driver.GUEST_ENV, driver.guest_env())
        self.assertEqual(driver.guest_env(1000), driver.GUEST_ENV)

    def test_installed_uid_env(self):
        env = driver.guest_env(1001)
        self.assertIn("XDG_RUNTIME_DIR=/run/user/1001", env)
        self.assertIn("DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1001/bus",
                      env)
        self.assertNotIn("/run/user/1000", env)


class AudioCheckEnvTests(unittest.TestCase):
    """audio_check must run under the caller's session env: the
    installed disk phase passes the installed user's env, or pactl
    looks for its socket in the wrong runtime dir (run 48137937901)."""

    def test_default_env_is_live(self):
        vm = FakeVM(run_script=["AUDIO-OK"])
        ok, _ = driver.audio_check(vm)
        self.assertTrue(ok)
        self.assertIn("/run/user/1000", vm.commands[0])

    def test_installed_env_is_used(self):
        vm = FakeVM(run_script=["AUDIO-OK"])
        ok, _ = driver.audio_check(vm, env=driver.guest_env(1001))
        self.assertTrue(ok)
        self.assertIn("/run/user/1001", vm.commands[0])
        self.assertNotIn("/run/user/1000", vm.commands[0])


class SerialFakeVM:
    """Stand-in for driver.VM's serial side: a canned transcript that
    answers like agetty — each text the driver sends appends the next
    canned reply to the transcript."""

    def __init__(self, text="", replies=None):
        self._serial_text = text
        self._buf_lock = threading.Lock()
        self._proc = None
        self.sent: list[str] = []
        self._replies = list(replies or [])

    def _send_serial(self, text):
        self.sent.append(text)
        if self._replies:
            self._serial_text += self._replies.pop(0)

    def _serial_len(self):
        with self._buf_lock:
            return len(self._serial_text)

    def _serial_since(self, offset):
        with self._buf_lock:
            return self._serial_text[offset:]


class WaitLoginTests(unittest.TestCase):
    """Bug 8 (install-test run 48130405799): wait_login() hardcoded
    the live user — the install test's disk phase called it on the
    installed system, where no `live` user exists (#338 removed it),
    so agetty asked for a password the driver never sent and timed
    out after 60 s. wait_login() now takes user/password (defaults:
    live, passwordless) and fails fast on "Login incorrect". The
    fake clock steps 1 s per monotonic() call; sleeps are no-ops."""

    def _clock(self):
        clock = itertools.count(start=0, step=1)
        return (mock.patch.object(driver.time, "monotonic",
                                  side_effect=lambda: next(clock)),
                mock.patch.object(driver.time, "sleep",
                                  lambda s: None))

    def test_passwordless_live_login_unchanged(self):
        vm = SerialFakeVM("faseela login: ",
                          replies=["live@faseela:~$ "])
        driver.wait_login(vm, 300)
        self.assertEqual(vm.sent, ["live\n"])

    def test_password_login_sends_password_at_prompt(self):
        vm = SerialFakeVM("faseela login: ",
                          replies=["Password: ", "test@faseela:~$ "])
        driver.wait_login(vm, 300, user="test", password="test")
        self.assertEqual(vm.sent, ["test\n", "test\n"])

    def test_wrong_password_fails_fast(self):
        vm = SerialFakeVM(
            "faseela login: ",
            replies=["Password: ", "Login incorrect\n\nfaseela login: "])
        patches = self._clock()
        with patches[0], patches[1]:
            with self.assertRaises(driver.GuiTestError) as cm:
                driver.wait_login(vm, 300, user="test", password="wrong")
        self.assertIn("serial login failed for user 'test'",
                      str(cm.exception))

    def test_no_prompt_times_out(self):
        vm = SerialFakeVM("")
        patches = self._clock()
        with patches[0], patches[1]:
            with self.assertRaises(driver.GuiTestError) as cm:
                driver.wait_login(vm, 300)
        self.assertIn("serial login prompt never appeared",
                      str(cm.exception))


class VmRunEchoTests(unittest.TestCase):
    """Bug 9: VM.run() runs the real method (unbound) against
    SerialFakeVM's canned transcript. The marker is pinned via
    secrets.token_hex so the transcripts can contain it."""

    MARKER = "__END__QGT1B2FD86D"
    SENT = "systemctl is-active gdm; echo __RC__=$?; echo " + MARKER

    def _run(self, vm, cmd="systemctl is-active gdm"):
        with mock.patch.object(driver.secrets, "token_hex",
                               return_value="1b2fd86d"):
            return driver.VM.run(vm, cmd)

    def test_rerendered_tail_fragment_skipped(self):
        # The real serial.log from run 48445777152, from the echo to
        # the marker line (OSC prompt sequences omitted — they strip
        # to nothing): cursor up + 79 cursor-forwards + erase +
        # re-printed `D`, then the bracketed-paste-off newline.
        reply = (
            "systemctl is-active gdm; echo __RC__=$?; echo "
            "__END__QGT1B2FD86D \n"
            "\x1b[A" + "\x1b[C" * 79 + "\x1b[KD\n"
            "\x1b[?2004l\n"
            "active\n__RC__=0\n" + self.MARKER + "\n")
        vm = SerialFakeVM("live@faseela:~$ ", replies=[reply])
        rc, out = self._run(vm)
        self.assertEqual((rc, out), (0, "active"))
        self.assertEqual(vm.sent, [self.SENT + "\n"])

    def test_wrapped_echo_split_marker(self):
        # Narrower terminal: the echo wraps mid-marker, so the
        # marker's last char lands on the next line.
        reply = (
            "systemctl is-active gdm; echo __RC__=$?; echo "
            "__END__QGT1B2FD86\n"
            "D\nactive\n__RC__=0\n" + self.MARKER + "\n")
        vm = SerialFakeVM("live@faseela:~$ ", replies=[reply])
        self.assertEqual(self._run(vm), (0, "active"))

    def test_prompt_prefixed_wrapped_echo(self):
        # The shell prompt lands in the same line as the echo (offset
        # taken before it was printed): strip it, then accumulate.
        reply = (
            "live@faseela:~$ systemctl is-active gdm; echo __RC__=$?; "
            "echo __END__QGT1B2FD86\n"
            "D\nactive\n__RC__=0\n" + self.MARKER + "\n")
        vm = SerialFakeVM("", replies=[reply])
        self.assertEqual(self._run(vm), (0, "active"))

    def test_plain_echo_and_multiline_output_unchanged(self):
        reply = self.SENT + "\nfoo\nbar\n__RC__=0\n" + self.MARKER + "\n"
        vm = SerialFakeVM("live@faseela:~$ ", replies=[reply])
        self.assertEqual(self._run(vm), (0, "foo\nbar"))

    def test_nonzero_rc_still_parsed(self):
        reply = self.SENT + "\n__RC__=3\n" + self.MARKER + "\n"
        vm = SerialFakeVM("live@faseela:~$ ", replies=[reply])
        self.assertEqual(self._run(vm), (3, ""))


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
        # The first-run modal is dismissed with Enter BEFORE Ctrl+T
        # (Bug 6): the modal eats all input until dismissed.
        self.assertEqual(vm.keys, ["ret", "ctrl-t"])
        self.assertIn("app-firefox", vm.shots)
        # The probe was installed as base64 (chunked, see the driver).
        self.assertTrue(any("base64 -d /tmp/xprobe.b64" in c
                            for c in vm.commands))
        # Screensaver disabled around the check, restored after —
        # both the idle key AND the lock key (Bug 6).
        blank = [c for c in vm.commands
                 if "org.mate.screensaver idle-activation-enabled" in c]
        self.assertEqual(len(blank), 2)
        self.assertIn("false", blank[0])
        self.assertIn("true", blank[1])
        self.assertIn("lock-enabled false", blank[0])
        self.assertIn("lock-enabled true", blank[1])

    def test_baseline_hash_taken_after_modal_dismissal(self):
        # The re-probe after Enter re-raises/refocuses Firefox
        # (iso-icewm GUI 49696263473: mapped behind the fullscreen
        # Store, occluded hash unchanged by Ctrl+T) and its hash
        # is the baseline: a hash equal to the POST-Enter frame
        # is frozen even though it differs from the pre-Enter
        # frame (the modal closing must not fake a response).
        vm = FakeVM()
        vm.probe_outputs = [
            self.PROBE_FIREFOX,
            self.PROBE_FIREFOX.replace("aaaa1111bbbb2222",
                                       "bbbb2222cccc3333")]
        vm.hash_outputs = [
            "HASH 0x1a00010 map_state=2 hash=bbbb2222cccc3333"]
        driver.firefox_x11_check(vm, "iso-icewm", wait=1,
                                 poll_interval=0.01)
        self.assertFalse(
            self._check("firefox window responds to input", vm)["ok"])
        self.assertEqual(vm.keys, ["ret", "ctrl-t"])

    def test_screensaver_deactivated_before_launch(self):
        # A saver that activated before the check holds the keyboard
        # grab even after the idle key is flipped off (Bug 6) — the
        # driver explicitly deactivates it before launching Firefox.
        vm = FakeVM()
        vm.probe_outputs = [self.PROBE_FIREFOX]
        vm.hash_outputs = [self.HASH_CHANGED]
        driver.firefox_x11_check(vm, "iso-mate", wait=1, poll_interval=0.01)
        deact = [c for c in vm.commands
                 if "mate-screensaver-command -d" in c]
        self.assertEqual(len(deact), 1)
        # The deactivate runs before the Firefox launch.
        launch = next(i for i, c in enumerate(vm.commands)
                      if "firefox about:blank" in c)
        self.assertLess(vm.commands.index(deact[0]), launch)

    def test_screensaver_helpers_are_flavor_scoped(self):
        # Direct unit tests of the helpers: MATE gets both keys +
        # the deactivate command; Cinnamon gets its own schema;
        # XFCE gets the xfconf pair on its channel (PR #344 ships
        # the saver on by default, so the driver must control it
        # the same way) + its own deactivate command.
        vm = FakeVM()
        driver._set_screensaver(vm, "iso-cinnamon", False)
        self.assertEqual(len(vm.commands), 1)
        self.assertIn("org.cinnamon.desktop.screensaver "
                      "idle-activation-enabled false", vm.commands[0])
        self.assertIn("lock-enabled false", vm.commands[0])
        driver._deactivate_screensaver(vm, "iso-cinnamon")
        self.assertIn("cinnamon-screensaver-command -d", vm.commands[1])
        vm2 = FakeVM()
        driver._set_screensaver(vm2, "iso-xfce", False)
        self.assertEqual(len(vm2.commands), 1)
        self.assertIn("xfconf-query -c xfce4-screensaver "
                      "-p /saver/enabled -s false", vm2.commands[0])
        self.assertIn("-p /lock/enabled -s false", vm2.commands[0])
        driver._set_screensaver(vm2, "iso-xfce", True)
        self.assertIn("-p /saver/enabled -s true", vm2.commands[1])
        self.assertIn("-p /lock/enabled -s true", vm2.commands[1])
        driver._deactivate_screensaver(vm2, "iso-xfce")
        self.assertIn("xfce4-screensaver-command -d", vm2.commands[2])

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

    def test_xfce_screensaver_controlled_via_xfconf(self):
        # PR #344 ships the XFCE saver on by default, so the Firefox
        # check controls it via xfconf (disable around the check,
        # deactivate any grab, restore after) — it must NOT touch
        # gsettings keys, which XFCE does not use.
        vm = FakeVM()
        vm.probe_outputs = [self.PROBE_FIREFOX]
        vm.hash_outputs = [self.HASH_CHANGED]
        driver.firefox_x11_check(vm, "iso-xfce", wait=1, poll_interval=0.01)
        xfconf = [c for c in vm.commands if "xfconf-query" in c]
        self.assertEqual(len(xfconf), 2)
        self.assertIn("-p /saver/enabled -s false", xfconf[0])
        self.assertIn("-p /lock/enabled -s false", xfconf[0])
        self.assertIn("-p /saver/enabled -s true", xfconf[1])
        self.assertIn("-p /lock/enabled -s true", xfconf[1])
        deact = [c for c in vm.commands
                 if "xfce4-screensaver-command -d" in c]
        self.assertEqual(len(deact), 1)
        self.assertFalse(any("idle-activation-enabled" in c
                             for c in vm.commands))


class XfceExtrasTests(unittest.TestCase):
    """PR #344 ships the XFCE saver on by default, so the idle test
    must FAIL when no blank appears within 7 min idle (it used to
    pass: the saver shipped disabled per PR #307, so there was no
    blank to recover). A blank that recovers on keypress still
    passes."""

    def _check(self, name, vm):
        return next(c for c in vm.checks if c["name"] == name)

    def test_no_blank_is_now_a_failure(self):
        vm = FakeVM()
        with mock.patch.object(driver, "IDLE_WAIT", 0):
            driver.test_xfce_extras(vm)
        blank = self._check("screensaver blank recovers on keypress", vm)
        self.assertFalse(blank["ok"])
        self.assertIn("did not activate", blank["detail"])

    def test_blank_recovers_on_keypress(self):
        vm = BlackThenPaintedVM()
        with mock.patch.object(driver, "IDLE_WAIT", 600):
            driver.test_xfce_extras(vm)
        blank = self._check("screensaver blank recovers on keypress", vm)
        self.assertTrue(blank["ok"])
        self.assertEqual(vm.keys, ["spc"])


class EnlightenmentExtrasTests(unittest.TestCase):
    """iso-enlightenment extras are real gates, no skips: keyboard
    us,ara/Alt+Shift, Arabic+English, Faseela wallpaper config,
    installer icon, polkit agent + authentication, Bluetooth,
    network applet, printing and keybinds help. The polkit dialog
    proof itself is _wlroots_polkit_check (tested via sway/hyprland
    fakes); here it is mocked to pin that extras run it and record
    its verdict."""

    GOOD = [
        "rules:      evdev\nlayout:     us,ara\n"
        "options:    grp:alt_shift_toggle\n",
        "ar_EG.utf8\nen_US.utf8\n"
        "NotoSansArabic-Regular.ttf: \"Noto Sans Arabic\" \"Regular\"\n",
        "/home/live/.e/e/config/default/e.cfg\nFaseela\n"
        "wallpaper-file-ok\n",
        "installer-icon-ok\ninstaller-bin-ok\n",
        "polkit-agent-ok\n",
        "active\nblueman-applet-ok\n/usr/bin/blueman-manager\n",
        "nm-applet-ok\n",
        "active\n/usr/bin/system-config-printer\n/usr/bin/lpstat\n",
        "6\n",
    ]

    def _run(self, outputs):
        vm = FakeVM(run_script=list(outputs))
        with mock.patch.object(
                driver, "_wlroots_polkit_check",
                return_value=(True, "agent alive; pkexec rc=0")) as polkit:
            driver.test_enlightenment_extras(vm)
        return vm, polkit

    def test_all_extras_pass_on_a_good_session(self):
        vm, polkit = self._run(self.GOOD)
        self.assertEqual(
            [c["name"] for c in vm.checks],
            ["keyboard layout us,ara with Alt+Shift toggle",
             "Arabic and English locales + Arabic font",
             "Faseela wallpaper seeded in Enlightenment config",
             "installer icon on live desktop",
             "polkit agent running",
             "bluetooth service + blueman applet",
             "network tray applet running",
             "printing stack (cups + system-config-printer)",
             "keybinds help installed",
             "polkit agent authenticates"])
        self.assertTrue(all(c["ok"] for c in vm.checks), vm.checks)
        self.assertIn("desktop-enlightenment", vm.shots)
        # The dialog proof is launched into the graphical session
        # via systemd-run --user (budgie precedent): pkexec from
        # the serial shell belongs to the serial logind session,
        # polkitd finds no graphical agent for it and the tty text
        # agent answers on the serial console instead of E's
        # dialog (GUI 49560688530, rc=127, module enabled).
        # E's native-agent probe and Enter-submit shape stay.
        slug, launch = polkit.call_args[0][1], polkit.call_args[0][2]
        self.assertEqual(slug, "enlightenment")
        self.assertIn("systemd-run --user --scope", launch)
        self.assertIn("--setenv=DISPLAY=:0", launch)
        self.assertIn("pkexec true", launch)
        self.assertNotIn("(sh -c 'pkexec", launch)
        kwargs = polkit.call_args[1]
        self.assertIn("enlightenment_remote -module-list",
                      kwargs["agent_probe"])
        self.assertEqual(kwargs["dialog_word"], "password")
        self.assertEqual(kwargs["submit"], "enter")

    def test_us_only_keyboard_fails(self):
        outputs = ["layout:     us\n"] + self.GOOD[1:]
        vm, _polkit = self._run(outputs)
        kbd = vm.checks[0]
        self.assertFalse(kbd["ok"])
        self.assertIn("layout:", kbd["detail"])

    def test_missing_installer_icon_fails(self):
        outputs = list(self.GOOD)
        outputs[3] = "installer-bin-ok\n"
        vm, _polkit = self._run(outputs)
        icon = next(c for c in vm.checks
                    if c["name"] == "installer icon on live desktop")
        self.assertFalse(icon["ok"])

    def test_trailing_comma_layout_passes(self):
        # GUI 49544708656: E seeds an empty third xkb slot, so
        # setxkbmap prints "layout: us,ara," — same layouts, the
        # exact-match parse was the only failure.
        outputs = ["rules:      evdev\nlayout:     us,ara,\n"
                   "variant:    ,,\n"
                   "options:    grp:alt_shift_toggle\n"] + self.GOOD[1:]
        vm, polkit = self._run(outputs)
        self.assertTrue(vm.checks[0]["ok"], vm.checks[0])
        # The other three 49544708656 false failures stay fixed:
        # wallpaper decodes the eet-compressed live e.cfg, blueman
        # matches the python script's command line, and the polkit
        # probe reads the real module-list shape.
        cmds = "\n".join(vm.commands)
        self.assertIn("eet -d", cmds)
        self.assertIn("-default-bg-get", cmds)
        self.assertIn("pgrep -u live -f '[b]lueman-applet'", cmds)
        self.assertIn("polkit.*enabled",
                      polkit.call_args[1]["agent_probe"])

    def test_missing_blueman_fails_with_diagnostics(self):
        # GUI 49544708656 + 49560688530: blueman-applet missing on
        # Enlightenment while nm-applet (same .order mechanism)
        # lives, with no guest evidence captured. The check must
        # still FAIL (autostart is the gate) and the run must dump
        # diagnostics — startup .order, journal, session env and a
        # manual launch capture — so the serial log root-causes it.
        outputs = list(self.GOOD)
        outputs[5] = "active\nblueman-applet-missing\n" \
                     "/usr/bin/blueman-manager\n"
        outputs.insert(6, "blueman-diag-begin\nblueman-diag-end\n")
        vm, _polkit = self._run(outputs)
        bt = next(c for c in vm.checks
                  if c["name"] == "bluetooth service + blueman applet")
        self.assertFalse(bt["ok"])
        cmds = "\n".join(vm.commands)
        self.assertIn("applications/startup/.order", cmds)
        self.assertIn("journalctl --user", cmds)
        self.assertIn("blueman-applet --loglevel debug", cmds)
        self.assertIn("/tmp/blueman-manual.log", cmds)
        # A good session runs no diagnostics at all.
        vm2, _polkit2 = self._run(self.GOOD)
        self.assertNotIn("blueman-diag-begin",
                         "\n".join(vm2.commands))

    def test_flavor_registered(self):
        self.assertEqual(driver.FLAVORS["iso-enlightenment"],
                         ("enlightenment", None))
        self.assertIn("enlightenment", driver.SESSION_BINARIES)

    def test_screensaver_xset(self):
        # E drives the X screensaver/DPMS from its config; the
        # driver disables via xset at session start and restores
        # the profile timeouts afterwards.
        vm = FakeVM()
        driver._set_screensaver(vm, "iso-enlightenment", False)
        self.assertTrue(any("xset s off -dpms" in c
                            for c in vm.commands), vm.commands)
        vm2 = FakeVM()
        driver._set_screensaver(vm2, "iso-enlightenment", True)
        self.assertTrue(any("xset s 600 5 +dpms" in c
                            for c in vm2.commands), vm2.commands)
        vm3 = FakeVM()
        driver._deactivate_screensaver(vm3, "iso-enlightenment")
        self.assertTrue(any("xset s off -dpms" in c
                            for c in vm3.commands), vm3.commands)


class IcewmExtrasTests(unittest.TestCase):
    """iso-icewm extras are real gates, no skips: keyboard
    us,ara/Alt+Shift, Arabic+English, Faseela theme/wallpaper/taskbar
    config, installer icon, polkit agent + authentication, Bluetooth,
    network applet, printing and keybinds help. The polkit dialog
    proof itself is _wlroots_polkit_check (tested via sway/hyprland
    fakes); here it is mocked to pin that extras run it and record
    its verdict."""

    GOOD = [
        "rules:      evdev\nlayout:     us,ara\n"
        "options:    grp:alt_shift_toggle\n",
        "ar_EG.utf8\nen_US.utf8\n"
        "NotoSansArabic-Regular.ttf: \"Noto Sans Arabic\" \"Regular\"\n",
        "theme-ok\nicons-ok\ntheme-file-ok\nwallpaper-ok\n"
        "menu-config-ok\n",
        "installer-icon-ok\ninstaller-bin-ok\ndesktop-layer-ok\n",
        "polkit-agent-ok\n",
        "active\nblueman-applet-ok\n/usr/bin/blueman-manager\n",
        "nm-applet-ok\n",
        "active\n/usr/bin/system-config-printer\n/usr/bin/lpstat\n",
        "7\n",
    ]

    def _run(self, outputs):
        vm = FakeVM(run_script=list(outputs))
        with mock.patch.object(
                driver, "_wlroots_polkit_check",
                return_value=(True, "agent alive; pkexec rc=0")) as polkit:
            driver.test_icewm_extras(vm)
        return vm, polkit

    def test_all_extras_pass_on_a_good_session(self):
        vm, polkit = self._run(self.GOOD)
        self.assertEqual(
            [c["name"] for c in vm.checks],
            ["keyboard layout us,ara with Alt+Shift toggle",
             "Arabic and English locales + Arabic font",
             "Faseela theme/wallpaper/taskbar config seeded",
             "installer icon on live desktop",
             "polkit agent running",
             "bluetooth service + blueman applet",
             "network tray applet running",
             "printing stack (cups + system-config-printer)",
             "keybinds help installed",
             "polkit agent authenticates"])
        self.assertTrue(all(c["ok"] for c in vm.checks), vm.checks)
        self.assertIn("desktop-icewm", vm.shots)
        # The dialog proof is launched into the graphical session
        # via systemd-run --user, not from the serial shell: the
        # serial subject belongs to the serial logind session and
        # pkexec's tty text agent answers instead of mate-polkit
        # (Enlightenment GUI 49560688530; same flaw here).
        slug, launch = polkit.call_args[0][1], polkit.call_args[0][2]
        self.assertEqual(slug, "icewm")
        # Enter submits, not a click on Authenticate: GUI
        # 49696263473's button click raised the fullscreen
        # Firefox over the dialog under IceWM stacking, leaving
        # pkexec waiting behind it for the full 120s.
        self.assertEqual(polkit.call_args[1]["submit"], "enter")
        self.assertIn("systemd-run --user --scope", launch)
        self.assertIn("--setenv=DISPLAY=:0", launch)
        self.assertIn("pkexec true", launch)
        self.assertNotIn("(sh -c 'pkexec", launch)

    def test_us_only_keyboard_fails(self):
        outputs = ["layout:     us\n"] + self.GOOD[1:]
        vm, _polkit = self._run(outputs)
        kbd = vm.checks[0]
        self.assertFalse(kbd["ok"])
        self.assertIn("layout:", kbd["detail"])

    def test_missing_installer_icon_fails(self):
        outputs = list(self.GOOD)
        outputs[3] = "installer-bin-ok\ndesktop-layer-ok\n"
        vm, _polkit = self._run(outputs)
        icon = next(c for c in vm.checks
                    if c["name"] == "installer icon on live desktop")
        self.assertFalse(icon["ok"])

    def test_flavor_registered(self):
        self.assertEqual(driver.FLAVORS["iso-icewm"],
                         ("icewm", None))
        self.assertIn("icewm", driver.SESSION_BINARIES)
        self.assertIn("iso-icewm", driver._SCREENSAVER)


class XprobeRecursiveWalkTests(unittest.TestCase):
    """Bug 5a (run 47751828821 + retest-13 live runs): xprobe.py listed
    ROOT children only, so a mapped Firefox window reparented into a
    WM frame (depth 2 under xfwm4/marco) was invisible to it. The
    probe now walks the tree recursively. The walk is exercised here
    against a fake X server — no display needed. The fixture mirrors
    the live XFCE tree: the root children hold only 10x10 unmapped
    Firefox windows, the mapped 1280x749 one hangs under an xfwm4
    frame — a root-children-only probe can never see it."""

    # Live XFCE tree shape (retest-13 §1.4): root -> frame 0x801d80 ->
    # Firefox 0x2000003; root child 0x2000001 (10x10, unmapped).
    TREE = {
        0x100: {"parent": 0, "children": [0x801D80, 0x2000001],
                "width": 1280, "height": 800, "map_state": 2, "name": ""},
        0x801D80: {"parent": 0x100, "children": [0x2000003],
                   "width": 1280, "height": 749, "map_state": 2, "name": ""},
        0x2000001: {"parent": 0x100, "children": [],
                    "width": 10, "height": 10, "map_state": 0,
                    "name": "Firefox"},
        0x2000003: {"parent": 0x801D80, "children": [],
                    "width": 1280, "height": 749, "map_state": 2,
                    "name": "Mozilla Firefox"},
    }
    # Framed-window probe output, as the driver parses it (the FIREFOX
    # line now carries depth=).
    PROBE_FRAMED = (
        "WINDOW 0x2000001 10x10 map_state=0 depth=1 name=Firefox\n"
        "WINDOW 0x801d80 1280x749 map_state=2 depth=1 name=\n"
        "WINDOW 0x2000003 1280x749 map_state=2 depth=2 name=Mozilla Firefox\n"
        "FIREFOX 0x2000003 1280x749 map_state=2 depth=2 hash=aaaa1111bbbb2222")

    def _fake_ctypes(self, tree):
        """A minimal ctypes stand-in backed by a fake X server (a dict
        of windows). Only the surface xprobe.py touches is faked:
        CDLL, the scalar types, POINTER, byref, Structure."""
        import types

        class CType:
            def __init__(self, value=0):
                self.value = value

        class Ptr:
            def __init__(self):
                self._items = []

            def __getitem__(self, i):
                return self._items[i]

        class Func:
            def __init__(self, impl):
                self.impl = impl
                self.restype = None
                self.argtypes = None

            def __call__(self, *args):
                return self.impl(*args)

        class Structure:
            pass

        class FakeLib:
            def __init__(self, tree):
                self.tree = tree
                self.focused = None
                self._funcs = {}

            def __getattr__(self, name):
                if name.startswith("_"):
                    raise AttributeError(name)
                if name not in self._funcs:
                    self._funcs[name] = Func(
                        getattr(self, "_impl_" + name))
                return self._funcs[name]

            def _impl_XOpenDisplay(self, disp):
                return 1

            def _impl_XDefaultRootWindow(self, d):
                return 0x100

            def _impl_XQueryTree(self, d, w, r, p, ch, n):
                node = self.tree.get(w)
                if node is None:
                    return 0
                r.value = 0x100
                p.value = node["parent"]
                ch._items = list(node["children"])
                n.value = len(node["children"])
                return 1

            def _impl_XFetchName(self, d, w, nm):
                node = self.tree.get(w)
                nm.value = (node["name"].encode()
                            if node and node["name"] else None)
                return 1

            def _impl_XGetWindowAttributes(self, d, w, a):
                node = self.tree.get(w)
                if node is None:
                    return 0
                a.width = node["width"]
                a.height = node["height"]
                a.map_state = node["map_state"]
                return 1

            def _impl_XSetInputFocus(self, d, w, revert, t):
                self.focused = w
                return 1

            def _impl_XRaiseWindow(self, d, w):
                self.raised = w
                return 1

            def _impl_XFlush(self, d):
                return 1

            def _impl_XGetImage(self, d, w, x, y, width, height, mask, fmt):
                return 0  # no pixels: the hash reads None

        lib = FakeLib(tree)
        fake = types.ModuleType("ctypes")
        fake.CDLL = lambda name: lib
        fake.c_void_p = fake.c_ulong = fake.c_int = fake.c_uint = \
            fake.c_char_p = fake.c_long = CType
        fake.POINTER = lambda t: Ptr
        fake.byref = lambda obj: obj
        fake.Structure = Structure
        fake.string_at = lambda *a: b""
        return fake, lib

    def _run_xprobe(self, tree, argv):
        """Exec driver.XPROBE_SOURCE against the fake X server and
        return (exit code, stdout, lib). The source does `import
        ctypes`, so the fake module is swapped into sys.modules for
        the duration (restored afterwards)."""
        import contextlib
        import io

        fake, lib = self._fake_ctypes(tree)
        real = sys.modules.get("ctypes")
        sys.modules["ctypes"] = fake
        ns = {"__name__": "xprobe_under_test"}
        try:
            exec(driver.XPROBE_SOURCE, ns)
            old_argv = sys.argv
            sys.argv = argv
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    rc = ns["main"]()
            finally:
                sys.argv = old_argv
        finally:
            if real is None:
                del sys.modules["ctypes"]
            else:
                sys.modules["ctypes"] = real
        return rc, buf.getvalue(), lib

    def test_probe_finds_framed_firefox_window(self):
        # The fixture's root children hold no MAPPED firefox window —
        # a root-children-only probe reports NOFIREFOX here.
        root_children = self.TREE[0x100]["children"]
        self.assertFalse(any(
            self.TREE[c]["map_state"] == 2
            and "firefox" in self.TREE[c]["name"].lower()
            for c in root_children))
        rc, out, lib = self._run_xprobe(self.TREE, ["xprobe.py", "probe"])
        self.assertEqual(rc, 0)
        self.assertIn("FIREFOX 0x2000003 1280x749 map_state=2 depth=2",
                      out)
        self.assertNotIn("NOFIREFOX", out)
        # The probe focused the window it found.
        self.assertEqual(lib.focused, 0x2000003)
        # And raised its depth-1 frame (stacking is decided at
        # frame level): iso-icewm GUI 49696263473 mapped Firefox
        # behind the fullscreen Faseela Store, so the occluded
        # hash never changed after Ctrl+T and a live Firefox
        # read as frozen.
        self.assertEqual(lib.raised, 0x801d80)

    def test_probe_reports_depth_on_window_lines(self):
        rc, out, _ = self._run_xprobe(self.TREE, ["xprobe.py", "probe"])
        self.assertIn("WINDOW 0x2000003 1280x749 map_state=2 depth=2 "
                      "name=Mozilla Firefox", out)
        self.assertIn("WINDOW 0x801d80 1280x749 map_state=2 depth=1",
                      out)

    def test_probe_source_walks_recursively(self):
        # Structural guard: the probe must walk from the root, not
        # enumerate root children as its window source.
        self.assertIn("def _walk", driver.XPROBE_SOURCE)
        self.assertIn("_walk(d, root, 0, out)", driver.XPROBE_SOURCE)
        self.assertNotIn("XQueryTree(d, root", driver.XPROBE_SOURCE)

    def test_probe_no_firefox(self):
        tree = {k: dict(v, children=list(v["children"]), name="")
                for k, v in self.TREE.items()}
        rc, out, _ = self._run_xprobe(tree, ["xprobe.py", "probe"])
        self.assertEqual(rc, 1)
        self.assertIn("NOFIREFOX", out)

    def test_framed_window_opens_and_responds(self):
        # End to end through the driver: a depth-2 Firefox window
        # parses, and the Ctrl+T liveness step (Bug 4) runs on it.
        vm = FakeVM()
        vm.probe_outputs = [self.PROBE_FRAMED]
        vm.hash_outputs = [FirefoxCheckTests.HASH_CHANGED]
        driver.firefox_x11_check(vm, "iso-mate", wait=1, poll_interval=0.01)
        opens = next(c for c in vm.checks
                     if c["name"] == "firefox opens a window")
        self.assertTrue(opens["ok"])
        self.assertIn("0x2000003", opens["detail"])
        responds = next(c for c in vm.checks
                        if c["name"] == "firefox window responds to input")
        self.assertTrue(responds["ok"])
        self.assertIn("ctrl-t", vm.keys)


class FirefoxDiagnosticsTests(unittest.TestCase):
    """Bug 5c (run 47751828821): the diagnostics' `ps -C firefox`
    never matches — the main process comm is `firefox-bin` — so the
    processes section came back empty on all three X11 jobs. The
    probe now uses `ps -C firefox-bin` plus `pgrep -f firefox`."""

    def test_processes_probe_uses_firefox_bin(self):
        vm = FakeVM()
        driver._firefox_diagnostics(vm)
        joined = "\n".join(vm.commands)
        self.assertIn("ps -o pid,stat,etimes,pcpu,pmem,args -C firefox-bin",
                      joined)
        self.assertIn("pgrep -af '[f]irefox'", joined)
        self.assertNotIn("-C firefox ", joined)
        self.assertNotIn('-C firefox"', joined)
        self.assertTrue((vm.out / "firefox-diagnostics.txt").exists())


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

    def test_kde_in_known_flavors(self):
        # The iso-kde map entry: a run holding only out-iso-kde
        # tests exactly iso-kde.
        r = self.run_plan("", "iso-kde")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-kde"])
        self.assertIn("has_iso=true", r.stdout)
        r = self.run_plan("iso-kde", "iso-kde")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-kde"])


    def test_enlightenment_in_known_flavors(self):
        # The iso-enlightenment map entry: a run holding only
        # out-iso-enlightenment tests exactly iso-enlightenment,
        # against faseela-enlightenment-x86_64.iso.
        r = self.run_plan("", "iso-enlightenment")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-enlightenment"])
        self.assertIn("has_iso=true", r.stdout)
        self.assertIn("faseela-enlightenment-x86_64.iso", r.stdout)
        r = self.run_plan("iso-enlightenment", "iso-enlightenment")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-enlightenment"])

    def test_icewm_in_known_flavors(self):
        # The iso-icewm map entry: a run holding only
        # out-iso-icewm tests exactly iso-icewm, against
        # faseela-icewm-x86_64.iso.
        r = self.run_plan("", "iso-icewm")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-icewm"])
        self.assertIn("has_iso=true", r.stdout)
        self.assertIn("faseela-icewm-x86_64.iso", r.stdout)
        r = self.run_plan("iso-icewm", "iso-icewm")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-icewm"])

    def test_hyprland_in_known_flavors(self):
        # The iso-hyprland map entry: a run holding only
        # out-iso-hyprland tests exactly iso-hyprland, against
        # faseela-hyprland-x86_64.iso.
        r = self.run_plan("", "iso-hyprland")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-hyprland"])
        self.assertIn("has_iso=true", r.stdout)
        self.assertIn("faseela-hyprland-x86_64.iso", r.stdout)
        r = self.run_plan("iso-hyprland", "iso-hyprland")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-hyprland"])

    def test_awesome_in_known_flavors(self):
        # The iso-awesome map entry: a run holding only out-iso-awesome
        # tests exactly iso-awesome, against faseela-awesome-x86_64.iso.
        r = self.run_plan("", "iso-awesome")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-awesome"])
        self.assertIn("has_iso=true", r.stdout)
        self.assertIn("faseela-awesome-x86_64.iso", r.stdout)
        r = self.run_plan("iso-awesome", "iso-awesome")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-awesome"])

    def test_openbox_in_known_flavors(self):
        # The iso-openbox map entry: a run holding only
        # out-iso-openbox tests exactly iso-openbox, against
        # faseela-openbox-x86_64.iso.
        r = self.run_plan("", "iso-openbox")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-openbox"])
        self.assertIn("has_iso=true", r.stdout)
        self.assertIn("faseela-openbox-x86_64.iso", r.stdout)
        r = self.run_plan("iso-openbox", "iso-openbox")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-openbox"])

    def test_lxqt_in_known_flavors(self):
        # The iso-lxqt map entry: a run holding only out-iso-lxqt
        # tests exactly iso-lxqt, against faseela-lxqt-x86_64.iso.
        r = self.run_plan("", "iso-lxqt")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-lxqt"])
        self.assertIn("has_iso=true", r.stdout)
        self.assertIn("faseela-lxqt-x86_64.iso", r.stdout)
        r = self.run_plan("iso-lxqt", "iso-lxqt")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-lxqt"])

    def test_i3_in_known_flavors(self):
        # The iso-i3 map entry: a run holding only out-iso-i3
        # tests exactly iso-i3, against faseela-i3-x86_64.iso.
        r = self.run_plan("", "iso-i3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-i3"])
        self.assertIn("has_iso=true", r.stdout)
        self.assertIn("faseela-i3-x86_64.iso", r.stdout)
        r = self.run_plan("iso-i3", "iso-i3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.matrix_of(r), ["iso-i3"])


class GuestMemFloorTests(unittest.TestCase):
    """Bug 6 (retest-13-firefox): at 768 MiB Firefox thrashes on
    squashfs page faults and its startup never completes; at 1280 MiB
    the thrash collapses and startup completes. The driver floors
    guest RAM at 1280 MiB so a manual run with a small QEMU_MEM can
    never re-enter the thrash regime."""

    def test_below_floor_is_raised(self):
        with mock.patch.dict("os.environ", {"QEMU_MEM": "768"}):
            self.assertEqual(driver._guest_mem(), 1280)

    def test_at_floor_unchanged(self):
        with mock.patch.dict("os.environ", {"QEMU_MEM": "1280"}):
            self.assertEqual(driver._guest_mem(), 1280)

    def test_above_floor_unchanged(self):
        with mock.patch.dict("os.environ", {"QEMU_MEM": "2048"}):
            self.assertEqual(driver._guest_mem(), 2048)

    def test_unset_defaults_to_2048(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(driver._guest_mem(), 2048)

    def test_gnome_defaults_to_8192(self):
        # GUI 49114898646: the live overlay is a tmpfs capped at
        # half of RAM, and the store E2E installs a Flathub app +
        # GNOME runtime into it; 2048 MiB left ~525 MiB free and
        # the install died on space + OOM.
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(driver._guest_mem("iso-gnome"), 8192)
            self.assertEqual(driver._guest_mem("iso-kde"), 2048)

    def test_gnome_below_floor_is_raised(self):
        with mock.patch.dict("os.environ", {"QEMU_MEM": "2048"}):
            self.assertEqual(driver._guest_mem("iso-gnome"), 8192)

    def test_gnome_above_floor_unchanged(self):
        with mock.patch.dict("os.environ", {"QEMU_MEM": "8192"}):
            self.assertEqual(driver._guest_mem("iso-gnome"), 8192)


class StoreE2ETests(unittest.TestCase):
    """OCR label location + fail-soft cascade for store_e2e_checks."""

    def test_find_word_is_exact_not_prefix(self):
        words = [_ocr_word("Installed", 100, 100),
                 _ocr_word("Install", 200, 100),
                 _ocr_word("Updates", 100, 200),
                 _ocr_word("Update", 200, 200)]
        self.assertEqual(driver.find_word(words, "Install")["x"], 200)
        self.assertEqual(driver.find_word(words, "Update")["x"], 200)
        self.assertIsNone(driver.find_word(words, "Remove"))

    def test_find_word_region_and_lowest(self):
        words = [_ocr_word("Install", 1080, 190),
                 _ocr_word("Install", 770, 590)]
        # Plan dialog: centre region, lowest occurrence.
        hit = driver.find_word(words, "Install",
                               region=(320, 120, 960, 700),
                               pick="lowest")
        self.assertEqual((hit["x"], hit["y"]), (770, 590))

    def test_parse_ocr_tsv(self):
        tsv = ("level\tpage_num\tblock_num\tpar_num\tline_num\t"
               "word_num\tleft\ttop\twidth\theight\tconf\ttext\n"
               "5\t1\t1\t1\t1\t1\t10\t20\t60\t18\t91.5\tInstall\n"
               "4\t1\t1\t1\t1\t0\t0\t0\t100\t20\t-1\t\n")
        words = driver._parse_ocr_tsv(tsv)
        self.assertEqual(len(words), 1)
        self.assertEqual(words[0]["text"], "Install")
        self.assertEqual((words[0]["x"], words[0]["y"]), (10, 20))

    def test_no_network_fails_all_store_checks_honestly(self):
        class NoNetVM(GnomeFakeVM):
            def run(self, cmd, timeout=60):
                if "ip route" in cmd:
                    self.commands.append(cmd)
                    return 0, ""
                return super().run(cmd, timeout)

        # Stepped clock: network wait deadline passes immediately.
        clock = SteppedClock([0, 0, 1e9])
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver.time, "monotonic", clock):
            vm = NoNetVM()
            driver.store_e2e_checks(vm, "wayland-0")
        self.assertEqual(len(vm.checks), 14)
        self.assertTrue(all(not c["ok"] for c in vm.checks))
        self.assertIn("network", vm.checks[0]["detail"])
        self.assertEqual(vm.clicks, [])

    def test_flathub_catalog_error_fails_honestly(self):
        # No catalog (offline / missing remote): the error state
        # fails the catalog check and cascades, never skips.
        words = [_ocr_word("Flathub", 20, 520),
                 _ocr_word("Couldn't", 300, 300),
                 _ocr_word("load", 400, 300),
                 _ocr_word("Flathub", 460, 300)]
        recorded = []
        def record(name, ok, detail):
            recorded.append((name, ok, detail))
            return ok
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver, "ocr_words",
                                  return_value=words):
            vm = GnomeFakeVM()
            driver._store_flathub_checks(vm, record)
        self.assertEqual(len(recorded), 5)
        self.assertTrue(all(not ok for _n, ok, _d in recorded))
        self.assertIn("catalog error state", recorded[0][2])
        self.assertIn("store-flathub-catalog", vm.shots)
        self.assertEqual(vm.typed, [])

    def test_flathub_missing_flatpak_fails_honestly(self):
        class NoFlatpakVM(GnomeFakeVM):
            def run(self, cmd, timeout=60):
                if "flatpak list" in cmd:
                    self.commands.append(cmd)
                    return 0, "flatpak: not found\nFLATPAK_RC=127\n"
                return super().run(cmd, timeout)
        recorded = []
        def record(name, ok, detail):
            recorded.append((name, ok, detail))
            return ok
        vm = NoFlatpakVM()
        driver._store_flathub_checks(vm, record)
        self.assertEqual(len(recorded), 5)
        self.assertTrue(all(not ok for _n, ok, _d in recorded))
        self.assertIn("flatpak state probe failed", recorded[0][2])
        self.assertEqual(vm.clicks, [])

    def test_flathub_probe_timeout_fails_honestly(self):
        # GUI 49114898646: `flatpak list` timed out after 120 s
        # and the GuiTestError escaped as a harness infra error,
        # masking the install/remove checks. A probe timeout is
        # a check failure with a reason, never an exception.
        class SlowFlatpakVM(GnomeFakeVM):
            def run(self, cmd, timeout=60):
                if "flatpak list" in cmd:
                    self.commands.append(cmd)
                    raise driver.GuiTestError(
                        "command timed out after 120s: flatpak list")
                return super().run(cmd, timeout)
        recorded = []
        def record(name, ok, detail):
            recorded.append((name, ok, detail))
            return ok
        vm = SlowFlatpakVM()
        driver._store_flathub_checks(vm, record)
        self.assertEqual(len(recorded), 5)
        self.assertTrue(all(not ok for _n, ok, _d in recorded))
        self.assertIn("flatpak state probe failed", recorded[0][2])
        self.assertIn("timed out", recorded[0][2])
        self.assertEqual(vm.clicks, [])

    def test_flathub_wrong_detail_app_fails_honestly(self):
        # GUI 49114898646: searching "Calculator" opened Uno
        # Calculator while the detail check claimed the intended
        # app. The detail page's Application ID is OCR-verified
        # before Install; a wrong card fails, never installs.
        def fake_ocr(vm, shot_name):
            if "detail" in shot_name:
                return [_ocr_word("Additional", 300, 600),
                        _ocr_word("uno.platform.uno-calculator",
                                  400, 650)]
            return list(STORE_OCR_WORDS)
        recorded = []
        def record(name, ok, detail):
            recorded.append((name, ok, detail))
            return ok
        with mock.patch.object(driver.time, "sleep", lambda _s: None), \
                mock.patch.object(driver, "ocr_words",
                                  side_effect=fake_ocr):
            vm = GnomeFakeVM()
            driver._store_flathub_checks(vm, record)
        self.assertEqual(len(recorded), 5)
        self.assertTrue(recorded[0][1])   # catalog loads
        self.assertTrue(recorded[1][1])   # search finds app
        self.assertFalse(recorded[2][1])  # detail opens
        self.assertIn("wrong app", recorded[2][2])
        self.assertIn(driver.FLATHUB_E2E_APP_ID, recorded[2][2])
        self.assertFalse(recorded[3][1])  # install not attempted
        self.assertFalse(recorded[4][1])  # remove not attempted
        self.assertEqual(vm.typed, [driver.FLATHUB_E2E_SEARCH])


class SwayPolkitFakeVM(FakeVM):
    """Answers sway_polkit_check probes by command content: agent
    presence, throwaway-password and AUTH_ADMIN-override setup,
    the swaymsg pkexec launch, and the rc marker (which only
    appears after the Authenticate click, unless scripted to
    appear early / never)."""

    def __init__(self, agent=True, rc_after_click="0",
                 rc_before_dialog=None, pw_set=True, rule_set=True,
                 slug="sway"):
        super().__init__()
        self.slug = slug
        self.agent = agent
        self.rc_after_click = rc_after_click
        self.rc_before_dialog = rc_before_dialog
        self.pw_set = pw_set
        self.rule_set = rule_set
        self.launched = False
        self.restored = False

    def run(self, cmd, timeout=60):
        self.commands.append(cmd)
        if "authentication-agent-1" in cmd:
            return 0, "agent-yes" if self.agent else "agent-no"
        if f"{self.slug}-polkit-restored" in cmd:
            self.restored = True
            return 0, f"{self.slug}-polkit-restored"
        if "pw-set" in cmd and "grep -q" in cmd:
            return 0, "pw-set" if self.pw_set else "pw-missing"
        if "pw-set" in cmd:
            return 0, "pw-set"
        if "rule-set" in cmd and "test -s" in cmd:
            return 0, "rule-set" if self.rule_set else "rule-missing"
        if ("swaymsg exec" in cmd or "hl.dsp.exec_cmd" in cmd) \
                and "pkexec" in cmd:
            self.launched = True
            return 0, ""
        if f"cat /tmp/{self.slug}-polkit-rc" in cmd:
            if self.typed and self.rc_after_click is not None:
                return 0, self.rc_after_click
            if self.rc_before_dialog is not None:
                return 0, self.rc_before_dialog
            return 0, ""
        return 0, ""


class SwayPolkitTests(unittest.TestCase):
    """sway_polkit_check: agent alive + throwaway password and
    AUTH_ADMIN override set up (the shipped live session grants
    pkexec silently, run 49053333828) + dialog paints + password
    typed + Authenticate clicked + pkexec rc verified from its
    marker + setup restored. OCR is stubbed; sleeps are stubbed
    so the timeout paths run instantly (monotonic still advances
    via the stub)."""

    AUTH_WORD = [{"text": "Authenticate", "x": 700, "y": 420,
                  "w": 110, "h": 20, "conf": 90.0}]

    def _run_check(self, vm, words):
        clock = itertools.count(0, 100)
        with mock.patch.object(driver, "ocr_words",
                               return_value=words), \
                mock.patch.object(driver.time, "sleep",
                                  lambda s: None), \
                mock.patch.object(driver.time, "monotonic",
                                  lambda: next(clock)):
            return driver.sway_polkit_check(vm)

    def test_authenticates_with_typed_password(self):
        vm = SwayPolkitFakeVM()
        ok, detail = self._run_check(vm, self.AUTH_WORD)
        self.assertTrue(ok, detail)
        self.assertTrue(vm.launched)
        self.assertEqual(vm.typed, [driver._SWAY_POLKIT_PASSWORD])
        self.assertEqual(vm.clicks, [(755, 430)])
        self.assertIn("pkexec rc=0", detail)
        self.assertIn("sway-polkit-dialog", vm.shots)
        # Setup undone: override rule removed, empty passwords back.
        self.assertTrue(vm.restored)
        # Diagnostics captured for the serial log.
        self.assertTrue(any("rules.d" in c for c in vm.commands))

    def test_password_entry_focused_via_label(self):
        words = self.AUTH_WORD + [
            {"text": "Password", "x": 500, "y": 380,
             "w": 80, "h": 20, "conf": 90.0}]
        vm = SwayPolkitFakeVM()
        ok, detail = self._run_check(vm, words)
        self.assertTrue(ok, detail)
        self.assertEqual(vm.clicks, [(700, 390), (755, 430)])
        self.assertEqual(vm.typed, [driver._SWAY_POLKIT_PASSWORD])

    def test_password_setup_failure_fails_without_launch(self):
        vm = SwayPolkitFakeVM(pw_set=False)
        ok, detail = self._run_check(vm, self.AUTH_WORD)
        self.assertFalse(ok)
        self.assertFalse(vm.launched)
        self.assertIn("throwaway live password", detail)
        self.assertTrue(vm.restored)

    def test_rule_setup_failure_fails_without_launch(self):
        vm = SwayPolkitFakeVM(rule_set=False)
        ok, detail = self._run_check(vm, self.AUTH_WORD)
        self.assertFalse(ok)
        self.assertFalse(vm.launched)
        self.assertIn("AUTH_ADMIN", detail)
        self.assertTrue(vm.restored)

    def test_missing_agent_fails_without_launching_pkexec(self):
        vm = SwayPolkitFakeVM(agent=False)
        ok, detail = self._run_check(vm, self.AUTH_WORD)
        self.assertFalse(ok)
        self.assertFalse(vm.launched)
        self.assertIn("not running", detail)

    def test_dialog_never_paints_fails(self):
        vm = SwayPolkitFakeVM(rc_after_click=None)
        ok, detail = self._run_check(vm, [])
        self.assertFalse(ok)
        self.assertIn("never painted", detail)
        self.assertEqual(vm.clicks, [])

    def test_pkexec_without_dialog_is_not_a_pass(self):
        # Silent grant even with password + override: pkexec exits
        # before any dialog — the dialog painting is part of the
        # proof, so this fails (and setup is still restored).
        vm = SwayPolkitFakeVM(rc_before_dialog="0")
        ok, detail = self._run_check(vm, [])
        self.assertFalse(ok)
        self.assertIn("no authentication dialog", detail)
        self.assertTrue(vm.restored)

    def test_rejected_password_fails(self):
        vm = SwayPolkitFakeVM(rc_after_click="126")
        ok, detail = self._run_check(vm, self.AUTH_WORD)
        self.assertFalse(ok)
        self.assertIn("pkexec rc=126", detail)

    def test_rc_marker_polluted_by_job_notification(self):
        # Budgie run 49491870347: pkexec authenticated (rc=0) but
        # the serial shell appended its "[1]+ Done ..." job
        # notification to the rc-marker read, so the exact-match
        # parse failed a working authentication. The marker is a
        # single integer; shell noise around it is not the rc.
        vm = SwayPolkitFakeVM(
            rc_after_click="0\n[1]+  Done   systemd-run --user "
                           "--scope --quiet sh -c 'pkexec true'")
        ok, detail = self._run_check(vm, self.AUTH_WORD)
        self.assertTrue(ok, detail)
        self.assertIn("pkexec rc=0", detail)
        self.assertNotIn("Done", detail)

    def test_wayland_display_discovery(self):
        vm = FakeVM(run_script=["/run/user/1000/wayland-1\n"])
        self.assertEqual(driver.sway_wayland_display(vm), "wayland-1")
        vm = FakeVM(run_script=[""])
        self.assertEqual(driver.sway_wayland_display(vm), "")


class AwesomeFakeVM(FakeVM):
    """FakeVM for test_awesome_extras: healthy guest answers by
    command content; the keybind-help shot differs from the desktop
    shot (the popup changed the frame)."""

    def run(self, cmd, timeout=60):
        self.commands.append(cmd)
        if "awesome -c" in cmd and "-k" in cmd:
            return 0, "rc=0"
        if "faseela-install.desktop" in cmd:
            return 0, ("INSTALLER-LIVE\n/usr/bin/start-awesome\n"
                       "/usr/bin/awesome\n/usr/bin/awesome-client\n"
                       "/usr/bin/faseela-store")
        if "setxkbmap -query" in cmd:
            return 0, ("layout:     us,ara\n"
                       "options:    grp:alt_shift_toggle")
        if "50-faseela.conf" in cmd:
            return 0, ("background=/usr/share/backgrounds/faseela/"
                       "default.png\nuser-session=awesome\nWP-OK")
        if "awesome-client" in cmd:
            return 0, "   string \"#1d2330 #ebc156\""
        if "pgrep" in cmd:
            return 0, "yes"
        if "cupsd" in cmd:
            return 0, ("/usr/sbin/cupsd\n"
                       "/usr/bin/system-config-printer\n"
                       "cups.service enabled")
        if "keybinds.txt" in cmd:
            return 0, "24\nHELP-AR-OK"
        return 0, ""

    def shot(self, name):
        self.shots.append(name)
        if name == "awesome-keybind-help":
            return {"distinct": 99, "dominant_pct": 20, "black_pct": 5}
        return {"distinct": 42, "dominant_pct": 35, "black_pct": 12}


class AwesomeTests(unittest.TestCase):
    """iso-awesome driver support: LightDM + X11 flow (test_x11) with
    awesome extras. No QEMU: helpers run against canned guest output,
    wiring asserted on the source (hyprland precedent)."""

    def test_flavors_entry(self):
        self.assertEqual(driver.FLAVORS["iso-awesome"], ("awesome", None))
        self.assertIn("iso-awesome", sorted(driver.FLAVORS))
        self.assertIn("awesome", driver.SESSION_BINARIES)
        import inspect
        src = inspect.getsource(driver.main)
        self.assertIn('"iso-awesome"', src)
        src = inspect.getsource(driver.test_x11)
        self.assertIn('"iso-awesome": (["awesome"], "thunar", '
                      '"xfce4-terminal")', src)
        self.assertIn("test_awesome_extras(vm)", src)

    def test_screensaver_deactivate_only(self):
        self.assertEqual(driver._SCREENSAVER["iso-awesome"][0], "none")
        vm = FakeVM()
        driver._set_screensaver(vm, "iso-awesome", False)
        self.assertEqual(vm.commands, [])  # no setter to flip
        driver._deactivate_screensaver(vm, "iso-awesome")
        self.assertIn("xfce4-screensaver-command -d", vm.commands[0])

    def test_extras_all_pass_on_healthy_guest(self):
        vm = AwesomeFakeVM()
        driver.test_awesome_extras(vm)
        names = [c["name"] for c in vm.checks]
        self.assertEqual(len(names), 9, names)
        self.assertTrue(all(c["ok"] for c in vm.checks), vm.checks)
        self.assertIn("meta_l-s", vm.keys)
        self.assertIn("awesome-desktop", vm.shots)
        self.assertIn("awesome-keybind-help", vm.shots)

    def test_autostart_probes_use_bracketed_full_match(self):
        # Regression (GUI 49659137052): xfce4-screensaver is 17 chars,
        # over the 15-char comm limit, so `pgrep -x xfce4-screensaver`
        # could never match. All four autostart probes must be
        # bracketed `pgrep -f`, never `-x`.
        vm = AwesomeFakeVM()
        driver.test_awesome_extras(vm)
        cmds = "\n".join(vm.commands)
        self.assertIn("pgrep -u live -f '[x]fce4-screensaver'", cmds)
        self.assertIn("pgrep -u live -f '[b]lueman-applet'", cmds)
        self.assertNotIn("pgrep -u live -x xfce4-screensaver", cmds)
        # The helper itself routes any bare >15-char name to -f.
        vm2 = FakeVM(run_script=["yes"])
        ok, _d = driver.session_procs_alive(
            vm2, ["xfce4-screensaver"], wait=0)
        self.assertTrue(ok)
        self.assertIn("pgrep -u live -f '[x]fce4-screensaver'",
                      vm2.commands[0])

    def test_extras_fail_honestly_on_broken_guest(self):
        # Empty answers everywhere: every check must FAIL, none skip.
        vm = FakeVM()
        # No 120 s proc poll in the unit test: same code, wait=0.
        real = driver.session_procs_alive
        driver.session_procs_alive = (
            lambda v, procs, wait=0, **kw: real(v, procs, wait=0, **kw))
        try:
            driver.test_awesome_extras(vm)
        finally:
            driver.session_procs_alive = real
        self.assertEqual(len(vm.checks), 9, vm.checks)
        self.assertFalse(any(c["ok"] for c in vm.checks), vm.checks)


class HyprlandTests(unittest.TestCase):
    """iso-hyprland driver support, modelled on test_sway (console
    login + wlroots), not test_x11/test_gnome. No QEMU, no network:
    the helpers are exercised against canned guest output and the
    flow wiring is asserted on the source, as with iso-sway (which
    has no full-flow harness either)."""

    TOOLING = ("/usr/bin/start-hyprland\n/usr/bin/Hyprland\n"
               "/usr/bin/hyprctl\n/usr/bin/grim\n/usr/bin/waybar\n"
               "/usr/bin/foot\n"
               "/usr/libexec/xdg-desktop-portal-wlr")

    def test_flavors_entry(self):
        self.assertEqual(driver.FLAVORS["iso-hyprland"],
                         ("hyprland", driver.test_hyprland))
        self.assertIn("iso-hyprland", sorted(driver.FLAVORS))
        # Modelled on test_sway, not aliased to it (and not X11).
        self.assertIsNot(driver.test_hyprland, driver.test_sway)
        self.assertIsNot(driver.test_hyprland, driver.test_x11)

    def test_tablet_for_polkit_clicks(self):
        # The polkit Authenticate click needs the absolute pointer,
        # exactly as on iso-sway/iso-cinnamon.
        import inspect
        src = inspect.getsource(driver.main)
        self.assertIn("iso-hyprland", driver.TABLET_FLAVORS)
        self.assertIn("tablet=flavor in TABLET_FLAVORS", src)

    def test_check_list_is_19_and_matches_flow(self):
        import inspect
        self.assertEqual(len(driver.HYPRLAND_CHECK_NAMES), 19)
        src = inspect.getsource(driver.test_hyprland)
        for name in driver.HYPRLAND_CHECK_NAMES:
            if name == "desktop paints":
                # Recorded by desktop_paints(), not a literal here.
                self.assertIn("desktop_paints(vm)", src)
                continue
            if name == driver.EMOJI_CHECK_NAME:
                # Recorded via the shared constant (iso-sway too).
                self.assertIn("EMOJI_CHECK_NAME", src)
                self.assertIn("color_emoji_check(vm", src)
                continue
            # The tooling/theme names wrap across source lines;
            # compare on whitespace-normalized source.
            flat = " ".join(src.split())
            self.assertIn(" ".join(name.split())[:40], flat, name)

    def test_tooling_check_passes_with_portal(self):
        vm = FakeVM(run_script=[self.TOOLING])
        ok, _ = driver.hyprland_tooling_check(vm)
        self.assertTrue(ok)
        self.assertIn("/usr/libexec/xdg-desktop-portal-wlr",
                      vm.commands[0])

    def test_tooling_check_fails_without_portal(self):
        # Portal-hyprland absent from the libexec probe: PATH tools
        # alone must not pass (the iso-sway portal-wlr lesson).
        vm = FakeVM(run_script=[self.TOOLING.rsplit("\n", 1)[0]])
        ok, _ = driver.hyprland_tooling_check(vm)
        self.assertFalse(ok)

    def test_tooling_check_fails_without_waybar(self):
        vm = FakeVM(run_script=[self.TOOLING.replace(
            "/usr/bin/waybar\n", "")])
        ok, _ = driver.hyprland_tooling_check(vm)
        self.assertFalse(ok)

    def test_portal_wlr_hyprland_check(self):
        vm = FakeVM(run_script=["portal-wlr-ok"])
        ok, _ = driver.portal_wlr_hyprland_check(vm)
        self.assertTrue(ok)
        self.assertIn("wlr.portal", vm.commands[0])
        vm = FakeVM(run_script=["portal-wlr-missing"])
        ok, _ = driver.portal_wlr_hyprland_check(vm)
        self.assertFalse(ok)

    def test_hyprctl_answers(self):
        vm = FakeVM(run_script=[
            "Monitor Virtual-1 (ID 0):\n\t1280x800@74.99400 at 0x0\n"])
        ok, _ = driver.hyprctl_answers(vm)
        self.assertTrue(ok)
        # The serial shell must discover the instance signature.
        self.assertIn("HYPRLAND_INSTANCE_SIGNATURE", vm.commands[0])
        self.assertIn("hyprctl monitors", vm.commands[0])
        vm = FakeVM(run_script=["Couldn't connect to socket. (4)"])
        ok, _ = driver.hyprctl_answers(vm)
        self.assertFalse(ok)

    def test_installer_entry_check(self):
        vm = FakeVM(run_script=[
            "installer-bin-ok\n"
            "/usr/share/applications/calamares.desktop\n"])
        ok, detail = driver.installer_entry_check(vm)
        self.assertTrue(ok, detail)
        self.assertIn("calamares.desktop", detail)
        # Binary without a desktop entry is not an entry.
        vm = FakeVM(run_script=["installer-bin-ok\n"])
        ok, _ = driver.installer_entry_check(vm)
        self.assertFalse(ok)
        # Entry without the binary is not installable either.
        vm = FakeVM(run_script=[
            "/home/live/Desktop/install.desktop\n"])
        ok, _ = driver.installer_entry_check(vm)
        self.assertFalse(ok)

    def test_hyprctl_exec_uses_lua_dispatcher(self):
        # GUI 49184636022: legacy `dispatch exec foot` is a Lua
        # syntax error under the Lua config; the dispatcher
        # expression must be hl.dsp.exec_cmd("...") with shell
        # expansions escaped so $? survives to the session.
        cmd = driver._hyprctl_exec(
            "sh -c 'pkexec true; echo $? > /tmp/rc'")
        self.assertIn(
            'hyprctl dispatch "hl.dsp.exec_cmd('
            '\\"sh -c \'pkexec true; echo \\$? > /tmp/rc\'\\")"',
            cmd)
        self.assertNotIn("dispatch exec", cmd)

    def test_wayland_display_alias(self):
        self.assertIs(driver.sway_wayland_display,
                      driver.wayland_display)
        vm = FakeVM(run_script=["/run/user/1000/wayland-1\n"])
        self.assertEqual(driver.wayland_display(vm), "wayland-1")


def _write_ppm(path, w, h, pixel):
    """Solid-colour P6 PPM; pixel(x, y) -> (r, g, b)."""
    body = bytearray()
    for y in range(h):
        for x in range(w):
            body += bytes(pixel(x, y))
    path.write_bytes(f"P6\n{w} {h}\n255\n".encode() + bytes(body))


class EmojiFakeVM(FakeVM):
    """shot('emoji') materialises the scripted after-frame."""

    def __init__(self, run_script, after_pixel):
        super().__init__(run_script=run_script)
        self.after_pixel = after_pixel

    def shot(self, name):
        self.shots.append(name)
        _write_ppm(self.out / f"{name}.ppm", 64, 64,
                   self.after_pixel)
        return {"distinct": 42, "black_pct": 12}


class ColorEmojiTests(unittest.TestCase):
    """Colour-emoji proof (faseela-repo PR #430): fc-match must
    resolve `emoji` to Noto Color Emoji AND glyphs painted in
    foot must be coloured. Monochrome glyphs (the bug Jana saw)
    and a monochrome fc-match resolution both fail; no skip."""

    DARK = (20, 20, 24)
    YELLOW = (250, 200, 40)   # saturated, like 😀
    GREY = (210, 210, 210)    # monochrome glyph

    def _vm(self, family, glyph):
        vm = EmojiFakeVM(
            [family + "\n"],
            lambda x, y: glyph if x < 32 else self.DARK)
        _write_ppm(vm.out / "foot-text.ppm", 64, 64,
                   lambda x, y: self.DARK)
        return vm

    def test_color_emoji_passes(self):
        vm = self._vm("Noto Color Emoji", self.YELLOW)
        with mock.patch.object(driver.time, "sleep",
                               lambda s: None):
            ok, detail = driver.color_emoji_check(vm, "foot-text")
        self.assertTrue(ok, detail)
        self.assertIn("fc-match", vm.commands[0])
        self.assertIn("emoji", vm.commands[0])
        self.assertIn("emoji", vm.shots)
        # The typed command is pure ASCII octal escapes (the VGA
        # keymap cannot type emoji) and decodes to real emoji.
        typed = vm.typed[0]
        typed.encode("ascii")
        self.assertIn("\\360\\237\\230\\200", typed)

    def test_monochrome_glyphs_fail(self):
        # fc-match fixed but foot still paints B&W: fail.
        vm = self._vm("Noto Color Emoji", self.GREY)
        with mock.patch.object(driver.time, "sleep",
                               lambda s: None):
            ok, detail = driver.color_emoji_check(vm, "foot-text")
        self.assertFalse(ok)
        self.assertIn("monochrome", detail)

    def test_monochrome_fc_match_fails(self):
        # Coloured paint from another font while the generic
        # family still resolves monochrome: fail.
        vm = self._vm("DejaVu Sans", self.YELLOW)
        with mock.patch.object(driver.time, "sleep",
                               lambda s: None):
            ok, detail = driver.color_emoji_check(vm, "foot-text")
        self.assertFalse(ok)
        self.assertIn("DejaVu Sans", detail)

    def test_saturated_diff_ignores_static_wallpaper(self):
        # Saturated pixels present in BOTH frames (lapis/gold
        # wallpaper) must not count.
        with tempfile.TemporaryDirectory() as td:
            before, after = Path(td) / "a.ppm", Path(td) / "b.ppm"
            for p in (before, after):
                _write_ppm(p, 32, 32, lambda x, y: (15, 25, 108))
            count, _ = driver.emoji_saturated_diff(before, after)
            self.assertEqual(count, 0)
            count, why = driver.emoji_saturated_diff(
                before, Path(td) / "missing.ppm")
            self.assertEqual(count, 0)
            self.assertIn("unreadable", why)

    def test_wired_into_sway_and_hyprland(self):
        import inspect
        for fn in (driver.test_sway, driver.test_hyprland):
            src = inspect.getsource(fn)
            self.assertIn("color_emoji_check(vm", src)
            self.assertIn("EMOJI_CHECK_NAME", src)
        self.assertIn(driver.EMOJI_CHECK_NAME,
                      driver.HYPRLAND_CHECK_NAMES)


class HyprlandPolkitTests(unittest.TestCase):
    """hyprland_polkit_check shares _wlroots_polkit_check with
    iso-sway; only the launch (hyprctl Lua dispatcher) and the
    slug-named marker/shots differ. OCR/sleeps stubbed as in
    SwayPolkitTests."""

    def test_authenticates_with_typed_password(self):
        vm = SwayPolkitFakeVM(slug="hyprland")
        clock = itertools.count(0, 100)
        with mock.patch.object(
                driver, "ocr_words",
                return_value=SwayPolkitTests.AUTH_WORD), \
                mock.patch.object(driver.time, "sleep",
                                  lambda s: None), \
                mock.patch.object(driver.time, "monotonic",
                                  lambda: next(clock)):
            ok, detail = driver.hyprland_polkit_check(vm)
        self.assertTrue(ok, detail)
        self.assertTrue(vm.launched)
        self.assertTrue(any("hl.dsp.exec_cmd" in c
                            and "pkexec" in c for c in vm.commands))
        self.assertEqual(vm.typed, [driver._SWAY_POLKIT_PASSWORD])
        self.assertIn("hyprland-polkit-dialog", vm.shots)
        self.assertTrue(vm.restored)


class CinnamonPolkitFakeVM(FakeVM):
    """Answers cinnamon_polkit_check probes by command content:
    shell presence, AUTH_ADMIN-override setup, the in-session
    Eval pkexec launch, and the rc marker (which only appears
    after the Authenticate click, unless scripted to appear
    early / never)."""

    def __init__(self, shell=True, rc_after_click="0",
                 rc_before_dialog=None, rule_set=True,
                 launch_ok=True):
        super().__init__()
        self.shell = shell
        self.rc_after_click = rc_after_click
        self.rc_before_dialog = rc_before_dialog
        self.rule_set = rule_set
        self.launch_ok = launch_ok
        self.launched = False
        self.restored = False

    def run(self, cmd, timeout=60):
        self.commands.append(cmd)
        if "pgrep -x cinnamon" in cmd:
            return 0, "shell-yes" if self.shell else "shell-no"
        if "cinnamon-polkit-restored" in cmd:
            self.restored = True
            return 0, "cinnamon-polkit-restored"
        if "pw-set" in cmd:
            return 0, "pw-set"
        if "rule-set" in cmd and "test -s" in cmd:
            return 0, "rule-set" if self.rule_set else "rule-missing"
        if "org.Cinnamon.Eval" in cmd:
            self.launched = True
            return 0, "(true, '1234')" if self.launch_ok \
                else "(false, 'error')"
        if "cat /tmp/cinnamon-polkit-rc" in cmd:
            if self.typed and self.rc_after_click is not None:
                return 0, self.rc_after_click
            if self.rc_before_dialog is not None:
                return 0, self.rc_before_dialog
            return 0, ""
        return 0, ""


class CinnamonPolkitTests(unittest.TestCase):
    """cinnamon_polkit_check: shell agent alive + AUTH_ADMIN
    override set up (the shipped live session grants pkexec
    silently) + dialog paints + Authenticate clicked with the
    entry EMPTY (the regression: upstream disabled the button
    and dropped empty responses) + pkexec rc verified from its
    marker + override removed. OCR/sleeps stubbed like
    SwayPolkitTests."""

    AUTH_WORD = [{"text": "Authenticate", "x": 700, "y": 420,
                  "w": 110, "h": 20, "conf": 90.0}]

    # GUI 49079901379 verbatim OCR of the painted dialog frame:
    # title + body read fine, but neither the white-on-blue
    # "Authenticate" label nor the "Password" placeholder ever
    # OCR'd, so word-only detection polled the full 180 s and
    # reported "never painted" over a plainly painted dialog.
    DIALOG_OCR_49079901379 = [
        {"text": t, "x": 500 + 40 * i, "y": 260, "w": 38,
         "h": 16, "conf": 80.0}
        for i, t in enumerate(
            "Authentication Required Authentication is needed "
            "to run /usr/bin/true' as the super user".split())]
    # Blue Authenticate button measured on that run's frame.
    AUTH_BLOB = {"x": 646, "y": 521, "w": 150, "h": 41,
                 "cx": 720, "cy": 541, "area": 5639}

    def _run_check(self, vm, words, blob=None):
        clock = itertools.count(0, 100)
        with mock.patch.object(driver, "ocr_words",
                               return_value=words), \
                mock.patch.object(driver, "find_primary_button",
                                  return_value=blob), \
                mock.patch.object(driver.time, "sleep",
                                  lambda s: None), \
                mock.patch.object(driver.time, "monotonic",
                                  lambda: next(clock)):
            return driver.cinnamon_polkit_check(vm)

    def test_authenticates_with_empty_password(self):
        vm = CinnamonPolkitFakeVM()
        ok, detail = self._run_check(vm, self.AUTH_WORD)
        self.assertTrue(ok, detail)
        self.assertTrue(vm.launched)
        # Empty submitted first (rejected, dialog stayed), then
        # the throwaway password typed and authenticated.
        self.assertEqual(len(vm.typed), 1)
        self.assertEqual(vm.clicks, [(755, 430), (755, 430)])
        self.assertIn("empty submission", detail)
        self.assertIn("pkexec rc=0", detail)
        self.assertIn("cinnamon-polkit-dialog", vm.shots)
        self.assertTrue(vm.restored)
        # Override lives in /etc (evaluated before /usr/share).
        self.assertTrue(any("/etc/polkit-1/rules.d/00-" in c
                            for c in vm.commands))

    def test_missing_shell_fails_without_launching_pkexec(self):
        vm = CinnamonPolkitFakeVM(shell=False)
        ok, detail = self._run_check(vm, self.AUTH_WORD)
        self.assertFalse(ok)
        self.assertFalse(vm.launched)
        self.assertIn("not running", detail)

    def test_rule_setup_failure_fails_without_launch(self):
        vm = CinnamonPolkitFakeVM(rule_set=False)
        ok, detail = self._run_check(vm, self.AUTH_WORD)
        self.assertFalse(ok)
        self.assertFalse(vm.launched)
        self.assertIn("AUTH_ADMIN", detail)
        self.assertTrue(vm.restored)

    def test_launch_failure_fails(self):
        vm = CinnamonPolkitFakeVM(launch_ok=False)
        ok, detail = self._run_check(vm, self.AUTH_WORD)
        self.assertFalse(ok)
        self.assertIn("could not launch pkexec", detail)
        self.assertTrue(vm.restored)

    def test_dialog_never_paints_fails(self):
        vm = CinnamonPolkitFakeVM(rc_after_click=None)
        ok, detail = self._run_check(vm, [])
        self.assertFalse(ok)
        self.assertIn("never painted", detail)
        self.assertEqual(vm.clicks, [])
        self.assertTrue(vm.restored)

    def test_pkexec_without_dialog_is_not_a_pass(self):
        # Silent grant even with the override: pkexec exits
        # before any dialog — not a pass (and override removed).
        vm = CinnamonPolkitFakeVM(rc_before_dialog="0")
        ok, detail = self._run_check(vm, [])
        self.assertFalse(ok)
        self.assertIn("no authentication dialog", detail)
        self.assertTrue(vm.restored)

    def test_rejected_empty_password_fails(self):
        vm = CinnamonPolkitFakeVM(rc_after_click="126")
        ok, detail = self._run_check(vm, self.AUTH_WORD)
        self.assertFalse(ok)
        self.assertIn("pkexec rc=126", detail)

    def test_dialog_detected_by_markers_and_blue_button(self):
        # 49079901379 regression: no Authenticate/Password OCR
        # words at all — markers + blue blob must find the
        # dialog, click Authenticate empty, focus the entry by
        # geometry, type, and authenticate.
        vm = CinnamonPolkitFakeVM()
        ok, detail = self._run_check(
            vm, self.DIALOG_OCR_49079901379, blob=self.AUTH_BLOB)
        self.assertTrue(ok, detail)
        self.assertEqual(vm.clicks,
                         [(720, 541), (640, 471), (720, 541)])
        self.assertEqual(len(vm.typed), 1)
        self.assertIn("pkexec rc=0", detail)
        self.assertTrue(vm.restored)

    def test_truncated_title_marker_still_detects(self):
        words = [{"text": t, "x": 500, "y": 260, "w": 90,
                  "h": 16, "conf": 70.0}
                 for t in ("Authentication", "Requir")]
        vm = CinnamonPolkitFakeVM()
        ok, detail = self._run_check(vm, words,
                                     blob=self.AUTH_BLOB)
        self.assertTrue(ok, detail)

    def test_markers_without_button_never_paints(self):
        # Dialog text but no clickable Authenticate (no word,
        # no blue blob): not a usable dialog — honest failure,
        # no blind clicks.
        vm = CinnamonPolkitFakeVM(rc_after_click=None)
        ok, detail = self._run_check(
            vm, self.DIALOG_OCR_49079901379, blob=None)
        self.assertFalse(ok)
        self.assertIn("never painted", detail)
        self.assertEqual(vm.clicks, [])
        self.assertTrue(vm.restored)

    def test_blue_blob_without_dialog_text_never_paints(self):
        # A blue blob alone (browser chrome) is not the dialog.
        vm = CinnamonPolkitFakeVM(rc_after_click=None)
        ok, detail = self._run_check(vm, [], blob=self.AUTH_BLOB)
        self.assertFalse(ok)
        self.assertIn("never painted", detail)
        self.assertEqual(vm.clicks, [])


class QemuCmdTests(unittest.TestCase):
    """VM._qemu_cmd() (install-test support): with no disk the command
    is exactly the old one; with a disk it gains a virtio-blk drive
    (the CLI installed-boot test's device — the manual Calamares test
    hit an unaligned-write rejection on the IDE `-hda` model) with
    bootindex 2 when the ISO is present (live session) and 1 when
    the disk boots alone; a disk-only VM has no -cdrom."""

    def test_no_disk_is_the_old_command(self):
        vm = driver.VM(Path("iso/faseela-mate-x86_64.iso"),
                       Path("/tmp/out"), "kvm", 2048, 2)
        cmd = vm._qemu_cmd()
        self.assertEqual(cmd, [
            "qemu-system-x86_64",
            "-accel", "kvm", "-cpu", "host",
            "-m", "2048", "-smp", "2",
            "-cdrom", "iso/faseela-mate-x86_64.iso", "-boot", "d",
            "-display", "none", "-vga", "std",
            "-serial", "unix:/tmp/out/serial.sock,server,nowait",
            "-monitor", "unix:/tmp/out/monitor.sock,server,nowait",
            "-nic", "none", "-no-reboot",
        ])

    def test_live_with_disk_bootindex_2(self):
        vm = driver.VM(Path("iso/faseela-mate-x86_64.iso"),
                       Path("/tmp/out"), "kvm", 2048, 2,
                       disk=Path("install-disk.qcow2"))
        cmd = vm._qemu_cmd()
        self.assertIn("-drive", cmd)
        drive = cmd[cmd.index("-drive") + 1]
        self.assertEqual(drive, "file=install-disk.qcow2,if=none,"
                         "id=install-disk,format=qcow2")
        device = cmd[cmd.index("-device") + 1]
        self.assertEqual(device, "virtio-blk-pci,drive=install-disk,"
                         "bootindex=2")
        self.assertEqual(cmd[cmd.index("-boot") + 1], "d")
        self.assertIn("-cdrom", cmd)

    def test_disk_only_bootindex_1_no_cdrom(self):
        vm = driver.VM(None, Path("/tmp/out"), "kvm", 2048, 2,
                       disk=Path("install-disk.qcow2"), boot="c")
        cmd = vm._qemu_cmd()
        self.assertNotIn("-cdrom", cmd)
        device = cmd[cmd.index("-device") + 1]
        self.assertEqual(device, "virtio-blk-pci,drive=install-disk,"
                         "bootindex=1")
        self.assertEqual(cmd[cmd.index("-boot") + 1], "c")

    def test_network_and_tablet_for_store_e2e(self):
        # iso-gnome only (set in main): user-mode NIC so the store
        # can fetch from the repository, usb-tablet + QMP so the
        # driver can click OCR-located labels. Other flavors keep
        # -nic none and no pointer (test_no_disk_is_the_old_command).
        vm = driver.VM(Path("iso/faseela-gnome-x86_64.iso"),
                       Path("/tmp/out"), "kvm", 2048, 2,
                       network=True, tablet=True)
        cmd = vm._qemu_cmd()
        self.assertEqual(cmd[cmd.index("-nic") + 1],
                         "user,model=virtio-net-pci")
        self.assertIn("usb-tablet,bus=xhci.0", cmd)
        self.assertIn("qemu-xhci,id=xhci", cmd)
        self.assertEqual(cmd[cmd.index("-qmp") + 1],
                         "unix:/tmp/out/qmp.sock,server,nowait")

    def test_uefi_live_pflash_and_iso_bootindex_1(self):
        # Install test --firmware uefi, live phase: OVMF pflash
        # (CODE read-only, VARS writable copy), ISO as ide-cd with
        # bootindex 1 ahead of the install disk's 2 (OVMF orders by
        # bootindex; -cdrom carries none).
        vm = driver.VM(Path("iso/faseela-mate-x86_64.iso"),
                       Path("/tmp/out"), "kvm", 2048, 2,
                       disk=Path("install-disk.qcow2"),
                       firmware="uefi",
                       ovmf_code=Path("/usr/share/OVMF/OVMF_CODE_4M.fd"),
                       ovmf_vars=Path("install-disk-ovmf-vars.fd"))
        cmd = vm._qemu_cmd()
        self.assertIn("if=pflash,format=raw,readonly=on,"
                      "file=/usr/share/OVMF/OVMF_CODE_4M.fd", cmd)
        self.assertIn("if=pflash,format=raw,"
                      "file=install-disk-ovmf-vars.fd", cmd)
        self.assertNotIn("-cdrom", cmd)
        self.assertIn("ide-cd,drive=install-iso,bootindex=1", cmd)
        self.assertIn("virtio-blk-pci,drive=install-disk,bootindex=2",
                      cmd)

    def test_uefi_disk_only_boots_disk_first(self):
        vm = driver.VM(None, Path("/tmp/out"), "kvm", 2048, 2,
                       disk=Path("install-disk.qcow2"), boot="c",
                       firmware="uefi",
                       ovmf_code=Path("/usr/share/OVMF/OVMF_CODE_4M.fd"),
                       ovmf_vars=Path("install-disk-ovmf-vars.fd"))
        cmd = vm._qemu_cmd()
        self.assertIn("virtio-blk-pci,drive=install-disk,bootindex=1",
                      cmd)
        self.assertNotIn("ide-cd,drive=install-iso,bootindex=1", cmd)

    def test_uefi_requires_ovmf_paths(self):
        with self.assertRaises(ValueError):
            driver.VM(None, Path("/tmp/out"), "kvm", 2048, 2,
                      firmware="uefi")
        with self.assertRaises(ValueError):
            driver.VM(None, Path("/tmp/out"), "kvm", 2048, 2,
                      firmware="coreboot")

    def test_tcg_uses_cpu_max(self):
        vm = driver.VM(Path("iso/x.iso"), Path("/tmp/out"), "tcg",
                       2048, 2)
        cmd = vm._qemu_cmd()
        self.assertEqual(cmd[cmd.index("-cpu") + 1], "max")



class BudgieTests(unittest.TestCase):
    """iso-budgie driver support: LightDM greeter + Budgie 10.10
    Wayland (labwc). No QEMU: wiring asserted on the source, as
    with iso-hyprland."""

    def test_flavors_entry(self):
        self.assertEqual(driver.FLAVORS["iso-budgie"],
                         ("budgie", driver.test_budgie))
        self.assertIn("iso-budgie", sorted(driver.FLAVORS))
        self.assertIsNot(driver.test_budgie, driver.test_x11)
        self.assertIsNot(driver.test_budgie, driver.test_gnome)
        self.assertIsNot(driver.test_budgie, driver.test_kde)

    def test_tablet_for_polkit_clicks(self):
        import inspect
        src = inspect.getsource(driver.main)
        self.assertIn("iso-budgie", driver.TABLET_FLAVORS)
        self.assertIn("tablet=flavor in TABLET_FLAVORS", src)

    def test_check_names_present_no_skips(self):
        import inspect
        src = inspect.getsource(driver.test_budgie)
        for name in ("session processes alive",
                     "audio stack answers (pactl/wpctl)",
                     "theme Faseela-Dark / Faseela",
                     "wallpaper is the Faseela image",
                     "keyboard us/ara with Alt+Shift toggle",
                     "systemd: 0 failed units",
                     "thunar opens",
                     "terminal opens (xfce4-terminal)",
                     "budgie control center opens",
                     "faseela store opens",
                     "installer entry present",
                     "keybinds help present (ar+en)",
                     "budgie polkit agent authenticates",
                     "firefox opens (firefox-bin alive)",
                     "lock screen paints",
                     "lock screen unlocks with empty password"):
            self.assertIn(name, src)
        self.assertIn("greeter_login_x11(vm)", src)
        self.assertIn("desktop_paints(vm)", src)
        # Printing + Bluetooth gates (shared helper, same names
        # Enlightenment/IceWM record): Budgie was proven 21/21
        # (GUI 49494348224) without them.
        self.assertIn("printing_bluetooth_checks(vm)", src)

    def test_session_binaries_cover_budgie(self):
        self.assertIn("budgie-panel", driver.SESSION_BINARIES)
        self.assertIn("labwc", driver.SESSION_BINARIES)


class OpenboxTests(unittest.TestCase):
    """iso-openbox: standalone Openbox via the shared X11 flow."""

    def test_flavors_entry(self):
        self.assertEqual(driver.FLAVORS["iso-openbox"], ("openbox", None))
        self.assertIn("iso-openbox", sorted(driver.FLAVORS))
        self.assertEqual(len(driver.FLAVORS), 17)

    def test_x11_flow_wiring(self):
        import inspect
        src = inspect.getsource(driver.test_x11)
        self.assertIn('"iso-openbox": (["openbox", "tint2", "pcmanfm"]', src)
        self.assertIn("test_openbox_extras(vm)", src)
        main_src = inspect.getsource(driver.main)
        self.assertIn('"iso-openbox"', main_src)

    def test_extras_checks_are_honest(self):
        import inspect
        src = inspect.getsource(driver.test_openbox_extras)
        for marker in ("tint2", "polkit-mate", "blueman", "us,ara",
                       "faseela-install.desktop", "Faseela-Dark"):
            self.assertIn(marker, src)

    def test_session_binaries_cover_openbox(self):
        self.assertIn("openbox-session", driver.SESSION_BINARIES)
        self.assertIn("openbox", driver.SESSION_BINARIES)


class I3Tests(unittest.TestCase):
    """iso-i3 driver support: LightDM + X11 flow (test_x11) with
    i3-specific extras. No QEMU: extras run against canned guest
    output, wiring asserted on the source."""

    def test_flavors_entry(self):
        self.assertEqual(driver.FLAVORS["iso-i3"], ("i3", None))
        self.assertIn("iso-i3", sorted(driver.FLAVORS))
        import inspect
        self.assertIn('"iso-i3"', inspect.getsource(driver.main))
        self.assertIn("test_i3_extras(vm)",
                      inspect.getsource(driver.test_x11))
        self.assertIn("i3bar", driver.SESSION_BINARIES)

    def test_extras_all_pass_on_healthy_guest(self):
        vm = FakeVM(run_script=[
            "rc=0",                                   # i3 -C
            "layout:     us,ara\noptions:    grp:alt_shift_toggle",
            '[{"full_text":"x","color":"#4ade80"}]',  # i3status
            "yes", "yes", "yes",                      # agents alive
            "wallpaper-ok",
            "help-ok",
            "installer-ok",
            'icon-theme: "Faseela";',
        ])
        driver.test_i3_extras(vm)
        self.assertEqual([c["name"] for c in vm.checks], [
            "i3 config validates (/etc/xdg/i3/config)",
            "keyboard layouts us,ara + Alt+Shift toggle",
            "i3status emits colored blocks",
            "polkit agent + blueman + nm-applet alive",
            "Faseela wallpaper wired (xwallpaper)",
            "keybind help EN+AR (Super+F1)",
            "live installer entry present (Super+I)",
            "rofi launcher config (Faseela icons)",
        ])
        self.assertTrue(all(c["ok"] for c in vm.checks), vm.checks)
        self.assertIn("i3-desktop", vm.shots)

    def test_extras_fail_honestly_on_broken_guest(self):
        # Empty guest output: every extra must fail by name, none
        # may skip or pass vacuously.
        vm = FakeVM(run_script=[""] * 20)
        driver.test_i3_extras(vm, agent_wait=0)
        self.assertEqual(len(vm.checks), 8)
        self.assertFalse(any(c["ok"] for c in vm.checks), vm.checks)


class SucklessTests(unittest.TestCase):
    """iso-suckless driver support: LightDM + dwm. Helpers exercised
    against canned guest output; flow wiring asserted on the source,
    as with iso-hyprland."""

    def test_flavors_entry(self):
        self.assertEqual(driver.FLAVORS["iso-suckless"],
                         ("suckless", driver.test_suckless))
        self.assertIn("iso-suckless", sorted(driver.FLAVORS))
        self.assertIsNot(driver.test_suckless, driver.test_x11)

    def test_tablet_for_polkit_clicks(self):
        import inspect
        src = inspect.getsource(driver.main)
        self.assertIn("iso-suckless", driver.TABLET_FLAVORS)
        self.assertIn("tablet=flavor in TABLET_FLAVORS", src)

    def test_check_list_matches_flow(self):
        import inspect
        self.assertEqual(len(driver.SUCKLESS_CHECK_NAMES), 21)
        src = inspect.getsource(driver.test_suckless)
        flat = " ".join(src.split())
        for name in driver.SUCKLESS_CHECK_NAMES:
            if name in ("greeter paints",
                        "greeter login starts a session"):
                # Recorded by greeter_login_x11(), not a literal here.
                self.assertIn("greeter_login_x11(vm)", src)
                continue
            if name == "desktop paints":
                self.assertIn("desktop_paints(vm)", src)
                continue
            if name in ("firefox opens a window",
                        "firefox window responds to input"):
                # Recorded by firefox_x11_check(), not a literal here.
                self.assertIn('firefox_x11_check(vm, "iso-suckless")',
                              src)
                continue
            if name in ("bluetooth service + blueman applet",
                        "printing stack (cups + system-config-printer)"):
                # Recorded by printing_bluetooth_checks(), not a
                # literal here (suckless was proven 19/19, GUI
                # 49731858684, without either gate).
                self.assertIn("printing_bluetooth_checks(vm)", src)
                continue
            self.assertIn(" ".join(name.split())[:40], flat, name)

    def test_firefox_judged_by_window_not_pgrep(self):
        # Regression: iso-suckless GUI 49728317083 failed 17/18 on
        # "firefox opens a window" after the full 600 s wait.
        # test_suckless launched Firefox via launch_x11_app, which
        # probes `pgrep -x firefox` — but the main process comm is
        # `firefox-bin`, so the probe could never match. Every other
        # X11 flavor judges Firefox by its mapped window through
        # firefox_x11_check; suckless must too.
        import inspect
        src = inspect.getsource(driver.test_suckless)
        self.assertIn('firefox_x11_check(vm, "iso-suckless")', src)
        self.assertNotIn('launch_x11_app(vm, "firefox"', src)

    def test_status_check_requires_colour_codes(self):
        vm = FakeVM(run_script=[
            'WM_NAME(STRING) = "^c#2DD4BF^kbd us^d^  cpu 3%"\n'])
        ok, _ = driver.suckless_status_check(vm)
        self.assertTrue(ok)
        # Segments without colour codes = status2d/slstatus config
        # mismatch; must not pass as "coloured".
        vm = FakeVM(run_script=['WM_NAME(STRING) = "kbd us  cpu 3%"\n'])
        ok, _ = driver.suckless_status_check(vm)
        self.assertFalse(ok)

    def test_keyboard_check(self):
        vm = FakeVM(run_script=[
            "rules:      evdev\nlayout:     us,ara\n"
            "options:    grp:alt_shift_toggle\n"])
        ok, _ = driver.suckless_keyboard_check(vm)
        self.assertTrue(ok)
        vm = FakeVM(run_script=["layout:     us\n"])
        ok, _ = driver.suckless_keyboard_check(vm)
        self.assertFalse(ok)

    def test_installer_check(self):
        vm = FakeVM(run_script=["launcher-ok\nentry-ok\n"])
        ok, _ = driver.suckless_installer_check(vm)
        self.assertTrue(ok)
        vm = FakeVM(run_script=["launcher-ok\n"])
        ok, _ = driver.suckless_installer_check(vm)
        self.assertFalse(ok)


class PrintingBluetoothChecksTests(unittest.TestCase):
    """Shared printing/Bluetooth gates for iso-budgie/iso-suckless:
    same names Enlightenment/IceWM record, judged on canned guest
    output. An inactive unit must fail — "inactive" contains
    "active", so a substring test would pass a dead service."""

    GOOD = ["active\nblueman-applet-ok\n/usr/bin/blueman-manager\n",
            "active\n/usr/bin/system-config-printer\n/usr/bin/lpstat\n"]

    def test_both_pass_on_healthy_guest(self):
        vm = FakeVM(run_script=list(self.GOOD))
        driver.printing_bluetooth_checks(vm)
        self.assertEqual([c["name"] for c in vm.checks],
                         ["bluetooth service + blueman applet",
                          "printing stack (cups + system-config-printer)"])
        self.assertTrue(all(c["ok"] for c in vm.checks), vm.checks)

    def test_inactive_units_fail(self):
        vm = FakeVM(run_script=[
            "inactive\nblueman-applet-ok\n/usr/bin/blueman-manager\n",
            "inactive\n/usr/bin/system-config-printer\n/usr/bin/lpstat\n"])
        driver.printing_bluetooth_checks(vm)
        self.assertEqual(len(vm.checks), 2)
        self.assertFalse(any(c["ok"] for c in vm.checks), vm.checks)

    def test_missing_applet_and_tools_fail(self):
        vm = FakeVM(run_script=[
            "active\nblueman-applet-missing\nblueman-manager-missing\n",
            "active\nprinting-tools-missing\n"])
        driver.printing_bluetooth_checks(vm)
        self.assertFalse(any(c["ok"] for c in vm.checks), vm.checks)


class TabletFlavorTests(unittest.TestCase):
    """Regression: iso-awesome GUI runs 49626626048 / 49631052653
    died with "QMP command failed: [Errno 2]" ~25 s into the greeter
    login wait. greeter_login_x11() clicks "Log In" as its first
    retry, but iso-awesome booted without the usb-tablet/QMP socket
    (it was absent from main()'s tablet list, as were iso-xfce,
    iso-mate, iso-openbox and iso-i3 — latent crashes that only
    passed when Enter alone started the session). Every graphical
    flavor must boot with the pointer; only iso-nogui has no
    display to click."""

    def test_every_graphical_flavor_has_tablet(self):
        self.assertEqual(driver.TABLET_FLAVORS,
                         frozenset(driver.FLAVORS) - {"iso-nogui"})
        for flavor in ("iso-awesome", "iso-i3", "iso-openbox",
                       "iso-xfce", "iso-mate"):
            self.assertIn(flavor, driver.TABLET_FLAVORS)
        self.assertNotIn("iso-nogui", driver.TABLET_FLAVORS)

    def test_main_uses_tablet_flavors(self):
        import inspect
        src = inspect.getsource(driver.main)
        self.assertIn("tablet=flavor in TABLET_FLAVORS", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
