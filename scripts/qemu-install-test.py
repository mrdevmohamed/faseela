#!/usr/bin/env python3
"""scripts/qemu-install-test.py — Calamares install test for one Faseela live ISO.

Automates the manual install test (~/iso-test-calamares-install/
FINDINGS.md, 2026-12-07, MATE): boot the live ISO with a virtual
disk attached, run the Calamares installer through its GUI to install
onto the disk, reboot from the disk alone, and verify the installed
system reaches the MATE desktop as the new user — with a verdict
artifact (verdict.md + checks.json + screendumps), like the GUI test.

Usage:
    python3 scripts/qemu-install-test.py --flavor iso-mate \
        --iso iso/faseela-mate-x86_64.iso \
        --disk install-disk.qcow2 --out install-test

Exit code: 0 = PASS, 1 = FAIL (a check failed), 2 = infra failure
(QEMU died, boot never reached login, harness error). The verdict file
is written in all three cases so the failure is diagnosable from the
artifacts.

Environment:
    QEMU_ACCEL   auto|kvm|tcg (default auto — KVM when /dev/kvm is
                 usable, else TCG; same rule as scripts/qemu-boot-test.sh)
    QEMU_MEM     guest RAM in MiB (default 2048; floored at 1280 by
                 the GUI driver — Calamares itself requires 1.5 GiB)
    QEMU_CPUS    guest vCPUs (default 2)
    INSTALL_RUN_ID  CI run id of the ISO build, recorded in the verdict
                 (default: $GITHUB_RUN_ID or "local")
    OVMF_CODE    OVMF firmware image (--firmware uefi only; default:
                 first existing of the usual /usr/share paths)
    OVMF_VARS    OVMF variables TEMPLATE (--firmware uefi only; copied
                 beside the disk, the copy is what QEMU writes)

Design notes — everything here is calibrated on the manual test, not
guessed:
  * Calamares has no non-interactive mode: the driver drives its GUI
    the way the manual test did. The QEMU HMP mouse is dead in this
    setup (proven live: pointer never moves), so clicks go through
    XTEST in the guest (libXtst.so.6 is in the image; the xtest.py
    helper below is the one the manual test proved). Wizard pages are
    advanced with the mnemonics Alt+N (Next) and Alt+I (Install) —
    XTEST button clicks on Next/Install are unreliable (proven live),
    the mnemonics always work. The mnemonics are sent with a 100 ms
    hold: MATE's key repeat is on with a 500 ms delay
    (org.mate.peripherals-keyboard, upstream default), and the old
    500 ms hold sat exactly on that boundary — on run 48110295034
    one extra Alt+N fired and the wizard overshot Location to
    Keyboard, so the Location wait timed out on a page already left.
    QEMU `sendkey` names are lowercase
    (`down`/`spc`, not `Down`/`space`).
  * The current wizard page is read from the sidebar highlight, not
    from OCR and not from the window title (which never changes):
    the active step's sidebar row is gold (#EBC156) on lapis
    (#0F196C). The driver scans the sidebar band of two screendumps
    5 s apart and trusts the step only when both agree (screendumps
    go stale — proven byte-identical frames ~20 min apart on the
    MATE live investigation). The window rect comes from xwin.py in
    ROOT coordinates (XTranslateCoordinates — XGetWindowAttributes
    reports the reparented client at its offset inside the marco
    frame, which put the old single-column sample on the desktop:
    install-test run 47960479838). The row grid is read off the
    frame itself — the white label rows plus the gold bar make the
    eight slots — with measured fractions (first 0.19, step 0.075
    of the client rect) only as a fallback when the labels cannot
    be read, so the mapping follows the window's real size.
  * Click targets are read off the live frame, not calibrated on
    one window: the "Erase disk" radio ring and the Users name field
    are located in the Partitions / Users screenshots (the ring
    detector and the field detector below), because the wizard pages
    reflow with the window height — a 1024x520 CI window puts the
    radio at relative (0.201, 0.137) and the name field at (0.296,
    0.096), while the manual test's 1024x570 window put them at
    (0.202, 0.386) and (0.295, 0.158). Fractions calibrated on the
    manual window missed on the CI window: run 47971447884 clicked
    (335,367) at empty space and no partitioning choice was ever
    registered ("No partitioning choice has been made yet"). The
    measured CI fractions survive only as fallbacks, used when the
    frame cannot be read, and the log says which path was taken.
  * The "After:" plan is read off the live frame, not OCR: the plan
    bar is a long segmented bar in the lower content area (a run of
    plan-segment pixels — red and/or orange, see _is_plan_segment —
    of at least half the window width on >= 10 consecutive rows),
    so its presence IS the plan — before a mode is chosen the page
    holds no such run at all. BIOS renders one red segment; UEFI
    renders a small red EFI segment beside a large orange root
    segment (runs 49093621618/49095090077: red run 31 px, orange
    722 px, contiguous 755 px — a red-only detector missed the
    rendered plan twice). The old check gated on tesseract
    returning the literal "After:" and missed it on run 47985126246
    although the bar was rendered, the radio was clicked, and the
    log recorded the Erase choice. The "Current:" bar is not read:
    it exists both before and after a choice (it only moves up when
    the plan appears). The Summary check keeps its OCR read of the
    page but falls back to the Calamares log (InstallChoice
    Config::Erase) when OCR does not show it; OCR reading nothing
    stays inconclusive, as before. The remaining OCR uses are
    failure detectors, not gates (Welcome "does not satisfy" and
    install-poll "Installation Failed" only fail the run when the
    text IS found, and the log check runs first in the install poll).
  * The Users form is filled by Tab navigation (proven reliable once
    focus is in the form): the name field gets one XTEST click, then
    a 15 s wait before typing — XTEST clicks race the serial proxy,
    so typing too soon lands before the click (proven live: the form
    got garbled "testutesfaseelatesttest"). No checkbox is touched:
    users.conf has doReusePassword: true (same-password box checked
    by default) and doAutologin: false (unchecked by default).
  * The install is watched through Calamares' own debug log
    (/tmp/calamares-ci.log, `calamares -d` redirected there):
    failure strings fail fast with the exact log lines. Success is
    the sidebar reaching Finish with no failure signal — the
    disk-boot phase is the independent gate, so a misread finish
    still fails loudly there (no kernel / no user / no desktop).
  * Calamares is launched with FASEELA_QEMU_BOOT_TEST=1: the
    installed grub.cfg only gets a serial console (console=ttyS0)
    when finalize.sh sees that variable, and the disk-boot phase
    waits for the serial login prompt — without it the installed
    kernel boots with no serial console, systemd never spawns
    serial-getty@ttyS0, and wait_login times out after 300 s on a
    system that booted fine (run 48120558407). Test-only by design
    (the finalize.sh/install.sh guard) and never written to
    ordinary installations.
  * The disk phase logs in on the serial console as the installed
    user (`test` / `test`), not as `live`: the shared wait_login()
    defaults to the passwordless live session, and the installed
    system has no `live` user (#338 removed it) — on run
    48130405799 it typed `live` at the installed prompt, agetty
    asked for a password the driver never sent and timed out after
    60 s, and the shell-prompt wait expired on a system that had
    booted fine. disk_login() pins the installed credentials.
  * The disk is virtio-blk, not IDE: the manual test hit an
    unaligned-write rejection on the QEMU 8.2.2 IDE (`-hda`) device
    model (F7 — ext4 remounted the target read-only mid-copy);
    the CLI installed-boot test already uses virtio-blk in CI.
  * Firmware: BIOS (SeaBIOS) by default, `--firmware uefi` boots
    OVMF (pflash CODE read-only + a writable VARS copy beside the
    disk, shared by the live and installed phases so NVRAM persists
    across the reboot like real hardware; OVMF_CODE / OVMF_VARS env
    overrides, else the same candidate paths as the CLI
    installed-boot test, which already covers EFI for the
    faseela-install path). The hybrid ISO boots under OVMF via its
    UEFI El Torito image; Calamares' finalize step detects
    /sys/firmware/efi and installs removable GRUB
    (--target=x86_64-efi --removable --no-nvram) on the ESP it
    mounts at /boot/efi, so the installed phase proves the fallback
    EFI/BOOT/BOOTX64.EFI path with no NVRAM entry. UEFI adds three
    checks: live session booted via UEFI, installed system booted
    via UEFI, ESP mounted with the removable GRUB binary.
  * The installed-system keyboard layout is recorded, not gated:
    until faseela-repo PR #326 lands, the installer writes
    00-keyboard.conf (US only), which wins over the session's
    00-faseela-keyboard.conf — the known F8. Gating on `us,ara`
    would fail every run until #326 merges, so the check passes
    with the layout in its detail.
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

# Reuse the GUI-test driver (VM, checks, verdict shape, screensaver
# control, X-probe install) instead of reinventing it — the same
# import trick tests/test-qemu-gui-test.py uses.
_GUI_PATH = Path(__file__).resolve().parent / "qemu-gui-test.py"
_SPEC = importlib.util.spec_from_file_location("qemu_gui_test", _GUI_PATH)
assert _SPEC and _SPEC.loader
_gui = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_gui)

VM = _gui.VM
GuiTestError = _gui.GuiTestError
log = _gui.log
strip_ansi = _gui.strip_ansi
is_painted = _gui.is_painted
is_solid_black = _gui.is_solid_black
wait_login = _gui.wait_login
failed_units = _gui.failed_units
audio_check = _gui.audio_check
network_check = _gui.network_check
theme_check = _gui.theme_check
session_procs_alive = _gui.session_procs_alive
greeter_login_x11 = _gui.greeter_login_x11
desktop_paints = _gui.desktop_paints
test_mate_extras = _gui.test_mate_extras
GUEST_ENV = _gui.GUEST_ENV

# --------------------------------------------------------------------------
# Tunables (seconds). KVM on the runners is fast; the timeouts below
# still leave margin for a slow runner. The workflow job timeout is
# 240 min; the driver deadline is ~150 min.
# --------------------------------------------------------------------------
WIZARD_WAIT = 180          # one wizard page transition
# QEMU sendkey hold for the wizard mnemonics Alt+N / Alt+I: MATE's
# key repeat is on with a 500 ms delay (org.mate.peripherals-keyboard,
# upstream default), so the old 500 ms hold sat exactly on the repeat
# boundary — on run 48110295034 one extra Alt+N fired and the wizard
# overshot Location to Keyboard before the Location wait ever saw
# Location. 100 ms is QEMU's own default hold (what type_text already
# uses, proven under KVM and TCG) and sits 5x below the delay, so no
# repeat can fire. Enter/Tab keeps its old hold: an Enter repeat on
# the confirm dialog / Install page is harmless, and Tab is 300 ms.
_MNEMONIC_HOLD_MS = 100
INSTALL_TIMEOUT = 2700     # 45 min: rsync copy of ~5 GB under KVM
GLOBAL_DEADLINE = 9_000    # ~150 min from driver start
POWER_MANAGER_WAIT = 150   # mate-power-manager must outlive ~40 s

# OVMF lookup, same candidates as scripts/qemu-installed-boot-test.py
# (the ovmf package on the CI runner ships the _4M pair; the plain
# pair is the older layout).
OVMF_CODE_CANDIDATES = (
    "/usr/share/OVMF/OVMF_CODE_4M.fd",
    "/usr/share/OVMF/OVMF_CODE.fd",
    "/usr/share/edk2/ovmf/OVMF_CODE.fd",
    "/usr/share/qemu/OVMF_CODE.fd",
)
OVMF_VARS_CANDIDATES = (
    "/usr/share/OVMF/OVMF_VARS_4M.fd",
    "/usr/share/OVMF/OVMF_VARS.fd",
    "/usr/share/edk2/ovmf/OVMF_VARS.fd",
    "/usr/share/qemu/OVMF_VARS.fd",
)


def resolve_ovmf(env: dict, exists=Path.is_file) -> tuple[Path, Path]:
    """(OVMF_CODE, OVMF_VARS template) for --firmware uefi.

    Env override wins and must exist (a typo must fail loudly, not
    silently fall back to a different firmware); otherwise the first
    existing candidate. Raises GuiTestError naming what to install."""
    def pick(var: str, candidates: tuple) -> Path:
        explicit = env.get(var)
        if explicit:
            if not exists(Path(explicit)):
                raise GuiTestError(f"{var} does not exist: {explicit}")
            return Path(explicit)
        for item in candidates:
            if exists(Path(item)):
                return Path(item)
        raise GuiTestError(
            f"UEFI test needs OVMF firmware ({var}); install the ovmf "
            f"package or set {var}")
    return (pick("OVMF_CODE", OVMF_CODE_CANDIDATES),
            pick("OVMF_VARS", OVMF_VARS_CANDIDATES))


def prepare_ovmf_vars(template: Path, disk: Path) -> Path:
    """Fresh writable VARS copy beside the disk (outside the artifact
    dir, like the disk itself). Recreated every run so a stale NVRAM
    from an earlier run cannot mask a broken install; the SAME copy
    is then shared by the live and installed phases."""
    vars_copy = disk.parent / f"{disk.stem}-ovmf-vars.fd"
    shutil.copyfile(template, vars_copy)
    return vars_copy


def uefi_booted_check(vm: VM, name: str) -> None:
    """The guest really booted via UEFI (not a SeaBIOS fallback):
    /sys/firmware/efi only exists on an EFI boot."""
    rc, out = vm.run(
        "test -d /sys/firmware/efi && echo efi-yes || echo efi-no; "
        "cat /sys/firmware/efi/fw_platform_size 2>/dev/null",
        timeout=60)
    vm.check(name, "efi-yes" in out,
             out.replace("\n", " ")[:200])


INSTALL_USER = "test"
INSTALL_PASS = "test"
INSTALL_NAME = "Test User"
INSTALL_HOSTNAME = "faseela"

# Calamares window title (window class is not needed — the title is
# unique on the desktop).
CALAMARES_TITLE = "Faseela Installer"
# Sidebar steps, in order (settings.conf show sequence + finished).
WIZARD_STEPS = ("Welcome", "Location", "Keyboard", "Partitions",
                "Users", "Summary", "Install", "Finish")
# Sidebar highlight geometry. The window rect xwin.py reports is in
# ROOT coordinates (see XWIN_SOURCE); the sidebar is the left ~19%
# of the client (content starts at ~0.19). The detector scans that
# band for the gold bar and reads the row grid off the frame's own
# white label rows, so it no longer assumes one window size: the
# manual test's window was 1024x570 with rows at 0.175 + 0.105*i,
# the failing run 47960479838's was 1024x520 with rows at 0.19 +
# 0.075*i, and a single-column sample at the old fractions saw
# nothing on the latter (column x=113, left of the window). The
# fallback fractions below are the measured 520-tall values, used
# only when the frame's own labels cannot be read.
_SIDEBAR_X0_FRAC = 0.02
_SIDEBAR_X1_FRAC = 0.18
_SIDEBAR_GOLD_FRAC = 0.5
_SIDEBAR_LABEL_WHITE_FRAC = 0.015
_SIDEBAR_FIRST_ROW_FRAC = 0.19
_SIDEBAR_ROW_STEP_FRAC = 0.075
# Radio strip, as fractions of the window rect: the radios sit just
# right of the sidebar (content starts ~0.19) and left of their
# icons (~0.23); the strip starts below the storage-device row
# (~0.10) and ends above the "Current:" bar (~0.75). Measured on
# the real 1024x520 CI window (run 47971447884) and the manual
# 1024x570 window; the strip is wide enough to hold both.
_RADIO_STRIP_X0_FRAC = 0.19
_RADIO_STRIP_X1_FRAC = 0.21
_RADIO_STRIP_Y0_FRAC = 0.10
_RADIO_STRIP_Y1_FRAC = 0.75
# Click-target FALLBACK fractions, measured on the real 1024x520 CI
# window (run 47971447884's step-partitions-b.ppm: Erase radio
# centre (334,237) of a 1024x520 window at (129,167); Users name
# field centre (432,221) of a 1024x520 window at (129,171) in the
# manual test's shot-a3-4.ppm). Used only when the live frame
# cannot be read — the detectors below are primary, because the
# same radio measured (0.202, 0.386) on the manual 1024x570 window.
_ERASE_RADIO_FRAC = (0.201, 0.137)
_USERS_NAME_FRAC = (0.296, 0.096)
# "After:" plan bar, as fractions of the window rect: on the real
# 1024x520 CI window (run 47985126246's erase-check.ppm, BIOS) the
# bar spans 0.247..0.987 of the window width and 0.737..0.792 of
# its height, solid red (192,57,43) with a highlight to
# ~(207,105,95), 30 rows tall. UEFI (runs 49093621618 and
# 49095090077, same window) splits it: a 31 px red EFI segment
# (512 MiB of 12 GiB) beside a 722 px orange (243,156,31) Faseela
# segment, contiguous over 755 px on >= 19 rows. The scan starts
# below the radios (0.55) and requires a plan-segment run (red or
# orange, _is_plan_segment) of at least half the window width on
# >= 10 consecutive rows. Before a mode is chosen the page holds
# no such run at all (step-partitions-b.ppm: longest 1 px); the
# small red/orange texts and label swatches never exceed a 19 px
# run, so the threshold has an order of magnitude of margin on
# both sides.
_PLAN_BAR_X0_FRAC = 0.19
_PLAN_BAR_Y0_FRAC = 0.55
_PLAN_BAR_MIN_WIDTH_FRAC = 0.5
_PLAN_BAR_MIN_ROWS = 10
# "Continue with Installation?" confirmation dialog, as fractions
# of the window rect: on the real 1024x520 CI window (run
# 47996620026's step-install-b.ppm) Alt+I opens the dialog and the
# sidebar stays on Summary, so waiting for the Install highlight
# first times out after 180 s and the confirm is never reached.
# The dialog's title bar is a dark (46,46,46) band at 0.375..0.421
# of the window height, 25 rows tall, holding 250..507 near-black
# pixels per content row (the white title text dips the count
# mid-bar but never below 250); the same band on the dialog-free
# Summary frame holds at most 64 (plain text rows). The scan band
# 0.30..0.55 stops above the "Current:" bar (0.59), which is
# equally dark and would otherwise read as a title bar.
_CONFIRM_SCAN_Y0_FRAC = 0.30
_CONFIRM_SCAN_Y1_FRAC = 0.55
_CONFIRM_DARK_FRAC = 0.15    # of window width, per row
_CONFIRM_MIN_ROWS = 10
# Confirmation-dialog polls after Alt+I: the dialog appears within
# seconds of the mnemonic; six polls at 5 s leave margin for a
# slow runner without letting a missing dialog stall the walk
# (the Install wait below is the 180 s one).
_CONFIRM_POLLS = 6
_CONFIRM_POLL_SLEEP = 5

# Failure strings in the Calamares debug log (all proven live in the
# manual test: F6 unpackfs do_count, P1 finalize no-kernel, F7 rsync).
INSTALL_FAILURE_RES = (
    re.compile(r"Installation failed", re.I),
    re.compile(r"Failed to unpack", re.I),
    re.compile(r"do_count failed", re.I),
    re.compile(r"no kernel in /boot", re.I),
    re.compile(r"External command finished with errors", re.I),
    re.compile(r"rsync failed", re.I),
    re.compile(r"CalledProcessError", re.I),
)


# --------------------------------------------------------------------------
# Guest-side helpers (shipped as base64, chunked — a single echo longer
# than the tty input buffer (~4 KB) gets truncated; proven live by the
# xprobe install in the GUI driver).
# --------------------------------------------------------------------------
XWIN_SOURCE = '''#!/usr/bin/env python3
"""xwin.py — list mapped toplevel windows with geometry (guest side).

Recursive XQueryTree walk, same as the GUI driver's xprobe.py and the
manual test's xprobe2.py: marco reparents mapped windows into frames,
so only a recursive walk sees the toplevel. Prints one line per
mapped window: WIN 0x<xid> <w>x<h>+<x>+<y> map=<n> '<name>'.

Positions are ROOT coordinates: XGetWindowAttributes reports x/y
relative to the window's PARENT, and the reparented client sits at
(11,35) inside its marco frame — sampling or clicking at that
position lands on the desktop, not the window (install-test run
47960479838: the driver sampled column x=113 and saw no gold while
the Welcome highlight sat at x=129..318). XTranslateCoordinates
translates the client's origin to root coordinates, so the printed
rect is the one screendumps and XTEST clicks use.
"""
import ctypes
X = ctypes.CDLL("libX11.so.6")
VP = ctypes.c_void_p; UL = ctypes.c_ulong; I = ctypes.c_int
X.XOpenDisplay.restype = VP; X.XOpenDisplay.argtypes = [ctypes.c_char_p]
X.XDefaultRootWindow.restype = UL; X.XDefaultRootWindow.argtypes = [VP]
X.XQueryTree.restype = I
X.XQueryTree.argtypes = [VP, UL, ctypes.POINTER(UL), ctypes.POINTER(UL),
                         ctypes.POINTER(VP), ctypes.POINTER(ctypes.c_uint)]
X.XGetWindowAttributes.restype = I
class Attr(ctypes.Structure):
    _fields_ = [("x", I), ("y", I), ("width", I), ("height", I),
                ("border_width", I), ("depth", I), ("visual", VP),
                ("root", UL), ("class", I), ("bit_gravity", I),
                ("win_gravity", I), ("backing_store", I),
                ("backing_planes", UL), ("backing_pixel", UL),
                ("save_under", I), ("colormap", UL),
                ("map_installed", I), ("map_state", I),
                ("all_event_masks", ctypes.c_long),
                ("your_event_mask", ctypes.c_long),
                ("do_not_propagate_mask", ctypes.c_long),
                ("override_redirect", I), ("screen", VP)]
X.XGetWindowAttributes.argtypes = [VP, UL, ctypes.POINTER(Attr)]
X.XTranslateCoordinates.restype = I
X.XTranslateCoordinates.argtypes = [VP, UL, UL, I, I,
                                    ctypes.POINTER(I), ctypes.POINTER(I),
                                    ctypes.POINTER(UL)]
X.XFetchName.restype = I
X.XFetchName.argtypes = [VP, UL, ctypes.POINTER(ctypes.c_char_p)]
X.XFree.restype = I; X.XFree.argtypes = [VP]
d = X.XOpenDisplay(None)
if not d:
    print("NODISPLAY")
    raise SystemExit(2)
root = X.XDefaultRootWindow(d)
def show(w, depth):
    a = Attr()
    if X.XGetWindowAttributes(d, w, ctypes.byref(a)) and a.map_state == 2:
        name = ctypes.c_char_p()
        X.XFetchName(d, w, ctypes.byref(name))
        # Root coordinates of the window's origin: attributes x/y
        # are parent-relative (the reparented client reports its
        # offset inside the marco frame). Fall back to them only if
        # the translation fails.
        rx, ry, child = I(), I(), UL()
        if X.XTranslateCoordinates(d, w, root, 0, 0,
                                   ctypes.byref(rx), ctypes.byref(ry),
                                   ctypes.byref(child)):
            x, y = rx.value, ry.value
        else:
            x, y = a.x, a.y
        print("WIN 0x%x %dx%d+%d+%d map=%d '%s'" % (
            w, a.width, a.height, x, y, a.map_state,
            name.value.decode(errors="replace") if name.value else ""))
    r, p, kids, n = UL(), UL(), VP(), ctypes.c_uint()
    if X.XQueryTree(d, w, ctypes.byref(r), ctypes.byref(p),
                    ctypes.byref(kids), ctypes.byref(n)):
        arr = ctypes.cast(kids, ctypes.POINTER(UL))
        for i in range(n.value):
            show(arr[i], depth + 1)
        if kids:
            X.XFree(kids)
show(root, 0)
'''

XTEST_SOURCE = '''#!/usr/bin/env python3
"""xtest.py — XTEST click (guest side). The manual Calamares test's
helper, verbatim: QEMU HMP mouse_move never reaches the guest, XTEST
does. Usage: xtest.py <x> <y> [clicks]. Prints the pointer position
after the click, so the driver can prove the click landed."""
import ctypes, sys, time
X = ctypes.CDLL("libX11.so.6")
T = ctypes.CDLL("libXtst.so.6")
VP = ctypes.c_void_p; UL = ctypes.c_ulong; I = ctypes.c_int
X.XOpenDisplay.restype = VP; X.XOpenDisplay.argtypes = [ctypes.c_char_p]
X.XSync.restype = I; X.XSync.argtypes = [VP, I]
X.XQueryPointer.restype = I
X.XQueryPointer.argtypes = [VP, UL, ctypes.POINTER(UL), ctypes.POINTER(UL),
                            ctypes.POINTER(I), ctypes.POINTER(I),
                            ctypes.POINTER(I), ctypes.POINTER(I),
                            ctypes.POINTER(UL)]
X.XDefaultRootWindow.restype = UL; X.XDefaultRootWindow.argtypes = [VP]
T.XTestFakeMotionEvent.restype = I
T.XTestFakeMotionEvent.argtypes = [VP, I, I, I, UL]
T.XTestFakeButtonEvent.restype = I
T.XTestFakeButtonEvent.argtypes = [VP, ctypes.c_uint, I, UL]
d = X.XOpenDisplay(None)
root = X.XDefaultRootWindow(d)
x, y = int(sys.argv[1]), int(sys.argv[2])
clicks = int(sys.argv[3]) if len(sys.argv) > 3 else 1
T.XTestFakeMotionEvent(d, -1, x, y, 0)
X.XSync(d, 0)
time.sleep(0.3)
for _ in range(clicks):
    T.XTestFakeButtonEvent(d, 1, 1, 0)
    X.XSync(d, 0)
    time.sleep(0.2)
    T.XTestFakeButtonEvent(d, 1, 0, 0)
    X.XSync(d, 0)
    time.sleep(0.3)
r, c, rx, ry, wx, wy, m = UL(), UL(), I(), I(), I(), I(), UL()
X.XQueryPointer(d, root, ctypes.byref(r), ctypes.byref(c),
                ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(wx),
                ctypes.byref(wy), ctypes.byref(m))
print("xtest click %d,%d x%d -> pointer root=%d,%d"
      % (x, y, clicks, rx.value, ry.value))
'''


def _install_guest_script(vm: VM, source: str, name: str) -> None:
    """Ship a guest-side helper the chunked-base64 way (see
    _install_xprobe in the GUI driver)."""
    b64 = base64.b64encode(source.encode()).decode()
    chunks = [b64[i:i + 1000] for i in range(0, len(b64), 1000)]
    vm.run(f"echo '{chunks[0]}' > /tmp/{name}.b64", timeout=60)
    for chunk in chunks[1:]:
        vm.run(f"echo '{chunk}' >> /tmp/{name}.b64", timeout=60)
    rc, out = vm.run(
        f"base64 -d /tmp/{name}.b64 > /tmp/{name}.py && "
        f"python3 -m py_compile /tmp/{name}.py && echo {name}-ok",
        timeout=60)
    if f"{name}-ok" not in out:
        raise GuiTestError(f"{name} install failed: {out[:200]}")


def _parse_win_line(line: str) -> dict | None:
    m = re.match(r"WIN 0x([0-9a-f]+) (\d+)x(\d+)\+(-?\d+)\+(-?\d+) "
                 r"map=(\d+) '(.*)'$", line.strip())
    if not m:
        return None
    xid, w, h, x, y, map_state, name = m.groups()
    return {"xid": xid, "w": int(w), "h": int(h), "x": int(x),
            "y": int(y), "map": int(map_state), "name": name}


def calamares_window(vm: VM) -> dict | None:
    """The mapped Calamares toplevel (largest by area), or None.
    The rect is in root coordinates (xwin.py translates), and is
    the client rect when the marco frame itself carries no name —
    the sidebar detector reads its row grid off the frame, so it
    works with either the frame or the client rect."""
    rc, out = vm.run(GUEST_ENV + "python3 /tmp/xwin.py 2>&1", timeout=60)
    best: dict | None = None
    for line in out.splitlines():
        win = _parse_win_line(line)
        if win is None or CALAMARES_TITLE not in win["name"]:
            continue
        if best is None or win["w"] * win["h"] > best["w"] * best["h"]:
            best = win
    return best


def xtest_click(vm: VM, x: int, y: int) -> str:
    """One XTEST click at absolute (x, y); returns the helper's
    pointer report so the caller can prove the click landed."""
    rc, out = vm.run(
        GUEST_ENV + f"python3 /tmp/xtest.py {x} {y} 1 2>&1", timeout=60)
    return out.strip()


def _read_ppm(path: Path) -> tuple[int, int, bytes] | None:
    """Parse a P6 PPM screendump once (same header parsing as
    analyze_ppm in the GUI driver). Returns (width, height, pixel
    data) — callers sample pixels from the returned buffer instead
    of re-reading the ~3 MB file per pixel."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    tokens: list[bytes] = []
    i = 0
    while len(tokens) < 4:
        while i < len(raw) and raw[i:i + 1].isspace():
            i += 1
        if raw[i:i + 1] == b"#":
            while i < len(raw) and raw[i:i + 1] != b"\n":
                i += 1
            continue
        j = i
        while j < len(raw) and not raw[j:j + 1].isspace():
            j += 1
        tokens.append(raw[i:j])
        i = j
    try:
        width, height = int(tokens[1]), int(tokens[2])
    except (IndexError, ValueError):
        return None
    return width, height, raw[i + 1:]


def _ppm_pixel(ppm: tuple[int, int, bytes] | None, x: int,
               y: int) -> tuple[int, int, int] | None:
    """One RGB pixel of a parsed PPM (see _read_ppm)."""
    if ppm is None:
        return None
    width, height, data = ppm
    if not (0 <= x < width and 0 <= y < height):
        return None
    off = (y * width + x) * 3
    if off + 2 >= len(data):
        return None
    return data[off], data[off + 1], data[off + 2]


def _is_gold(px: tuple[int, int, int] | None) -> bool:
    """Gold sidebar highlight (#EBC156) vs lapis (#0F196C) vs white
    label text: gold is bright red+green with low blue; white fails
    on blue, lapis fails on red."""
    if px is None:
        return False
    r, g, b = px
    return r > 180 and g > 150 and b < 160


def _is_white(px: tuple[int, int, int] | None) -> bool:
    """White label text on lapis (the inactive sidebar rows)."""
    if px is None:
        return False
    r, g, b = px
    return r > 200 and g > 200 and b > 200


def _is_pure_white(px: tuple[int, int, int] | None) -> bool:
    """Exactly (255,255,255) — the Users text fields. Distinct from
    _is_white above: the page background is (239,239,239), which
    passes >200 but is not a field."""
    return px is not None and px[0] == 255 and px[1] == 255 and px[2] == 255


def _is_lapis(px: tuple[int, int, int] | None) -> bool:
    """Sidebar blue (#0F196C): excluded from "ring dark" below — the
    sidebar's right edge sits inside the radio strip on some boots
    (x=323 in the manual frame) and would otherwise flood it."""
    return px is not None and px[0] < 50 and px[1] < 70 and 80 < px[2] < 140


def _is_ring_dark(px: tuple[int, int, int] | None) -> bool:
    """A radio circle's outline pixel: medium gray (#A7A7A7) on the
    page's light background (#EFEFEF). Not the sidebar lapis, and
    not the page background itself."""
    return px is not None and max(px) < 205 and not _is_lapis(px)


def _radio_rings(ppm: tuple[int, int, bytes],
                 win: dict) -> list[tuple[int, int]]:
    """Radio-button rings on the Partitions page: row-groups of
    ring-dark pixels in the radio column strip, filtered to circle
    outlines. Returns the ring centres top to bottom. A group is a
    ring when it is 10-18 px tall and wide, holds >= 20 dark pixels,
    has a non-dark centre (hollow — a selected ring's filled centre
    dot also fails this, so a solid blob is rejected), and its top
    and bottom dark runs are short (<= 9 px — the arc of a circle;
    the "Encrypt system" checkbox's top edge is a 14 px straight
    run). Partitions-page-specific by design: the strip there holds
    only the radios (their icons sit right of the strip)."""
    x0 = win["x"] + int(_RADIO_STRIP_X0_FRAC * win["w"])
    x1 = win["x"] + int(_RADIO_STRIP_X1_FRAC * win["w"])
    y0 = win["y"] + int(_RADIO_STRIP_Y0_FRAC * win["h"])
    y1 = win["y"] + int(_RADIO_STRIP_Y1_FRAC * win["h"])
    groups: list[tuple[int, int]] = []
    cur: list[int] | None = None
    for y in range(y0, y1 + 1):
        has = any(_is_ring_dark(_ppm_pixel(ppm, x, y))
                  for x in range(x0, x1 + 1))
        if has:
            if cur is None:
                cur = [y, y]
            elif y - cur[1] <= 2:
                cur[1] = y
            else:
                groups.append((cur[0], cur[1]))
                cur = [y, y]
        elif cur is not None and y - cur[1] > 2:
            groups.append((cur[0], cur[1]))
            cur = None
    if cur is not None:
        groups.append((cur[0], cur[1]))
    rings: list[tuple[int, int]] = []
    for a, b in groups:
        if not 10 <= b - a + 1 <= 18:
            continue
        xs = [x for y in range(a, b + 1) for x in range(x0, x1 + 1)
              if _is_ring_dark(_ppm_pixel(ppm, x, y))]
        if len(xs) < 20:
            continue
        if max(xs) - min(xs) < 10 or max(xs) - min(xs) > 18:
            continue
        # Bbox centre, not the mean of the dark pixels: the left arc
        # is thicker than the right on the manual frame, which pulls
        # the mean a pixel off the ring's true centre.
        cx = (min(xs) + max(xs)) // 2
        cy = (a + b) // 2
        if _is_ring_dark(_ppm_pixel(ppm, cx, cy)):
            continue  # solid blob, not a hollow ring
        top_run = max(
            (len(list(g)) for k, g in itertools.groupby(
                [_is_ring_dark(_ppm_pixel(ppm, x, a))
                 for x in range(x0, x1 + 1)]) if k),
            default=0)
        bot_run = max(
            (len(list(g)) for k, g in itertools.groupby(
                [_is_ring_dark(_ppm_pixel(ppm, x, b))
                 for x in range(x0, x1 + 1)]) if k),
            default=0)
        if top_run > 9 or bot_run > 9:
            continue  # straight edge (checkbox), not a circle arc
        rings.append((cx, cy))
    return sorted(rings, key=lambda p: p[1])


def _find_erase_radio(ppm: tuple[int, int, bytes] | None,
                      win: dict) -> tuple[int, int] | None:
    """The "Erase disk" radio centre on the Partitions page, or None
    when the frame cannot be read. The CI disk is always a fresh
    unpartitioned 12G qcow2 (the driver creates it), so the page
    shows exactly two choices — Erase on top, Replace below — and
    the topmost ring is Erase. No OCR label matching: the 3-choice
    page (a pre-partitioned disk) never occurs in CI, and the
    existing Summary check ("Erase disk" in the summary) would catch
    a wrong choice loudly."""
    if ppm is None:
        return None
    rings = _radio_rings(ppm, win)
    return rings[0] if rings else None


def _is_plan_segment(px: tuple[int, int, int] | None) -> bool:
    """A pixel of an "After:" plan-bar segment. Calamares colours
    each to-be-created partition separately: BIOS shows one red
    segment, solid (192,57,43) with a highlight to ~(207,105,95);
    UEFI shows that red for the 512 MiB EFI partition beside an
    orange (243,156,31, gradient to ~(246,178,81)) Faseela root
    segment (measured on runs 49093621618/49095090077). Either
    colour counts, so the segments read as one contiguous run.
    Both predicates separate from the page (#EFEFEF), the dark-gray
    "Current:" bar, and the gold sidebar highlight (#EBC156:
    g=193 and b=86 fail the orange g<190 / r-g>50 bounds); the
    scan band also starts right of the sidebar and below the
    yellow warning icon."""
    if px is None:
        return False
    r, g, b = px
    red = r > 120 and g < 110 and b < 110 and r - g > 60 and r - b > 60
    orange = r > 200 and 90 < g < 190 and b < 90 and r - g > 50 \
        and g - b > 50
    return red or orange


def _is_title_dark(px: tuple[int, int, int] | None) -> bool:
    """A near-black pixel of the confirmation dialog's title bar
    ((46,46,46) on the real frame). Only the title bar and text
    glyphs pass: the page background (#EFEFEF) and the section
    boxes are far brighter, and the lapis sidebar fails on blue."""
    if px is None:
        return False
    r, g, b = px
    return r < 70 and g < 70 and b < 70


def _dark_pixel_span(ppm: tuple[int, int, bytes], y: int,
                     x0: int, x1: int) -> tuple[int, int, int]:
    """(first, last, count) of near-black pixels on row y between
    x0 and x1 — (0, 0, 0) when the row holds none. A count, not a
    longest run: the title bar's white title text splits its dark
    rows into short runs while the count stays high."""
    first = last = count = 0
    for x in range(x0, x1 + 1):
        if _is_title_dark(_ppm_pixel(ppm, x, y)):
            if count == 0:
                first = x
            last = x
            count += 1
    return first, last, count


def _longest_plan_run(ppm: tuple[int, int, bytes], y: int,
                     x0: int, x1: int) -> tuple[int, int]:
    """The longest run of plan-segment pixels on row y between x0
    and x1, as (start, length) — (0, 0) when the row holds none."""
    best_start = best_len = 0
    cur_start: int | None = None
    cur_len = 0
    for x in range(x0, x1 + 1):
        if _is_plan_segment(_ppm_pixel(ppm, x, y)):
            if cur_start is None:
                cur_start, cur_len = x, 1
            else:
                cur_len += 1
        else:
            if cur_len > best_len:
                best_start, best_len = cur_start, cur_len
            cur_start, cur_len = None, 0
    if cur_len > best_len:
        best_start, best_len = cur_start, cur_len
    return best_start, best_len


def _after_plan_bar(ppm: tuple[int, int, bytes] | None,
                    win: dict) -> tuple[int, int, int, int] | None:
    """The segmented "After:" plan bar on the Partitions page as
    (x0, x1, y0, y1), or None when no plan is shown. The bar
    appears only once a partitioning mode is chosen, so a long
    plan-segment bar in the lower content area IS the plan — no OCR label
    matching: tesseract never returned the literal "After:" for the
    rendered frame on run 47985126246 although the bar was visible,
    the radio was clicked, and the log recorded the Erase choice.
    The "Current:" bar is not read: it exists both before and after
    a choice (it only moves up when the plan appears), so it cannot
    tell plan from no-plan."""
    if ppm is None:
        return None
    x0 = win["x"] + int(_PLAN_BAR_X0_FRAC * win["w"])
    x1 = win["x"] + win["w"] - 1
    y0 = win["y"] + int(_PLAN_BAR_Y0_FRAC * win["h"])
    y1 = win["y"] + win["h"] - 1
    min_len = int(_PLAN_BAR_MIN_WIDTH_FRAC * win["w"])
    # Longest run of consecutive rows that each hold a long
    # plan-segment run.
    band: list[int] | None = None
    cur: list[int] | None = None
    for y in range(y0, y1 + 1):
        start, length = _longest_plan_run(ppm, y, x0, x1)
        if length >= min_len:
            if cur is None:
                cur = [y, y, start, start + length - 1]
            else:
                cur[1] = y
                cur[2] = min(cur[2], start)
                cur[3] = max(cur[3], start + length - 1)
        else:
            if cur is not None and (band is None or
                                    cur[1] - cur[0] > band[1] - band[0]):
                band = cur
            cur = None
    if cur is not None and (band is None or
                            cur[1] - cur[0] > band[1] - band[0]):
        band = cur
    if band is None or band[1] - band[0] + 1 < _PLAN_BAR_MIN_ROWS:
        return None
    return (band[2], band[3], band[0], band[1])


def _confirm_dialog(ppm: tuple[int, int, bytes] | None,
                    win: dict) -> tuple[int, int, int, int] | None:
    """The "Continue with Installation?" dialog's title bar as
    (x0, x1, y0, y1), or None when no dialog is shown. A long dark
    band in the upper content area IS the dialog — no OCR label
    matching: the same tesseract weakness that missed the rendered
    "After:" text on run 47985126246 applies to the dialog's title.
    The "Current:" bar is not read: it is equally dark, but it
    sits below the scan band (0.59), so it cannot read as a title
    bar."""
    if ppm is None:
        return None
    x0 = win["x"] + int(_PLAN_BAR_X0_FRAC * win["w"])
    x1 = win["x"] + win["w"] - 1
    y0 = win["y"] + int(_CONFIRM_SCAN_Y0_FRAC * win["h"])
    y1 = win["y"] + int(_CONFIRM_SCAN_Y1_FRAC * win["h"])
    min_dark = int(_CONFIRM_DARK_FRAC * win["w"])
    # Longest run of consecutive rows that each hold enough
    # near-black pixels (the title bar is solid dark except for
    # its white title text, which only dips the count).
    band: list[int] | None = None
    cur: list[int] | None = None
    for y in range(y0, y1 + 1):
        first, last, count = _dark_pixel_span(ppm, y, x0, x1)
        if count >= min_dark:
            if cur is None:
                cur = [y, y, first, last]
            else:
                cur[1] = y
                cur[2] = min(cur[2], first)
                cur[3] = max(cur[3], last)
        else:
            if cur is not None and (band is None or
                                    cur[1] - cur[0] > band[1] - band[0]):
                band = cur
            cur = None
    if cur is not None and (band is None or
                            cur[1] - cur[0] > band[1] - band[0]):
        band = cur
    if band is None or band[1] - band[0] + 1 < _CONFIRM_MIN_ROWS:
        return None
    return (band[2], band[3], band[0], band[1])


def _longest_pure_white_run(ppm: tuple[int, int, bytes], y: int,
                            x0: int, x1: int) -> tuple[int, int] | None:
    """The longest run of pure-white pixels on row y between x0 and
    x1, as (start, end) inclusive, or None."""
    best: tuple[int, int] | None = None
    cur: list[int] | None = None
    for x in range(x0, x1 + 1):
        if _is_pure_white(_ppm_pixel(ppm, x, y)):
            if cur is None:
                cur = [x, x]
            else:
                cur[1] = x
        elif cur is not None:
            if best is None or cur[1] - cur[0] > best[1] - best[0]:
                best = (cur[0], cur[1])
            cur = None
    if cur is not None and (best is None or cur[1] - cur[0] > best[1] - best[0]):
        best = (cur[0], cur[1])
    return best


def _users_field_box(ppm: tuple[int, int, bytes],
                     win: dict) -> tuple[int, int, int, int] | None:
    """The topmost text-field box on the Users page as
    (x0, x1, y0, y1), or None. The page background is #EFEFEF and
    the fields are pure white, so the topmost row with a long white
    run is inside the name field; the box is expanded up/down while
    rows keep white runs, so a filled field (its text splits the
    run) still resolves to the whole box. Only called on the Users
    page: on other pages the same scan finds unrelated white areas."""
    x0 = win["x"] + int(_RADIO_STRIP_X0_FRAC * win["w"])
    x1 = win["x"] + win["w"] - 1
    y0 = win["y"]
    y1 = win["y"] + win["h"] - 1
    ystar = None
    xstart = xend = None
    for y in range(y0, y1 + 1):
        run = _longest_pure_white_run(ppm, y, x0, x1)
        if run is not None and run[1] - run[0] + 1 >= 100:
            ystar, xstart, xend = y, run[0], run[1]
            break
    if ystar is None:
        return None
    ytop = ystar
    while ytop > y0:
        run = _longest_pure_white_run(ppm, ytop - 1, x0, x1)
        if run is None or run[1] - run[0] + 1 < 50 or run[1] < xstart or run[0] > xend:
            break
        ytop -= 1
        xstart, xend = min(xstart, run[0]), max(xend, run[1])
    ybot = ystar
    while ybot < y1:
        run = _longest_pure_white_run(ppm, ybot + 1, x0, x1)
        if run is None or run[1] - run[0] + 1 < 50 or run[1] < xstart or run[0] > xend:
            break
        ybot += 1
        xstart, xend = min(xstart, run[0]), max(xend, run[1])
    return (xstart, xend, ytop, ybot)


def _find_users_name_field(ppm: tuple[int, int, bytes] | None,
                           win: dict) -> tuple[int, int] | None:
    """Centre of the Users name field, or None when the frame cannot
    be read."""
    if ppm is None:
        return None
    box = _users_field_box(ppm, win)
    if box is None:
        return None
    x0, x1, y0, y1 = box
    return ((x0 + x1) // 2, (y0 + y1) // 2)


def _gold_runs(ppm: tuple[int, int, bytes], x0: int, x1: int,
              y0: int, y1: int) -> list[tuple[int, int]]:
    """Runs of rows where the gold fraction across [x0, x1) exceeds
    _SIDEBAR_GOLD_FRAC, sampled every 2 px; gaps of <= 20 px are
    merged (the dark label text dips the fraction mid-bar). The palm
    logo peaks at ~0.30 gold, the highlight bar holds >= 0.75, so
    0.5 separates them with margin on both sides, and no second
    gold bar exists to merge with."""
    width = x1 - x0
    runs: list[tuple[int, int]] = []
    start: int | None = None
    prev: int | None = None
    y = y0
    while y < y1:
        gold = sum(1 for x in range(x0, x1)
                   if _is_gold(_ppm_pixel(ppm, x, y)))
        if width > 0 and gold / width > _SIDEBAR_GOLD_FRAC:
            if start is None:
                start = prev = y
            elif prev is not None and y - prev <= 20:
                prev = y
            else:
                runs.append((start, prev))
                start = prev = y
        y += 2
    if start is not None and prev is not None:
        runs.append((start, prev))
    return runs


def _white_row_centres(ppm: tuple[int, int, bytes], x0: int, x1: int,
                       y0: int, y1: int) -> list[float]:
    """Centres of the white label-text rows in the sidebar band:
    rows with white fraction >= _SIDEBAR_LABEL_WHITE_FRAC,
    clustered with gaps <= 8 px (one label's anti-aliased rows
    fragment into several short runs)."""
    width = x1 - x0
    centres: list[float] = []
    start: int | None = None
    prev: int | None = None
    y = y0
    while y < y1:
        white = sum(1 for x in range(x0, x1)
                    if _is_white(_ppm_pixel(ppm, x, y)))
        if width > 0 and white / width >= _SIDEBAR_LABEL_WHITE_FRAC:
            if start is None:
                start = prev = y
            elif prev is not None and y - prev <= 8:
                prev = y
            else:
                centres.append((start + prev) / 2)
                start = prev = y
        y += 2
    if start is not None and prev is not None:
        centres.append((start + prev) / 2)
    return centres


def _sidebar_step_from_shot(vm: VM, shot_name: str) -> str | None:
    """The wizard step from ONE screendump: find the gold highlight
    bar in the sidebar band, then map its centre to the nearest
    sidebar row. The row grid is read off the frame itself — the
    white label rows plus the bar make the eight slots — so the
    mapping follows the window's real size and position instead of
    fractions calibrated on one screenshot. When the labels cannot
    be read (too few slots), fall back to the fractions measured on
    the real frames (first row 0.19, step 0.075 of the client rect).
    Returns None when no highlight is visible (stale/black frame,
    or the installer window is gone)."""
    win = calamares_window(vm)
    if win is None:
        return None
    stats = vm.shot(shot_name)
    ppm = _read_ppm(vm.out / f"{shot_name}.ppm")
    if ppm is None:
        return None
    x0 = win["x"] + int(_SIDEBAR_X0_FRAC * win["w"])
    x1 = win["x"] + int(_SIDEBAR_X1_FRAC * win["w"])
    y0, y1 = win["y"], win["y"] + win["h"]
    bars = _gold_runs(ppm, x0, x1, y0, y1)
    if not bars:
        return None
    bar_start, bar_end = max(bars, key=lambda r: r[1] - r[0])
    if bar_end - bar_start < 10:
        return None
    centre = (bar_start + bar_end) / 2
    labels = _white_row_centres(ppm, x0, x1, y0, y1)
    slots = sorted(labels + [centre])
    if len(slots) == len(WIZARD_STEPS):
        idx = slots.index(centre)
    else:
        rel = (centre - win["y"]) / win["h"]
        idx = round((rel - _SIDEBAR_FIRST_ROW_FRAC)
                    / _SIDEBAR_ROW_STEP_FRAC)
    if not 0 <= idx < len(WIZARD_STEPS):
        return None
    return WIZARD_STEPS[idx]


def wizard_step(vm: VM, label: str = "wizard") -> str | None:
    """The current wizard step, trusted only when two screendumps 5 s
    apart agree (screendumps go stale — never judge on one frame)."""
    first = _sidebar_step_from_shot(vm, f"{label}-a")
    if first is None:
        return None
    time.sleep(5)
    second = _sidebar_step_from_shot(vm, f"{label}-b")
    return first if second == first else None


def wait_wizard_step(vm: VM, step: str, timeout: int = WIZARD_WAIT) -> bool:
    """Poll until the wizard shows `step` (or the timeout expires)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if wizard_step(vm, f"step-{step.lower()}") == step:
            return True
        if vm._proc is not None and vm._proc.poll() is not None:
            raise GuiTestError(
                f"QEMU died while waiting for wizard step {step}")
        time.sleep(10)
    return False


def ocr_text(vm: VM, shot_name: str) -> str:
    """Tesseract OCR of a screendump (same --psm 6 as the GUI
    driver's ocr_terminal_text). Returns "" when tesseract is
    missing — the caller must not gate on OCR alone then."""
    png = vm.out / f"{shot_name}.png"
    if shutil.which("tesseract") is None:
        log("ocr: tesseract not installed — OCR text unavailable")
        return ""
    try:
        proc = subprocess.run(
            ["tesseract", str(png), "stdout", "--psm", "6"],
            capture_output=True, text=True, timeout=120)
    except Exception as e:  # noqa: BLE001 - OCR trouble is not a product fail
        log(f"ocr: tesseract failed ({e})")
        return ""
    return proc.stdout or ""


def install_log_failures(vm: VM) -> list[str]:
    """Failure lines from the Calamares debug log ("" when the log is
    not there yet)."""
    rc, out = vm.run(
        "grep -aE 'Installation failed|Failed to unpack|do_count "
        "failed|no kernel in /boot|External command finished with "
        "errors|rsync failed|CalledProcessError' /tmp/calamares-ci.log "
        "2>/dev/null | tail -5", timeout=60)
    return [ln for ln in out.splitlines() if ln.strip()]


def _log_has_erase_choice(vm: VM) -> bool:
    """Whether the Calamares debug log recorded the Erase choice
    (ChoicePage::applyActionChoice, InstallChoice Config::Erase).
    The Summary page renders from the same choice state, so the log
    is the fallback when OCR misreads the page — the same weakness
    as the old "After:" check on run 47985126246, where tesseract
    never returned the rendered text."""
    rc, out = vm.run(
        "grep -a 'InstallChoice Config::Erase \"erase\"' "
        "/tmp/calamares-ci.log 2>/dev/null | tail -1", timeout=60)
    return 'InstallChoice Config::Erase "erase"' in out


# --------------------------------------------------------------------------
# Live phase: boot, log in, launch Calamares, walk the wizard.
# --------------------------------------------------------------------------
def launch_calamares(vm: VM) -> bool:
    """Start Calamares from the live session (the desktop icon's
    `pkexec calamares` path is covered by the setuid check below —
    driving polkit interactively is not automatable) and wait for its
    window on the Welcome step."""
    # pkexec must be setuid or the desktop icon is dead (F1, fixed by
    # faseela PR #86 in finalize_final_root()).
    rc, out = vm.run("stat -c %a /usr/bin/pkexec", timeout=60)
    vm.check("pkexec is setuid (desktop installer icon works)",
             out.strip() == "4755", f"mode {out.strip() or '?'}")
    # doas strips the session env, so pass it explicitly — the exact
    # incantation the manual test used (plain `doas calamares` dies
    # with `qt.qpa.xcb: could not connect to display :0`).
    # FASEELA_QEMU_BOOT_TEST=1 rides along for the same reason:
    # finalize.sh only writes a serial console (console=ttyS0) into
    # the installed grub.cfg when it sees that variable, and the
    # disk-boot phase waits for the serial login prompt — without
    # it the installed kernel boots with no serial console, systemd
    # never spawns serial-getty@ttyS0, and wait_login times out
    # after 300 s on a system that booted fine (run 48120558407).
    # Test-only by design (the finalize.sh/install.sh guard) and
    # never written to ordinary installations.
    rc, out = vm.run(
        "doas env DISPLAY=:0 XAUTHORITY=/home/live/.Xauthority "
        "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus "
        "XDG_RUNTIME_DIR=/run/user/1000 "
        "FASEELA_QEMU_BOOT_TEST=1 "
        "calamares -d >/tmp/calamares-ci.log 2>&1 & echo launched",
        timeout=60)
    if "launched" not in out:
        vm.check("Calamares window opens", False, out.strip()[:200])
        return False
    deadline = time.monotonic() + 180
    win = None
    while time.monotonic() < deadline:
        win = calamares_window(vm)
        if win is not None:
            break
        time.sleep(10)
    vm.check("Calamares window opens", win is not None,
             f"{win['w']}x{win['h']}+{win['x']}+{win['y']}" if win
             else "no window named 'Faseela Installer' in 180 s")
    if win is None:
        return False
    log(f"Calamares window: {win['w']}x{win['h']}+{win['x']}+{win['y']}")
    if not wait_wizard_step(vm, "Welcome"):
        vm.check("wizard reaches Welcome", False,
                 "sidebar never showed Welcome")
        return False
    vm.check("wizard reaches Welcome", True, "sidebar highlight: Welcome")
    # The Welcome page evaluates its requirements for a few seconds
    # (spinner); judge them only once the evaluation settled — poll
    # the OCR until the failure text appears or 60 s pass without it.
    bad = ""
    for _ in range(6):
        vm.shot("welcome")
        text = ocr_text(vm, "welcome")
        if "does not satisfy" in text:
            bad = text
            break
        time.sleep(10)
    vm.check("welcome requirements pass", not bad,
             (bad.replace("\n", " ")[:300] if bad
              else "no requirement failure shown"))
    return not bad


def _advance(vm: VM, key: str, step: str) -> bool:
    """Send a wizard mnemonic and wait for the next step. The hold
    is short on purpose: a 500 ms hold sits on MATE's 500 ms
    key-repeat delay and one extra mnemonic can fire, overshooting
    a page (run 48110295034)."""
    vm.sendkey(key, _MNEMONIC_HOLD_MS)
    ok = wait_wizard_step(vm, step)
    vm.check(f"wizard reaches {step}", ok,
             f"sidebar highlight: {step}" if ok
             else f"stuck before {step} after {key}")
    return ok


def _confirm_install(vm: VM) -> bool:
    """Alt+I on the Summary page, then the "Continue with
    Installation?" confirmation dialog, then the Install page.
    Alt+I opens the dialog and the sidebar stays on Summary while
    it is up, so waiting for the Install highlight first times
    out after 180 s (run 47996620026) and the confirm is never
    reached: the dialog must be confirmed before the Install wait.
    Install Now is the dialog's focused default, so Enter confirms
    it. A future Calamares without the dialog falls through to the
    Install wait directly — only fail when neither the dialog nor
    the Install page appears."""
    vm.sendkey("alt-i", _MNEMONIC_HOLD_MS)
    win = calamares_window(vm)
    if win is None:
        vm.check("wizard reaches Install", False, "installer window gone")
        return False
    confirmed = False
    for _ in range(_CONFIRM_POLLS):
        vm.shot("install-confirm")
        if _confirm_dialog(_read_ppm(vm.out / "install-confirm.ppm"),
                           win) is not None:
            confirmed = True
            break
        # No dialog: the page may already have moved on (a
        # Calamares without the confirmation) — let the Install
        # wait below decide instead of burning the polls.
        if wizard_step(vm, "install-confirm") == "Install":
            break
        time.sleep(_CONFIRM_POLL_SLEEP)
    if confirmed:
        log("install confirm: dialog confirmed")
        # "Continue with Installation?" — Install Now is the default.
        vm.sendkey("ret", 500)
    else:
        log("install confirm: no dialog seen")
    ok = wait_wizard_step(vm, "Install")
    vm.check("wizard reaches Install", ok,
             "sidebar highlight: Install" if ok
             else "stuck before Install after alt-i"
             + (" (dialog confirmed)" if confirmed
                else " (no dialog seen)"))
    return ok


def walk_wizard(vm: VM) -> bool:
    """Welcome -> Location -> Keyboard -> Partitions (Erase disk) ->
    Users (test/test) -> Summary -> Install. Returns False on the
    first page that does not advance (the check records it)."""
    if not _advance(vm, "alt-n", "Location"):
        return False
    if not _advance(vm, "alt-n", "Keyboard"):
        return False
    if not _advance(vm, "alt-n", "Partitions"):
        return False
    # "Erase disk": the only XTEST click in the wizard (the radio has
    # no mnemonic). The target is read off the live frame — the radio
    # ring in the Partitions screenshot — with the measured fraction
    # as fallback when the frame cannot be read.
    win = calamares_window(vm)
    if win is None:
        vm.check("Erase disk selected", False, "installer window gone")
        return False
    vm.shot("partitions")
    target = _find_erase_radio(_read_ppm(vm.out / "partitions.ppm"), win)
    if target is not None:
        x, y = target
        how = f"radio detected at {x},{y}"
    else:
        x = win["x"] + int(_ERASE_RADIO_FRAC[0] * win["w"])
        y = win["y"] + int(_ERASE_RADIO_FRAC[1] * win["h"])
        how = "radio not detected, fallback fraction"
    report = xtest_click(vm, x, y)
    log(f"erase-disk click: {report} ({how})")
    # The "After:" plan bar appears only once a mode is chosen: read
    # it off the live frame (a long segmented bar in the lower
    # area), not from OCR — the old substring check gated on
    # tesseract returning the literal "After:" and missed it on run
    # 47985126246 although the bar was rendered, the radio was
    # clicked, and the log recorded the Erase choice.
    chosen = False
    for _ in range(6):
        vm.shot("erase-check")
        if _after_plan_bar(_read_ppm(vm.out / "erase-check.ppm"),
                           win) is not None:
            chosen = True
            break
        time.sleep(10)
    vm.check("Erase disk selected (After: plan appears)", chosen,
             report if chosen
             else f"no After: plan bar after the click at {x},{y} ({how})")
    if not chosen:
        return False
    if not _advance(vm, "alt-n", "Users"):
        return False
    # Users form by Tab navigation (proven reliable once focus is in
    # the form). One XTEST click focuses the name field; typing too
    # soon races the serial proxy and garbles the form (proven live),
    # so wait 15 s after the click before typing. The field is
    # located in the live Users screenshot, with the measured
    # fraction as fallback when the frame cannot be read.
    win = calamares_window(vm)
    if win is None:
        vm.check("Users form accepted", False, "installer window gone")
        return False
    vm.shot("users")
    target = _find_users_name_field(_read_ppm(vm.out / "users.ppm"), win)
    if target is not None:
        x, y = target
        how = f"name field detected at {x},{y}"
    else:
        x = win["x"] + int(_USERS_NAME_FRAC[0] * win["w"])
        y = win["y"] + int(_USERS_NAME_FRAC[1] * win["h"])
        how = "name field not detected, fallback fraction"
    log(f"name-field click: {xtest_click(vm, x, y)} ({how})")
    time.sleep(15)
    vm.type_text(INSTALL_NAME)
    vm.sendkey("tab", 300)
    time.sleep(1)
    vm.type_text(INSTALL_USER)
    vm.sendkey("tab", 300)
    time.sleep(1)
    # Hostname keeps its default ("faseela" template) — Tab past it.
    vm.sendkey("tab", 300)
    time.sleep(1)
    vm.type_text(INSTALL_PASS)
    vm.sendkey("tab", 300)
    time.sleep(1)
    vm.type_text(INSTALL_PASS)
    time.sleep(2)
    vm.shot("users-filled")
    if not _advance(vm, "alt-n", "Summary"):
        vm.shot("users-stuck")
        return False
    vm.check("Users form accepted (wizard reaches Summary)", True,
             f"user {INSTALL_USER}, hostname {INSTALL_HOSTNAME}")
    # Summary must show the erase-disk plan before installing. OCR
    # reads the page itself, but it misreads rendered text (same
    # weakness as the old "After:" check on run 47985126246), so the
    # Calamares log — which records the choice at choice time — is
    # the fallback when OCR does not show it. OCR reading nothing
    # stays inconclusive (as before: never fail the walk on unreadable
    # OCR alone); only positive evidence of absence fails it.
    vm.shot("summary")
    summary_text = ocr_text(vm, "summary")
    log_choice = _log_has_erase_choice(vm)
    shown = "Erase disk" in summary_text or log_choice
    vm.check("Summary shows Erase disk plan", shown,
             summary_text.replace("\n", " ")[:200] or
             ("log: InstallChoice Erase recorded" if log_choice
              else "OCR read nothing"))
    if "Erase disk" not in summary_text and summary_text and not log_choice:
        return False
    if not _confirm_install(vm):
        return False
    return True


def wait_install(vm: VM) -> bool:
    """Wait for the install to finish: fail fast on Calamares log
    failures or the "Installation Failed" dialog; succeed when the
    sidebar reaches Finish with no failure signal. The disk-boot
    phase below is the independent gate."""
    deadline = time.monotonic() + INSTALL_TIMEOUT
    while time.monotonic() < deadline:
        failures = install_log_failures(vm)
        if failures:
            vm.check("Calamares install completes", False,
                     " | ".join(failures)[:400])
            vm.shot("install-failed")
            return False
        vm.shot("install-poll")
        if "Installation Failed" in ocr_text(vm, "install-poll"):
            vm.check("Calamares install completes", False,
                     "Installation Failed dialog shown")
            return False
        if wizard_step(vm, "install-finish") == "Finish":
            failures = install_log_failures(vm)
            vm.check("Calamares install completes", not failures,
                     "sidebar: Finish, no log failures"
                     if not failures else " | ".join(failures)[:400])
            return not failures
        if vm._proc is not None and vm._proc.poll() is not None:
            raise GuiTestError("QEMU died during the install")
        time.sleep(60)
    vm.check("Calamares install completes", False,
             f"no Finish within {INSTALL_TIMEOUT // 60} min")
    vm.shot("install-timeout")
    return False


# --------------------------------------------------------------------------
# Installed phase: boot the disk alone, verify the installed system.
# --------------------------------------------------------------------------
def greeter_login_user(vm: VM, user: str, password: str) -> bool:
    """Log in at the LightDM greeter as a password user (the live
    flow logs in passwordless `live` with a held Enter — here the
    greeter has only the installed user)."""
    rc, out = vm.run("systemctl is-active lightdm", timeout=60)
    if "active" not in out:
        vm.check("installed greeter: lightdm active", False, out.strip())
        return False
    ok, stats, name = vm.wait_shot(is_painted, 1200, 30, "installed-greeter")
    vm.check("installed greeter paints", ok,
             f"frame {name}: distinct={stats.get('distinct')} "
             f"dominant={stats.get('dominant_pct')}% "
             f"black={stats.get('black_pct')}%")
    if not ok:
        return False
    vm.type_text(user)
    vm.sendkey("ret", 500)
    time.sleep(3)
    vm.type_text(password)
    vm.sendkey("ret", 500)
    deadline = time.monotonic() + 180
    started = False
    while time.monotonic() < deadline:
        rc, out = vm.run(
            "loginctl list-sessions --no-legend 2>/dev/null | "
            f"awk '$3==\"{user}\" && $4==\"seat0\"{{f=1}} END{{exit !f}}' "
            "&& echo yes || echo no", timeout=30)
        if "yes" in out:
            started = True
            break
        time.sleep(10)
    vm.check(f"installed greeter login as {user}", started,
             f"{user} session on seat0" if started
             else f"no session after login as {user}")
    if not started:
        vm.shot("installed-greeter-after-login")
        _gui.dump_login_diagnostics(vm)
    return started


def _installed_env(vm: VM) -> str:
    """Session env for the installed user (disk phase).

    The driver hardcodes /run/user/1000 (GUEST_ENV) for the live user,
    but the installed user is NOT uid 1000: Calamares creates it with
    `useradd` (no -u) while `live` (uid 1000) still exists in the
    target, so it gets uid 1001 and logind mounts /run/user/1001 for
    it. With the live env, dconf cannot create /run/user/1000/dconf
    (EACCES — /run/user is mode 0755 root-owned) and pactl looks for
    its socket in a directory that never exists (install-test run
    48137937901: theme + audio failed in the disk phase on a healthy
    installed system). Resolve the UID from the installed system
    itself; fall back to the live env with a loud log line if the
    lookup fails, so the run still produces a verdict."""
    rc, out = vm.run(f"id -u {INSTALL_USER}", timeout=60)
    try:
        return _gui.guest_env(int(out.strip().split()[0]))
    except (ValueError, IndexError):
        log(f"installed: could not resolve uid of {INSTALL_USER} "
            f"(got {out.strip()!r}); using live env /run/user/1000")
        return GUEST_ENV


def _power_manager_probe() -> str:
    """Probe for mate-power-manager + upowerd aliveness.

    `pgrep -x mate-power-manager` can never match: the name is 19
    characters and pgrep -x compares the 15-character comm (pgrep
    itself warns — install-test run 48137937901 failed this check on
    a healthy system for exactly this reason). Match the full command
    line instead, bracketed via _self_match_proof so the probe never
    matches its own command line (same convention as
    session_procs_alive's "~" prefix). upowerd is 7 chars, -x is fine."""
    return (f"pgrep -f '{_gui._self_match_proof('mate-power-manager')}' "
            ">/dev/null && pgrep -x upowerd >/dev/null && echo yes || echo no")


def disk_login(vm: VM, timeout: int) -> None:
    """Serial login on the installed disk as the installed user.

    Regression: run 48130405799 — the disk phase called the shared
    wait_login() with its live-session defaults, so it typed `live`
    at the installed system's prompt; the installed system has no
    `live` user (#338 removed it), agetty asked for a password the
    driver never sent and timed out after 60 s, and the shell-prompt
    wait expired on a system that had booted fine. The installed
    user is INSTALL_USER / INSTALL_PASS, as filled in the Users
    form."""
    _gui.wait_login(vm, timeout, user=INSTALL_USER,
                    password=INSTALL_PASS)


def test_installed(vm: VM, firmware: str = "bios") -> None:
    """Checks on the installed system (MATE desktop as `test`)."""
    if not greeter_login_user(vm, INSTALL_USER, INSTALL_PASS):
        return
    env = _installed_env(vm)
    _gui._set_screensaver(vm, "iso-mate", False, env)
    desktop_paints(vm, "installed-desktop")
    # session_procs_alive defaults to user="live" (the GUI test's
    # session); the installed system has no live user (#338), so the
    # probes must target the installed user — run 49097372957 failed
    # this check 33/34 with all four procs "missing" on a healthy
    # installed desktop for exactly this reason. The BIOS path shares
    # test_installed, so it carried the same bug since the user
    # filter landed (f8bc784, after the 31/31 BIOS proof).
    ok, d = session_procs_alive(
        vm, ["mate-session", "marco", "mate-panel", "caja"],
        user=INSTALL_USER)
    vm.check("installed session processes alive", ok, d)
    ok, d = audio_check(vm, env)
    vm.check("installed audio stack answers (pactl/wpctl)", ok, d)
    ok, d = theme_check(vm, schema="org.mate.interface", env=env)
    vm.check("installed theme Faseela-Dark / Faseela", ok, d)
    ok, d = failed_units(vm)
    vm.check("installed systemd: 0 failed units", ok, d)
    ok, d = network_check(vm, "iso-mate")
    vm.check("installed NetworkManager active + enabled, "
             "networkd inactive", ok, d)
    test_mate_extras(vm, env)
    # mate-power-manager died ~40 s after boot on pre-#83 ISOs
    # (dbus-helper not setuid); it must outlive 2 min here.
    log(f"installed: waiting {POWER_MANAGER_WAIT}s to prove "
        "mate-power-manager stays alive")
    time.sleep(POWER_MANAGER_WAIT)
    rc, out = vm.run(_power_manager_probe(), timeout=60)
    vm.check("mate-power-manager alive past 2 min (upowerd alive)",
             "yes" in out, out.strip())
    # The live user must be gone; only the installed user remains.
    rc, out = vm.run(
        "id live 2>&1; ls /home", timeout=60)
    vm.check("live user removed from installed system",
             "no such user" in out and INSTALL_USER in out,
             out.replace("\n", " ")[:200])
    # The installer must have put a kernel in /boot (P1) and GRUB
    # must have written its config (finalize).
    rc, out = vm.run(
        "ls /boot/vmlinuz* /boot/initramfs.img /boot/grub/grub.cfg "
        "2>&1", timeout=60)
    vm.check("installed /boot holds kernel + initramfs + grub.cfg",
             "cannot access" not in out, out.replace("\n", " ")[:200])
    if firmware == "uefi":
        # The disk alone booted through OVMF + the removable GRUB
        # finalize installs (--removable --no-nvram): no NVRAM entry
        # exists, so reaching here already proves the fallback path;
        # these two checks pin WHY (EFI boot, ESP + BOOTX64.EFI).
        uefi_booted_check(vm, "installed system booted via UEFI")
        rc, out = vm.run(
            "findmnt -no SOURCE,FSTYPE /boot/efi 2>&1; "
            "ls -l /boot/efi/EFI/BOOT/BOOTX64.EFI 2>&1", timeout=60)
        vm.check("ESP mounted at /boot/efi with removable GRUB "
                 "(EFI/BOOT/BOOTX64.EFI)",
                 "vfat" in out and "BOOTX64.EFI" in out
                 and "cannot access" not in out,
                 out.replace("\n", " ")[:200])
    # Keyboard layout is recorded, not gated (F8: until #326 the
    # installer writes US-only 00-keyboard.conf, which wins over the
    # session's dual-layout config).
    rc, out = vm.run(env + "setxkbmap -query 2>&1", timeout=60)
    layout = ""
    for line in out.splitlines():
        if line.strip().startswith("layout:"):
            layout = line.strip()
    vm.check("installed keyboard layout recorded", True,
             layout or out.replace("\n", " ")[:200])


# --------------------------------------------------------------------------
# Verdict (same shape as the GUI test's, so the report job reads it).
# --------------------------------------------------------------------------
def write_install_verdict(vm: VM, iso: Path, sha256: str, run_id: str,
                          disk: Path, started_mono: float,
                          started_wall: float, ok: bool,
                          note: str = "",
                          firmware: str = "bios") -> Path:
    out = vm.out
    rows = "\n".join(
        f"| {'✅' if c['ok'] else '❌'} | {c['name']} | {c['detail']} |"
        for c in vm.checks)
    verdict = "PASS ✅" if ok else "FAIL ❌"
    md = f"""# Install test verdict: {verdict} — iso-mate (Calamares, {firmware})

- ISO: `{iso.name}`
- sha256: `{sha256}`
- ISO build run: {run_id}
- Firmware: {firmware}
- Disk: `{disk.name}` (thin qcow2, 12G virtual)
- Acceleration: {vm.accel} (QEMU_MEM={vm.mem} MiB, {vm.cpus} vCPUs)
- Started: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(started_wall))}
- Duration: {(time.monotonic() - started_mono) / 60:.1f} min
- Driver: `scripts/qemu-install-test.py` (Calamares GUI automation of
  the manual install test ~/iso-test-calamares-install/FINDINGS.md)
{note}
## Checks

| result | check | detail |
|---|---|---|
{rows if rows else "| — | no checks ran | see serial.log |"}

## Evidence

- `serial.log` — live-phase serial console transcript (includes the
  full Calamares debug log, tailed into it before the live VM
  stopped, and the failure lines the driver quotes)
- `disk-serial.log` — installed-disk serial console transcript
- `shot-*.png` / `poll-*.png` — screendumps (wizard, greeter, desktop)
- `qemu-stdout.log` — QEMU stderr (live phase)
- `disk-qemu-stdout.log` — QEMU stderr (installed-disk phase)
"""
    (out / "verdict.md").write_text(md, encoding="utf-8")
    (out / "checks.json").write_text(
        json.dumps({"flavor": "iso-mate", "firmware": firmware,
                    "iso": iso.name,
                    "sha256": sha256, "run_id": run_id,
                    "accel": vm.accel,
                    "verdict": "PASS" if ok else "FAIL",
                    "checks": vm.checks}, indent=2), encoding="utf-8")
    summary = f"## Install test — iso-mate (Calamares, {firmware}): {verdict}\n\n" \
        f"| result | check | detail |\n|---|---|---|\n{rows}\n"
    (out / "summary.md").write_text(summary, encoding="utf-8")
    return out / "verdict.md"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--flavor", required=True, choices=["iso-mate"])
    ap.add_argument("--iso", required=True, type=Path)
    ap.add_argument("--disk", required=True, type=Path,
                    help="thin qcow2 target disk (created if missing)")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--firmware", choices=["bios", "uefi"],
                    default="bios",
                    help="bios = SeaBIOS (default); uefi = OVMF "
                         "(EFI GRUB install proof)")
    args = ap.parse_args()
    started_mono = time.monotonic()
    wall_started = time.time()
    deadline = started_mono + GLOBAL_DEADLINE

    sha256 = subprocess.run(
        ["sha256sum", str(args.iso)], capture_output=True, text=True,
        check=True).stdout.split()[0]
    log(f"flavor {args.flavor}, firmware {args.firmware}, "
        f"ISO {args.iso.name}, sha256 {sha256[:16]}…")

    accel = os.environ.get("QEMU_ACCEL", "auto")
    mem = _gui._guest_mem()
    cpus = int(os.environ.get("QEMU_CPUS", "2"))
    run_id = os.environ.get("INSTALL_RUN_ID")
    run_id = run_id or os.environ.get("GITHUB_RUN_ID", "local")

    if not args.disk.exists():
        qemu_img = shutil.which("qemu-img")
        if not qemu_img:
            print("qemu-install-test: qemu-img must be installed",
                  file=sys.stderr)
            return 2
        subprocess.run([qemu_img, "create", "-f", "qcow2",
                        str(args.disk), "12G"], check=True)
        log(f"created thin disk {args.disk} (12G virtual)")
    else:
        log(f"reusing existing disk {args.disk}")

    # Firmware for both phases. UEFI resolves OVMF before any VM
    # starts (missing firmware is an infra failure, exit 2, not a
    # 45-minute install that fails at the disk boot) and prepares
    # the one writable VARS copy both phases share.
    fw_kwargs: dict = {"firmware": args.firmware}
    if args.firmware == "uefi":
        try:
            ovmf_code, ovmf_vars_template = resolve_ovmf(os.environ)
        except GuiTestError as e:
            print(f"qemu-install-test: {e}", file=sys.stderr)
            return 2
        fw_kwargs["ovmf_code"] = ovmf_code
        fw_kwargs["ovmf_vars"] = prepare_ovmf_vars(
            ovmf_vars_template, args.disk)
        log(f"UEFI: OVMF_CODE={ovmf_code}, "
            f"VARS copy={fw_kwargs['ovmf_vars']}")

    # ---- live phase -------------------------------------------------
    checks: list[dict] = []
    vm = VM(args.iso, args.out, accel, mem, cpus, disk=args.disk,
            **fw_kwargs)
    note = ""
    try:
        vm.start()
        boot_timeout = (300 if vm.accel == "kvm" else 900)
        wait_login(vm, boot_timeout)
        if args.firmware == "uefi":
            # Pin the premise before Calamares runs: finalize picks
            # the EFI GRUB path from /sys/firmware/efi in the target,
            # which only exists if the live session itself EFI-booted.
            uefi_booted_check(vm, "live session booted via UEFI")
        if not greeter_login_x11(vm):
            raise GuiTestError("live greeter login failed")
        _gui._set_screensaver(vm, "iso-mate", False)
        if not desktop_paints(vm):
            raise GuiTestError("live desktop never painted")
        _install_guest_script(vm, XWIN_SOURCE, "xwin")
        _install_guest_script(vm, XTEST_SOURCE, "xtest")
        if not launch_calamares(vm):
            raise GuiTestError("Calamares did not reach a usable "
                               "Welcome page")
        if not walk_wizard(vm):
            raise GuiTestError("wizard walk did not reach the install")
        if not wait_install(vm):
            raise GuiTestError("Calamares install did not complete")
        log("live phase done: install reported Finished")
    except GuiTestError as e:
        log(f"INFRA: {e}")
        note = f"\n> Infra failure (not a check failure): {e}\n"
        vm.check("harness completed without infra error", False, str(e))
        checks = vm.checks
        write_install_verdict(vm, args.iso, sha256, run_id, args.disk,
                              started_mono, wall_started, False, note,
                              firmware=args.firmware)
        return 2
    except Exception as e:  # noqa: BLE001 - always write a verdict
        log(f"INFRA (unexpected): {e!r}")
        note = f"\n> Infra failure (not a check failure): {e!r}\n"
        vm.check("harness completed without infra error", False, repr(e))
        checks = vm.checks
        write_install_verdict(vm, args.iso, sha256, run_id, args.disk,
                              started_mono, wall_started, False, note,
                              firmware=args.firmware)
        return 2
    finally:
        checks = vm.checks
        # Preserve the full Calamares debug log: it lives in the live
        # session's /tmp (RAM) and dies with the VM. Tailing it into
        # the serial transcript lands it in the serial.log artifact.
        try:
            if vm._proc is not None and vm._proc.poll() is None:
                vm.run("echo '--- calamares-ci.log (tail) ---'; "
                       "tail -c 200000 /tmp/calamares-ci.log 2>/dev/null "
                       "|| echo '(no calamares log)'", timeout=120)
        except Exception:  # noqa: BLE001 - best effort only
            pass
        try:
            vm.stop()
        except Exception:  # noqa: BLE001 - stopping must not mask verdict
            pass

    # ---- installed phase: boot the disk alone -----------------------
    # The disk phase runs in out/disk/ so its serial.log /
    # qemu-stdout.log do not overwrite the live phase's; its artifacts
    # are moved up with disk- prefixes before the verdict is written.
    disk_out = args.out / "disk"
    disk_vm = VM(None, disk_out, accel, mem, cpus, disk=args.disk,
                 boot="c", **fw_kwargs)
    disk_vm.checks = checks
    disk_note = ""
    disk_failed = False
    if time.monotonic() > deadline:
        disk_vm.check("harness completed without infra error", False,
                      "global deadline exceeded after the live phase")
        disk_note = ("\n> Infra failure (not a check failure): global "
                     "deadline exceeded after the live phase\n")
        disk_failed = True
    else:
        try:
            disk_vm.start()
            disk_login(disk_vm, 300 if disk_vm.accel == "kvm" else 900)
            test_installed(disk_vm, firmware=args.firmware)
        except GuiTestError as e:
            log(f"INFRA (disk phase): {e}")
            disk_vm.check("harness completed without infra error",
                          False, str(e))
            disk_note = f"\n> Infra failure (disk phase): {e}\n"
            disk_failed = True
        except Exception as e:  # noqa: BLE001 - always write a verdict
            log(f"INFRA (disk phase, unexpected): {e!r}")
            disk_vm.check("harness completed without infra error",
                          False, repr(e))
            disk_note = f"\n> Infra failure (disk phase): {e!r}\n"
            disk_failed = True
        finally:
            try:
                disk_vm.stop()
            except Exception:  # noqa: BLE001 - stop must not mask verdict
                pass
            # Move the disk phase's artifacts into the main out dir.
            for src, dst in (
                    ("serial.log", "disk-serial.log"),
                    ("qemu-stdout.log", "disk-qemu-stdout.log")):
                try:
                    (disk_out / src).replace(args.out / dst)
                except OSError:
                    pass
            for shot in disk_out.glob("*.png"):
                try:
                    shot.replace(args.out / shot.name)
                except OSError:
                    pass
            for ppm in disk_out.glob("*.ppm"):
                try:
                    ppm.unlink()
                except OSError:
                    pass
            try:
                disk_out.rmdir()
            except OSError:
                pass
    disk_vm.out = args.out
    ok = disk_vm.verdict() and not disk_failed
    write_install_verdict(disk_vm, args.iso, sha256, run_id, args.disk,
                          started_mono, wall_started, ok, disk_note,
                          firmware=args.firmware)
    log(f"verdict: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
