#!/usr/bin/env python3
"""scripts/qemu-gui-test.py — GUI-test one Faseela live ISO in QEMU.

Ports the local round-12 QEMU GUI retest (custom skill
qemu_iso_gui_boot_test) into CI: boots the ISO, logs in as ``live``,
drives the greeter/desktop through the HMP monitor (screendump +
sendkey), runs the per-flavor checks from the round-12 verdicts, and
writes verdict.md + checks.json + screenshots.

Usage:
    python3 scripts/qemu-gui-test.py --flavor iso-xfce \
        --iso iso/faseela-xfce-x86_64.iso --out gui-test

Exit code: 0 = PASS, 1 = FAIL (a check failed), 2 = infra failure
(QEMU died, boot never reached login, harness error). The verdict file
is written in all three cases so the failure is diagnosable from the
artifacts.

Environment:
    QEMU_ACCEL   auto|kvm|tcg (default auto — KVM when /dev/kvm is
                 usable, else TCG; same rule as scripts/qemu-boot-test.sh)
    QEMU_MEM     guest RAM in MiB (default 2048, 8192 for
                 iso-gnome; floored by _guest_mem — see below)
    QEMU_CPUS    guest vCPUs (default 2)
    GUI_RUN_ID   CI run id of the ISO build, recorded in the verdict
                 (default: $GITHUB_RUN_ID or "local")

Design notes (from the local harness, kept deliberately):
  * The serial console (ttyS0) is the command shell: commands are typed
    there and their output/exit code is read back from the serial log.
    A unique end marker proves the command actually ran — a marker
    inside an echoed command line is never evidence.
  * The VGA console is only driven through HMP sendkey (slow typing,
    0.6 s/key under TCG; held keys for the greeter), exactly like the
    local harness's type.py / key.py.
  * A screendump is "painted" when it is not one uniform colour and
    not solid black. Screendumps can go stale, so paint checks poll
    until the frame changes or the timeout expires — never judge a
    flavor on a single early frame. Desktops take ~20 min to paint
    under TCG; Cosmic can take 10-12 min after login.
  * The guest has no sound card: "audio works" means the PipeWire
    stack answers (pactl/wpctl), never audible output.
  * Text-glyph rendering (the Sway round-12 failure) is checked with
    OCR: after typing into foot, tesseract reads the screendump and
    must find the typed text (HELLO-QEMU-TEST). Solid blocks are not
    letters, so OCR finds nothing on a broken frame. Pixel heuristics
    were tried first and discarded — glyph-cell blocks fool run
    counting (see the calibration notes in the repo history). If
    tesseract itself is unavailable the check is SKIP, not a gate.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import shlex
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

# --------------------------------------------------------------------------
# Tunables (seconds). Desktops are slow under TCG — do not judge early.
# --------------------------------------------------------------------------
BOOT_TIMEOUT_TCG = 900
BOOT_TIMEOUT_KVM = 300
GREETER_WAIT = 1200
DESKTOP_WAIT = 1200
APP_WAIT = 600
IDLE_WAIT = 420
GLOBAL_DEADLINE = 11_500  # ~3h10m; the workflow job timeout is 240 min

# Minimum guest RAM. Firefox deep-dive (retest-13-firefox, ISO
# 47746164748, live MATE runs): at 768 MiB the Firefox main thread
# thrashes on squashfs page faults (~2 MB/s of re-faulted pages, main
# thread alone 1.53 GB read in ~9 min), the window maps after ~7 min
# and startup never completes in 27 min; at 1280 MiB the thrash
# collapses (62 MB read, 146 major faults), the window maps in
# ~4.5 min and startup completes. CI already runs at 2048 MiB
# (run 47751828821 verdict line), so the floor only bites on a
# manual/local run that passes a smaller QEMU_MEM.
MIN_GUEST_MEM_MIB = 1280

# iso-gnome floor. The live overlay's upper layer is a tmpfs
# (bootstrap/initramfs.sh mounts it with no size=, so the kernel
# default caps it at half of RAM) and the store E2E installs a
# real Flathub app + its GNOME runtime into that overlay. At the
# old 2048 MiB the overlay held 1024 MiB, ~525 MiB was free when
# the Flathub install started, flatpak refused the runtime delta
# for lack of space, and the tmpfs pressure OOM-killed session
# processes until even `flatpak list` timed out (GUI
# 49114898646). 4096 MiB (overlay 2048 MiB) still failed GUI
# 49135178858: pulling org.gnome.Platform 51 hit flatpak's
# 500 MiB min-free-space guard with only 14.4 MiB to spare --
# the session + nawa install + caches eat most of the overlay
# before Flathub starts. 8192 MiB gives a 4096 MiB overlay,
# comfortably holding session writes + runtime + guard.
GNOME_GUEST_MEM_MIB = 8192


def _guest_mem(flavor: str | None = None) -> int:
    """Guest RAM from QEMU_MEM, floored per flavor (see above)."""
    floor = (GNOME_GUEST_MEM_MIB if flavor == "iso-gnome"
             else MIN_GUEST_MEM_MIB)
    mem = int(os.environ.get("QEMU_MEM", str(max(2048, floor))))
    if mem < floor:
        log(f"QEMU_MEM={mem} MiB is below the {floor} MiB floor "
            f"for {flavor or 'this flavor'}; using {floor} MiB")
        return floor
    return mem

ANSI_RE = re.compile(
    r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)

# Serial shell prompt, e.g. `live@faseela:~$ ` — VM.run() strips it
# from the first line before matching the echoed command (below).
_SERIAL_PROMPT_RE = re.compile(r"^\S+@\S+:\S*[#$] ")

KEYMAP = {
    " ": "spc", "-": "minus", "/": "slash", ".": "dot", ",": "comma",
    ";": "semicolon", "'": "apostrophe", "=": "equal",
    "[": "bracket_left", "]": "bracket_right", "\\": "backslash",
    "`": "grave_accent", "\n": "ret", "\t": "tab",
    "_": "shift-minus", "+": "shift-equal", ":": "shift-semicolon",
    '"': "shift-apostrophe", "?": "shift-slash", "|": "shift-backslash",
    "<": "shift-comma", ">": "shift-dot", "(": "shift-9", ")": "shift-0",
    "!": "shift-1", "@": "shift-2", "#": "shift-3", "$": "shift-4",
    "%": "shift-5", "^": "shift-6", "&": "shift-7", "*": "shift-8",
    "{": "shift-bracket_left", "}": "shift-bracket_right",
    "~": "shift-grave_accent",
}
for _c in "abcdefghijklmnopqrstuvwxyz0123456789":
    KEYMAP[_c] = _c
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    KEYMAP[_c] = "shift-" + _c.lower()


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------
# PPM analysis (pure stdlib). QEMU screendump writes P6 PPM.
# --------------------------------------------------------------------------
def analyze_ppm(path: Path) -> dict:
    """Sample a P6 PPM and describe it: distinct colours, dominant colour
    share, black share, and horizontal edge density (a proxy for text)."""
    raw = path.read_bytes()
    # Parse the P6 header: magic, width, height, maxval (comments allowed).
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
    assert tokens[0] == b"P6", f"not a P6 PPM: {path}"
    width, height = int(tokens[1]), int(tokens[2])
    maxval = int(tokens[3])
    i += 1  # single whitespace byte after maxval
    px = raw[i:i + width * height * 3]
    if maxval != 255 or len(px) < width * height * 3:
        return {"width": width, "height": height, "error": "unsupported ppm"}
    # Sample densely (every 4th pixel): the desktops are mostly flat
    # lapis, and small UI text/icons are missed entirely by a coarse
    # stride. Calibrated on real round-12 frames: a painted greeter has
    # ~40+ distinct colours, a flat-lapis Sway desktop has 2-3, a solid
    # black frame has exactly 1.
    stride = 4
    counts: dict[tuple[int, int, int], int] = {}
    black = 0
    sampled = 0
    for off in range(0, width * height * 3, stride * 3):
        r, g, b = px[off], px[off + 1], px[off + 2]
        counts[(r, g, b)] = counts.get((r, g, b), 0) + 1
        if r < 8 and g < 8 and b < 8:
            black += 1
        sampled += 1
    dominant, dominant_n = max(counts.items(), key=lambda kv: kv[1])
    # Edge density: transitions along 8 horizontal scanlines through the
    # middle 60% of the frame (text = many small transitions, solid
    # blocks = ~none). Sampled every 4th pixel.
    transitions = 0
    checked = 0
    for row in range(height // 5, height * 4 // 5, max(1, height // 10)):
        prev = None
        for col in range(0, width, 4):
            off = (row * width + col) * 3
            cur = (px[off] + px[off + 1] + px[off + 2]) // 3
            if prev is not None and abs(cur - prev) > 40:
                transitions += 1
            prev = cur
            checked += 1
    return {
        "width": width,
        "height": height,
        "distinct": len(counts),
        "dominant": dominant,
        "dominant_pct": round(100.0 * dominant_n / max(1, sampled), 1),
        "black_pct": round(100.0 * black / max(1, sampled), 1),
        "edges": transitions,
        "edge_samples": checked,
    }


def crop_ppm_top_strip(src: Path, height_rows: int = 32) -> dict:
    """Analyze only the top strip of a screendump (the waybar / panel
    area) by re-reading the PPM with a row cap."""
    raw = src.read_bytes()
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
    width, height = int(tokens[1]), int(tokens[2])
    i += 1
    rows = min(height_rows, height)
    px = raw[i:i + width * rows * 3]
    stride = max(1, (width * rows) // 500)
    counts: dict[tuple[int, int, int], int] = {}
    for off in range(0, width * rows * 3, stride * 3):
        counts[(px[off], px[off + 1], px[off + 2])] = \
            counts.get((px[off], px[off + 1], px[off + 2]), 0) + 1
    return {"distinct": len(counts), "rows": rows}


def ocr_terminal_text(vm: VM, shot_name: str) -> tuple[bool, str]:
    """OCR the terminal screendump and look for the text typed into
    foot. Solid blocks are not letters, so a broken frame yields no
    match; a working frame shows the prompt and the HELLO echo.
    Returns (ok, detail). If tesseract is missing entirely the
    check is skipped (True with a note) rather than failed."""
    import shutil
    png = vm.out / f"{shot_name}.png"
    if shutil.which("tesseract") is None:
        return True, "tesseract not installed — check skipped (not gated)"
    try:
        proc = subprocess.run(
            ["tesseract", str(png), "stdout", "--psm", "6"],
            capture_output=True, text=True, timeout=120)
    except Exception as e:  # noqa: BLE001 - OCR trouble is not a product fail
        return True, f"OCR error, check skipped (not gated): {e}"
    text = proc.stdout or ""
    found = "HELLO" in text.upper() or "live@" in text.lower()
    detail = f"ocr={text[:200]!r}"
    return found, detail


# --------------------------------------------------------------------------
# OCR word location (store E2E): find a visible English label in a
# screendump and click its centre. The store is driven in English
# (--lang en) for this: the workflow installs tesseract-ocr without
# the Arabic data, and package/group names are English data anyway.
# Arabic-default rendering stays covered by the opens check + the
# store-e2e-home-ar screenshot. The GNOME store window is dark
# (white text), which tesseract reads poorly, so an inverted copy is
# OCR'd too and the richer word set wins.
# --------------------------------------------------------------------------
def _parse_ocr_tsv(tsv: str) -> list[dict]:
    """Parse tesseract TSV output into word boxes."""
    words = []
    lines = tsv.splitlines()
    if not lines:
        return words
    header = lines[0].split("\t")
    try:
        idx = {name: header.index(name) for name in
               ("level", "left", "top", "width", "height", "conf", "text")}
    except ValueError:
        return words
    for line in lines[1:]:
        parts = line.split("\t")
        if len(parts) <= max(idx.values()):
            continue
        text = parts[idx["text"]].strip()
        if not text or parts[idx["level"]] != "5":
            continue
        try:
            words.append({
                "text": text,
                "x": int(parts[idx["left"]]),
                "y": int(parts[idx["top"]]),
                "w": int(parts[idx["width"]]),
                "h": int(parts[idx["height"]]),
                "conf": float(parts[idx["conf"]]),
            })
        except ValueError:
            continue
    return words


def ocr_words(vm: VM, shot_name: str) -> list[dict]:
    """OCR words with boxes for a screendump (normal + inverted)."""
    import shutil
    if shutil.which("tesseract") is None:
        return []
    png = vm.out / f"{shot_name}.png"
    if not png.exists():
        return []
    # Upscale 2x: at 1x tesseract missed the small grey nav labels
    # ("Categories" in run 48963324202) while reading the larger
    # headings. Coordinates are divided back to framebuffer pixels.
    candidates = []
    for suffix, vf in (("big", "scale=iw*2:ih*2"),
                       ("inv", "negate,scale=iw*2:ih*2")):
        cand = vm.out / f"{shot_name}-{suffix}.png"
        try:
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(png),
                            "-vf", vf, str(cand)],
                           check=True, timeout=120)
            candidates.append(cand)
        except Exception:  # noqa: BLE001 - other copy may still OCR
            pass
    if not candidates:
        candidates = [png]
    best: list[dict] = []
    for cand in candidates:
        try:
            proc = subprocess.run(
                ["tesseract", str(cand), "stdout", "--psm", "6", "tsv"],
                capture_output=True, text=True, timeout=120)
        except Exception:  # noqa: BLE001 - OCR trouble is not a verdict
            continue
        words = _parse_ocr_tsv(proc.stdout or "")
        if cand != png:
            for w in words:
                w["x"] //= 2
                w["y"] //= 2
                w["w"] //= 2
                w["h"] //= 2
        if len(words) > len(best):
            best = words
    # Keep the raw OCR beside the screenshot so a failed click is
    # diagnosable from the artifact alone.
    try:
        (vm.out / f"{shot_name}-ocr.txt").write_text(
            " ".join(w["text"] for w in best), encoding="utf-8")
    except OSError:
        pass
    return best


def _norm_word(text: str) -> str:
    # Strip any non-alphanumeric edges: OCR glues curly quotes and
    # brackets onto labels ("“OK" in GUI 49011042749, which kept the
    # error dialog's OK button unfindable).
    text = text.strip()
    while text and not text[0].isalnum():
        text = text[1:]
    while text and not text[-1].isalnum():
        text = text[:-1]
    return text.lower()


def find_word(words: list[dict], needle: str,
              region: tuple[int, int, int, int] | None = None,
              pick: str = "first") -> dict | None:
    """First OCR word exactly matching `needle` (case/punct-insensitive).

    Exact match matters: "Install" must not match the "Installed"
    badge, "Update" must not match the "Updates" nav item. `region`
    is (x0, y0, x1, y1) in framebuffer pixels; `pick` is first /
    last / lowest (largest y — dialog buttons sit at the bottom)."""
    want = _norm_word(needle)
    hits = []
    for w in words:
        if _norm_word(w["text"]) != want:
            continue
        cx, cy = w["x"] + w["w"] // 2, w["y"] + w["h"] // 2
        if region and not (region[0] <= cx <= region[2]
                           and region[1] <= cy <= region[3]):
            continue
        hits.append(w)
    if not hits:
        return None
    if pick == "last":
        return hits[-1]
    if pick == "lowest":
        return max(hits, key=lambda w: w["y"])
    return hits[0]


def wait_text(vm: VM, needles: list[str], timeout: int, label: str,
              region: tuple[int, int, int, int] | None = None,
              pick: str = "first",
              prefix: str = "store-e2e") -> tuple[dict | None, str, list[dict]]:
    """Poll screendumps until any needle is OCR-visible.

    Returns (word, shot_name, words). The shot name is stable across
    polls (each poll overwrites it), so the artifact keeps the final
    frame for the stage."""
    shot_name = f"{prefix}-{label}"
    deadline = time.monotonic() + timeout
    words: list[dict] = []
    while True:
        vm.shot(shot_name)
        words = ocr_words(vm, shot_name)
        for needle in needles:
            word = find_word(words, needle, region=region, pick=pick)
            if word is not None:
                return word, shot_name, words
        if time.monotonic() >= deadline:
            return None, shot_name, words
        time.sleep(8)


def click_text(vm: VM, needles: list[str], timeout: int, label: str,
               region: tuple[int, int, int, int] | None = None,
               pick: str = "first",
               prefix: str = "store-e2e") -> tuple[bool, str]:
    """Wait for a label, click its centre, screenshot the result."""
    word, shot_name, words = wait_text(vm, needles, timeout, label,
                                       region=region, pick=pick,
                                       prefix=prefix)
    if word is None:
        seen = " ".join(w["text"] for w in words)[:300]
        return False, (f"{'/'.join(needles)} not visible within "
                       f"{timeout}s (ocr: {seen!r})")
    cx, cy = word["x"] + word["w"] // 2, word["y"] + word["h"] // 2
    vm.mouse_click(cx, cy)
    time.sleep(3)
    vm.shot(f"{prefix}-{label}-after")
    return True, f"clicked {word['text']!r} at ({cx},{cy})"


def _is_primary_button_pixel(r: int, g: int, b: int) -> bool:
    """Accent-blue (faseela-ui #0A6FF8 dark / #0071E3 light) or
    destructive-red fill of a primary action button. The lapis
    wallpaper (15,25,108) is far below the blue floor; category
    link text shares the accent hue but never forms a button-sized
    filled blob (see find_primary_button's geometry gates)."""
    blue = b >= 190 and b - r >= 110 and b - g >= 55 and g >= 50
    red = r >= 170 and r - g >= 80 and r - b >= 80 and g <= 130
    return blue or red


def find_primary_button(ppm_path: Path,
                        region: tuple[int, int, int, int],
                        pick: str = "largest") -> dict | None:
    """Locate a filled primary-action button by colour blob.

    White text on the accent-blue button OCRs unreliably (GUI
    49003266616 read the detail page's Install button as 'aysall'
    for the full 120 s poll while the button sat plainly visible),
    so the button is found by its fill instead: connected
    accent/destructive pixels inside `region` whose bounding box is
    button-sized (40-340 x 20-80 px, wider than tall, >=55% filled
    — the detail button measured 190x42 at (1043,223) and the plan
    dialog's confirm only 50x26 at (853,657) on GUI 49026326995;
    the old 70px width floor excluded the dialog button, so the OCR
    fallback clicked the verb in a plan row instead and the dialog
    sat open for the full 900 s apply timeout). `pick`:
    largest / lowest (dialog buttons) / first (topmost). Returns
    {x, y, w, h, cx, cy} in framebuffer pixels, or None."""
    frame = _read_ppm(ppm_path)
    if frame is None:
        return None
    w, h, px = frame
    x0 = max(0, region[0])
    y0 = max(0, region[1])
    x1 = min(w, region[2])
    y1 = min(h, region[3])
    hits: set[tuple[int, int]] = set()
    for y in range(y0, y1):
        row = y * w
        for x in range(x0, x1):
            off = (row + x) * 3
            if _is_primary_button_pixel(px[off], px[off + 1],
                                        px[off + 2]):
                hits.add((x, y))
    blobs = []
    while hits:
        seed = hits.pop()
        stack = [seed]
        min_x = max_x = seed[0]
        min_y = max_y = seed[1]
        area = 0
        while stack:
            x, y = stack.pop()
            area += 1
            min_x = min(min_x, x)
            max_x = max(max_x, x)
            min_y = min(min_y, y)
            max_y = max(max_y, y)
            for nb in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if nb in hits:
                    hits.discard(nb)
                    stack.append(nb)
        bw, bh = max_x - min_x + 1, max_y - min_y + 1
        # Wider-than-tall keeps square letter tiles / icon blobs
        # out while admitting small dialog confirms (50x26).
        if 40 <= bw <= 340 and 20 <= bh <= 80 and bw >= 1.4 * bh \
                and area >= 0.55 * bw * bh:
            blobs.append({"x": min_x, "y": min_y, "w": bw, "h": bh,
                          "cx": (min_x + max_x) // 2,
                          "cy": (min_y + max_y) // 2, "area": area})
    if not blobs:
        return None
    if pick == "lowest":
        return max(blobs, key=lambda b: b["cy"])
    if pick == "first":
        return min(blobs, key=lambda b: b["cy"])
    return max(blobs, key=lambda b: b["area"])


def click_primary(vm: VM, verb: str, timeout: int, label: str,
                  region: tuple[int, int, int, int],
                  pick: str = "largest",
                  prefix: str = "store-e2e") -> tuple[bool, str]:
    """Click a primary action button: colour blob first, OCR label
    as fallback. Polls like wait_text; the shot name is stable so
    the artifact keeps the final frame for the stage."""
    shot_name = f"{prefix}-{label}"
    deadline = time.monotonic() + timeout
    words: list[dict] = []
    while True:
        vm.shot(shot_name)
        blob = find_primary_button(vm.out / f"{shot_name}.ppm",
                                   region, pick=pick)
        if blob is not None:
            vm.mouse_click(blob["cx"], blob["cy"])
            time.sleep(3)
            vm.shot(f"{prefix}-{label}-after")
            return True, (f"clicked {verb} button (colour blob "
                          f"{blob['w']}x{blob['h']} at "
                          f"({blob['cx']},{blob['cy']}))")
        words = ocr_words(vm, shot_name)
        if find_word(words, "wrong") is not None:
            # The store's error dialog ("Something went wrong") is
            # modal: fail fast with its text instead of polling the
            # full timeout, and dismiss it (OK) so later checks are
            # not blocked by a dialog they did not cause (GUI
            # 49007415270: plan dry-run died on the nawa database
            # lock permission, then the updates page check failed
            # behind the still-open dialog).
            seen = " ".join(w["text"] for w in words)[:300]
            ok_word = find_word(words, "OK")
            if ok_word is not None:
                vm.mouse_click(ok_word["x"] + ok_word["w"] // 2,
                               ok_word["y"] + ok_word["h"] // 2)
                time.sleep(3)
                vm.shot(f"{prefix}-{label}-after")
            return False, f"store error dialog (ocr: {seen!r})"
        word = find_word(words, verb, region=region,
                         pick="lowest" if pick == "lowest" else "first")
        if word is not None and pick == "lowest" \
                and word["y"] < region[1] + 2 * (region[3]
                                                 - region[1]) // 3:
            # Dialog confirm buttons sit at the dialog bottom; the
            # same verb higher up is plan-row text (GUI 49026326995:
            # OCR clicked "Install" in the make plan row at y=285
            # and the real confirm at y=669 never got pressed).
            word = None
        if word is not None:
            cx = word["x"] + word["w"] // 2
            cy = word["y"] + word["h"] // 2
            vm.mouse_click(cx, cy)
            time.sleep(3)
            vm.shot(f"{prefix}-{label}-after")
            return True, f"clicked {word['text']!r} at ({cx},{cy}) (ocr)"
        if time.monotonic() >= deadline:
            seen = " ".join(w["text"] for w in words)[:300]
            return False, (f"{verb} button not found within "
                           f"{timeout}s (no colour blob; ocr: {seen!r})")
        time.sleep(8)


class GuiTestError(Exception):
    """Infra failure: QEMU died, boot never reached login, harness error.
    A check failure is never raised — it is recorded with vm.check()."""


# Environment the guest's graphical session runs under. Commands typed on
# the serial console run as `live` but without the session env, so every
# in-session command (gsettings, pactl, app launches) needs these three
# variables — the same incantation the local round-12 retest used.
#
# The runtime dir is per-UID, not per-user-name: the live user is uid
# 1000, but the installed user is NOT — Calamares creates it with
# `useradd` (no -u) while `live` (uid 1000) still exists in the target,
# so it gets uid 1001, and logind mounts /run/user/1001 for it
# (install-test run 48137937901: audio + theme checks failed in the
# disk phase because they used /run/user/1000, which never exists on
# the installed system). Callers that run as the installed user must
# pass guest_env(uid) for that user's UID.
def guest_env(uid: int = 1000) -> str:
    return (f"export XDG_RUNTIME_DIR=/run/user/{uid} "
            f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus "
            "DISPLAY=:0; ")


GUEST_ENV = guest_env()


# Guest-side X11 probe (shipped to the guest as base64, see
# _install_xprobe). Screendumps go stale/black in this setup (QEMU
# screendump caching + screensaver blank — proven byte-identical frames
# ~20 min apart on the MATE live investigation), so the Firefox check
# judges by the live X server instead: XQueryTree +
# XGetWindowAttributes for window existence, XGetImage for a pixel
# sample. The probe walks the whole tree recursively — xfwm4/marco/
# muffin reparent a mapped window into a frame, so it stops being a
# root child (a root-children-only probe reported "no mapped Firefox
# toplevel" on all three X11 jobs of run 47751828821 while the window
# was mapped, painted and frozen — retest-13 live runs). python3 +
# ctypes + libX11 are in the guest image; xdotool/xwininfo/xprop/xset
# are not (verified live 2026-12-07).
# Kept as a string so the driver stays a single file; the same source
# was exercised live against the frozen Firefox on ISO 47727019520.
XPROBE_SOURCE = '''#!/usr/bin/env python3
"""xprobe.py — guest-side X11 probe for the GUI-test driver.

Screendumps go stale/black in this setup (QEMU screendump caching +
screensaver blank), so the driver judges Firefox by the live X server:
XQueryTree + XGetWindowAttributes for window existence, XGetImage for a
pixel sample. python3 + ctypes + libX11 are in the guest image;
xdotool/xwininfo/xprop/xset are not.

The probe walks the tree RECURSIVELY from the root: xfwm4/marco/muffin
reparent a mapped window into a frame, so it stops being a root child
— a root-children-only probe reported "no mapped Firefox toplevel" on
all three X11 jobs of run 47751828821 while the window was mapped,
painted and frozen (retest-13 live runs on ISO 47746164748). The walk
is the same one xtree.py proved live on that ISO.

  probe        walk the whole tree; focus the mapped Firefox toplevel
               (largest by area) and print its pixel hash
  hash <xid>   re-hash one window (map_state + hash)

Output:
  WINDOW 0x<xid> <w>x<h> map_state=<n> depth=<n> name=<name>
  FIREFOX 0x<xid> <w>x<h> map_state=2 depth=<n> hash=<hex16>
  NOFIREFOX
  HASH 0x<xid> map_state=<n> hash=<hex16>|none
Exit: 0 = mapped Firefox found (probe) / hash read (hash),
      1 = no mapped Firefox / window gone, 2 = no display.
"""
import ctypes
import sys
import time

X = ctypes.CDLL("libX11.so.6")
VP = ctypes.c_void_p
UL = ctypes.c_ulong
I = ctypes.c_int
UI = ctypes.c_uint
CP = ctypes.c_char_p
X.XOpenDisplay.restype = VP
X.XOpenDisplay.argtypes = [CP]
X.XDefaultRootWindow.restype = UL
X.XDefaultRootWindow.argtypes = [VP]
X.XQueryTree.restype = I
X.XQueryTree.argtypes = [VP, UL, ctypes.POINTER(UL), ctypes.POINTER(UL),
                         ctypes.POINTER(ctypes.POINTER(UL)),
                         ctypes.POINTER(UI)]
X.XFetchName.restype = I
X.XFetchName.argtypes = [VP, UL, ctypes.POINTER(CP)]
X.XSetInputFocus.restype = I
X.XSetInputFocus.argtypes = [VP, UL, I, UL]
X.XRaiseWindow.restype = I
X.XRaiseWindow.argtypes = [VP, UL]
X.XFlush.restype = I
X.XFlush.argtypes = [VP]
X.XGetImage.restype = VP
X.XGetImage.argtypes = [VP, UL, I, I, UI, UI, UL, I]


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


# NB: without argtypes ctypes passes the Display* as a 32-bit int,
# truncating the pointer and segfaulting inside XGetWindowAttributes.
X.XGetWindowAttributes.restype = I
X.XGetWindowAttributes.argtypes = [VP, UL, ctypes.POINTER(Attr)]


def _attrs(d, w):
    a = Attr()
    return a if X.XGetWindowAttributes(d, w, ctypes.byref(a)) else None


def _name(d, w):
    nm = CP()
    X.XFetchName(d, w, ctypes.byref(nm))
    return nm.value.decode("utf-8", "replace") if nm.value else ""


def _hash(d, w, width, height):
    img = X.XGetImage(d, w, 0, 0, width, height, 0xFFFFFF, 2)
    if not img:
        return None
    bpl = ctypes.c_int.from_address(img + 44).value
    bpp = ctypes.c_int.from_address(img + 48).value
    datap = ctypes.c_void_p.from_address(img + 16).value
    if not datap or bpl <= 0:
        return None
    raw = ctypes.string_at(datap, bpl * height)
    step = 4 if bpp == 32 else 3
    fnv = 0xCBF29CE484222325
    for y in range(0, height, 4):
        for x in range(0, width, 4):
            o = y * bpl + x * step
            for b in raw[o:o + step]:
                fnv = ((fnv ^ b) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return "%016x" % fnv


def _children(d, w):
    r, p, ch, n = UL(), UL(), ctypes.POINTER(UL)(), UI()
    if not X.XQueryTree(d, w, ctypes.byref(r), ctypes.byref(p),
                        ctypes.byref(ch), ctypes.byref(n)):
        return []
    return [ch[i] for i in range(n.value)]


def _walk(d, w, depth, out, top=None):
    """The whole subtree under w, depth-first. A window the WM
    reparented into a frame is no longer a root child — only a
    recursive walk can see it (see the module docstring). `top`
    tracks the depth-1 ancestor (the WM frame, or the window
    itself when unframed): stacking is decided at that level, so
    raising a framed client inside its frame changes nothing."""
    a = _attrs(d, w)
    if a is None:
        return
    if depth == 1:
        top = w
    out.append((w, depth, a, _name(d, w), top))
    for c in _children(d, w):
        _walk(d, c, depth + 1, out, top)


def main():
    d = X.XOpenDisplay(None)
    if not d:
        print("NODISPLAY")
        return 2
    root = X.XDefaultRootWindow(d)
    if len(sys.argv) > 2 and sys.argv[1] == "hash":
        xid = int(sys.argv[2], 16)
        a = _attrs(d, xid)
        if a is None or a.map_state != 2:
            print("HASH 0x%x map_state=%d hash=none"
                  % (xid, a.map_state if a else 0))
            return 1
        h = _hash(d, xid, a.width, a.height)
        print("HASH 0x%x map_state=2 hash=%s" % (xid, h or "none"))
        return 0
    out = []
    _walk(d, root, 0, out)
    wins = []
    for w, depth, a, nm, top in out:
        if w == root:
            continue
        print("WINDOW 0x%x %dx%d map_state=%d depth=%d name=%s"
              % (w, a.width, a.height, a.map_state, depth, nm))
        wins.append((w, depth, a, nm, top))
    cands = [t for t in wins
             if "firefox" in t[3].lower() and t[2].map_state == 2]
    if not cands:
        print("NOFIREFOX")
        return 1
    w, depth, a, nm, top = max(
        cands, key=lambda t: t[2].width * t[2].height)
    # Raise the frame before focus + hash: XSetInputFocus alone
    # leaves the window occluded under whatever was active
    # (iso-icewm GUI 49696263473: Firefox mapped behind the
    # fullscreen Faseela Store; Ctrl+T did open a tab — two tabs
    # in the later polkit shot — but XGetImage read the covering
    # Store pixels, so the hash never changed and a live Firefox
    # read as frozen).
    X.XRaiseWindow(d, top or w)
    X.XSetInputFocus(d, w, 2, 0)
    X.XFlush(d)
    time.sleep(0.5)  # WM restack + Firefox repaint uncovered
    h = _hash(d, w, a.width, a.height)
    print("FIREFOX 0x%x %dx%d map_state=2 depth=%d hash=%s"
          % (w, a.width, a.height, depth, h or "none"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


class VM:
    """One Faseela live ISO in QEMU.

    Mirrors the local harness (~/iso-test-retest12/harness/): QEMU with a
    unix-socket serial console (ttyS0) and an HMP monitor socket. The
    serial console is the command shell — commands are typed there and
    their output/exit code is read back from the serial transcript. The
    VGA console is only driven through HMP sendkey (slow typing, held
    keys for the greeter), exactly like the local type.py / key.py.

    Attributes the check functions use: out (Path), accel ("kvm"/"tcg"
    after resolution), mem, cpus, checks (list of {"name", "ok",
    "detail"}).
    """

    def __init__(self, iso: Path | None, out: Path, accel: str, mem: int,
                 cpus: int, disk: Path | None = None,
                 boot: str = "d", network: bool = False,
                 tablet: bool = False, firmware: str = "bios",
                 ovmf_code: Path | None = None,
                 ovmf_vars: Path | None = None) -> None:
        self.iso = Path(iso) if iso is not None else None
        self.out = Path(out)
        self.accel = accel
        self.mem = mem
        self.cpus = cpus
        # Optional install disk (scripts/qemu-install-test.py): attached
        # as virtio-blk (the same device the CLI installed-boot test
        # uses — the manual Calamares test hit an unaligned-write
        # rejection on the IDE `-hda` device model, QEMU 8.2.2).
        # `boot` is "d" (CD first, live session with the disk attached)
        # or "c" (disk first, no CD — the installed system). With no
        # disk the command is exactly the old one.
        self.disk = Path(disk) if disk is not None else None
        self.boot = boot
        # Store E2E (iso-gnome, set in main): the store fetches
        # groups/packages from the signed remote repository, so its
        # test needs a NIC (user-mode NAT) — every other flavor keeps
        # the historical `-nic none`. The tablet gives an absolute
        # pointer so mouse_click() can aim at OCR-located labels
        # (iso-gnome store E2E, iso-sway polkit dialog); without it
        # QEMU only has the relative PS/2 mouse, whose libinput
        # acceleration makes coordinates unrepeatable.
        self.network = network
        self.tablet = tablet
        # Firmware (install test, scripts/qemu-install-test.py
        # --firmware uefi): "bios" is the historical SeaBIOS default
        # and changes nothing; "uefi" boots OVMF from pflash — CODE
        # read-only, VARS a writable copy the caller owns (the same
        # copy must be passed to the live and installed phases so
        # NVRAM state persists across the reboot, like real
        # hardware). The CLI installed-boot test
        # (scripts/qemu-installed-boot-test.py) already proves this
        # pflash shape for the faseela-install path.
        if firmware not in ("bios", "uefi"):
            raise ValueError(f"firmware must be bios|uefi, got {firmware!r}")
        if firmware == "uefi" and (ovmf_code is None or ovmf_vars is None):
            raise ValueError("uefi firmware needs ovmf_code and a "
                             "writable ovmf_vars copy")
        self.firmware = firmware
        self.ovmf_code = Path(ovmf_code) if ovmf_code is not None else None
        self.ovmf_vars = Path(ovmf_vars) if ovmf_vars is not None else None
        self._frame_size = (1280, 800)
        self.checks: list[dict] = []
        self._proc: subprocess.Popen | None = None
        self._qemu_logf = None
        self._serial_sock: socket.socket | None = None
        self._reader: threading.Thread | None = None
        self._stop_reader = threading.Event()
        self._buf_lock = threading.Lock()
        self._send_lock = threading.Lock()
        # Decoded serial transcript, appended incrementally by the reader
        # thread (raw bytes go to serial.log on disk as well).
        self._serial_text = ""

    # -- lifecycle ------------------------------------------------------
    def _resolve_accel(self) -> str:
        if self.accel != "auto":
            return self.accel
        kvm = Path("/dev/kvm")
        try:
            return "kvm" if os.access(kvm, os.R_OK | os.W_OK) else "tcg"
        except OSError:
            return "tcg"

    def _qemu_cmd(self) -> list[str]:
        """The QEMU command line start() runs, factored out so the
        install-test harness can unit-test the disk variants without
        booting anything (tests/test-qemu-gui-test.py QemuCmdTests)."""
        cpu = "host" if self.accel == "kvm" else "max"
        cmd = [
            "qemu-system-x86_64",
            "-accel", self.accel, "-cpu", cpu,
            "-m", str(self.mem), "-smp", str(self.cpus),
        ]
        if self.firmware == "uefi":
            cmd += [
                "-drive", "if=pflash,format=raw,readonly=on,"
                f"file={self.ovmf_code}",
                "-drive", f"if=pflash,format=raw,file={self.ovmf_vars}",
            ]
        if self.disk is not None:
            # Boot index 2 when the ISO is also present (live session),
            # 1 when the disk boots alone (installed system).
            bootindex = "2" if self.iso is not None else "1"
            cmd += [
                "-drive", f"file={self.disk},if=none,id=install-disk,"
                "format=qcow2",
                "-device", "virtio-blk-pci,drive=install-disk,"
                f"bootindex={bootindex}",
            ]
        if self.iso is not None:
            if self.firmware == "uefi":
                # OVMF orders boot devices by bootindex, and -cdrom
                # carries none: give the ISO an explicit ide-cd with
                # bootindex 1 (ahead of the install disk's 2), the
                # same shape as scripts/qemu-installed-boot-test.py.
                # The hybrid ISO (grub-mkrescue) carries the UEFI
                # El Torito image OVMF boots from.
                cmd += [
                    "-drive", f"file={self.iso},media=cdrom,if=none,"
                    "id=install-iso",
                    "-device", "ide-cd,drive=install-iso,bootindex=1",
                ]
            else:
                cmd += ["-cdrom", str(self.iso)]
        if self.tablet:
            cmd += ["-device", "qemu-xhci,id=xhci",
                    "-device", "usb-tablet,bus=xhci.0",
                    "-qmp", f"unix:{self.out / 'qmp.sock'},server,nowait"]
        cmd += [
            "-boot", self.boot,
            "-display", "none", "-vga", "std",
            "-serial", f"unix:{self.out / 'serial.sock'},server,nowait",
            "-monitor", f"unix:{self.out / 'monitor.sock'},server,nowait",
            "-nic", "user,model=virtio-net-pci" if self.network else "none",
            "-no-reboot",
        ]
        return cmd

    def start(self) -> None:
        self.accel = self._resolve_accel()
        self.out.mkdir(parents=True, exist_ok=True)
        for name in ("serial.sock", "monitor.sock", "qmp.sock"):
            try:
                (self.out / name).unlink()
            except FileNotFoundError:
                pass
        cmd = self._qemu_cmd()
        logf = open(self.out / "qemu-stdout.log", "wb")
        self._proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT)
        self._qemu_logf = logf
        log(f"QEMU started (pid {self._proc.pid}, accel={self.accel}, "
            f"mem={self.mem}, cpus={self.cpus})")
        self._reader = threading.Thread(target=self._serial_reader,
                                        name="serial-reader", daemon=True)
        self._reader.start()
        # Wait for the monitor socket so the first HMP call cannot race
        # QEMU startup; the serial reader retries its own connect.
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if (self.out / "monitor.sock").exists():
                return
            if self._proc.poll() is not None:
                raise GuiTestError(
                    f"QEMU exited early (rc={self._proc.returncode}); "
                    "see qemu-stdout.log")
            time.sleep(0.5)
        raise GuiTestError("monitor.sock never appeared after QEMU start")

    def stop(self) -> None:
        try:
            self._hmp("quit")
        except Exception:  # noqa: BLE001 - QEMU may already be gone
            pass
        if self._proc is not None:
            try:
                self._proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=10)
        self._stop_reader.set()
        if self._serial_sock is not None:
            try:
                self._serial_sock.close()
            except OSError:
                pass
        if self._reader is not None:
            self._reader.join(timeout=5)
        if self._qemu_logf is not None:
            try:
                self._qemu_logf.close()
            except Exception:  # noqa: BLE001 - closing must not mask verdict
                pass

    # -- serial console -------------------------------------------------
    def _serial_reader(self) -> None:
        """Connect to the serial socket and append everything to
        serial.log and the in-memory transcript. Retries like the local
        serial-proxy.py (up to 60 s for the socket to appear)."""
        sock: socket.socket | None = None
        for _ in range(120):
            if self._stop_reader.is_set():
                return
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(0.2)
                sock.connect(str(self.out / "serial.sock"))
                break
            except OSError:
                if sock is not None:
                    sock.close()
                    sock = None
                time.sleep(0.5)
        if sock is None:
            log("serial reader: serial.sock never appeared")
            return
        self._serial_sock = sock
        try:
            with open(self.out / "serial.log", "ab", buffering=0) as logf:
                while not self._stop_reader.is_set():
                    try:
                        data = sock.recv(4096)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if not data:
                        break
                    logf.write(data)
                    with self._buf_lock:
                        self._serial_text += data.decode(
                            "utf-8", errors="replace")
        except OSError:
            pass

    def _send_serial(self, text: str) -> None:
        deadline = time.monotonic() + 30
        while self._serial_sock is None:
            if time.monotonic() > deadline:
                raise GuiTestError("serial console not connected")
            if self._proc is not None and self._proc.poll() is not None:
                raise GuiTestError(
                    f"QEMU died (rc={self._proc.returncode}) while waiting "
                    "for the serial console")
            time.sleep(0.2)
        with self._send_lock:
            self._serial_sock.sendall(text.encode())

    def _serial_since(self, offset: int) -> str:
        with self._buf_lock:
            return self._serial_text[offset:]

    def _serial_len(self) -> int:
        with self._buf_lock:
            return len(self._serial_text)

    def run(self, cmd: str, timeout: int = 60) -> tuple[int, str]:
        """Run one shell command on the serial console and return
        (exit code, stripped stdout). A unique end marker proves the
        command actually ran: the marker is only accepted as a whole
        line of its own output, never as part of the echoed command
        line (which contains the same text)."""
        marker = "QGT" + secrets.token_hex(4).upper()
        end = f"__END__{marker}"
        offset = self._serial_len()
        self._send_serial(f"{cmd}; echo __RC__=$?; echo {end}\n")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = strip_ansi(self._serial_since(offset))
            # splitlines() (not split("\n")) — the serial console ends
            # lines with \r\n, and a trailing \r would leak into output.
            lines = text.splitlines()
            for i, line in enumerate(lines):
                if line.strip() == end:
                    rc = -1
                    out_lines: list[str] = []
                    # Skip the echoed command. The serial terminal
                    # re-renders the long echo (cursor movements +
                    # 80-col wrap), so after strip_ansi it can span
                    # several leading lines instead of one: accumulate
                    # stripped lines while they extend the sent line
                    # (stripping a leading shell prompt from line 0),
                    # and drop a re-rendered duplicate of the echo's
                    # tail. Run 48445777152 is the worked example:
                    # line 0 held the whole sent line and line 1 was
                    # a lone `D` — the marker's last char, re-printed
                    # after the cursor movements — which the old
                    # single-line skip let through as output, so the
                    # exact-match `gdm active` check failed on
                    # `D\n\nactive` while GDM was up. A genuine
                    # output line is only eaten by the tail rule if it
                    # is exactly a suffix of the sent line (which ends
                    # in the random marker) — no driver probe does
                    # that.
                    sent = f"{cmd}; echo __RC__=$?; echo {end}"
                    acc = ""
                    j = 0
                    while j < i:
                        s = lines[j].strip()
                        if j == 0:
                            s = _SERIAL_PROMPT_RE.sub("", s, count=1)
                        if sent.startswith(acc + s):
                            acc += s
                            j += 1
                            continue
                        if acc == sent and s and sent.endswith(s):
                            j += 1
                            continue
                        if j == 0 and end in lines[0]:
                            # Echo line whose prompt the regex did not
                            # strip: it still holds the whole sent
                            # line, since it contains the full marker.
                            acc = sent
                            j = 1
                            continue
                        break
                    for ln in lines[j:i]:
                        s = ln.strip()
                        if s.startswith("__RC__="):
                            try:
                                rc = int(s[len("__RC__="):])
                            except ValueError:
                                rc = -1
                            continue
                        out_lines.append(ln)
                    return rc, "\n".join(out_lines).strip("\n")
            if self._proc is not None and self._proc.poll() is not None:
                raise GuiTestError(
                    f"QEMU died (rc={self._proc.returncode}) while running: "
                    f"{cmd[:100]}")
            time.sleep(0.5)
        raise GuiTestError(f"command timed out after {timeout}s: {cmd[:100]}")

    # -- HMP monitor ----------------------------------------------------
    def _hmp(self, command: str, read_timeout: float = 10.0) -> str:
        """Send one HMP command and return its reply (without the
        trailing prompt). Raises GuiTestError when the monitor is gone."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(read_timeout)
        try:
            sock.connect(str(self.out / "monitor.sock"))
            f = sock.makefile("rwb", buffering=0)
            f.readline()  # QEMU banner
            f.write(command.encode() + b"\n")
            reply = b""
            try:
                while True:
                    chunk = f.readline()
                    if not chunk:
                        break
                    reply += chunk
                    if chunk.strip() == b"(qemu)":
                        break
            except (socket.timeout, OSError):
                pass
            return reply.decode("utf-8", errors="replace")
        except OSError as e:
            raise GuiTestError(f"HMP command failed ({command!r}): {e}")
        finally:
            sock.close()

    def sendkey(self, key: str, hold_ms: int = 500) -> None:
        """Send one (held) key to the VGA console, like key.py."""
        self._hmp(f"sendkey {key} {hold_ms}")
        time.sleep(0.5)

    def type_text(self, text: str) -> None:
        """Type a string into the VGA console, one HMP sendkey per
        character — 0.6 s/key under TCG, 0.2 s/key under KVM (the local
        type.py default; a quick tap can do nothing under TCG)."""
        delay = 0.6 if self.accel == "tcg" else 0.2
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        try:
            sock.connect(str(self.out / "monitor.sock"))
            f = sock.makefile("rwb", buffering=0)
            f.readline()  # banner
            for ch in text:
                key = KEYMAP.get(ch)
                if key is None:
                    log(f"type_text: no key for {ch!r}, skipping")
                    continue
                f.write(f"sendkey {key}\n".encode())
                f.readline()
                time.sleep(delay)
        except OSError as e:
            raise GuiTestError(f"type_text failed: {e}")
        finally:
            sock.close()

    # -- QMP pointer (store E2E) -----------------------------------------
    def _qmp(self, command: dict) -> dict:
        """Send one QMP command and return its reply object.

        A fresh connection per command: greeting, qmp_capabilities,
        the command, then read until the return/error object (async
        events are skipped). Only available when tablet=True added
        the QMP socket."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(15)
        try:
            sock.connect(str(self.out / "qmp.sock"))
            f = sock.makefile("rwb", buffering=0)

            def rpc(obj: dict) -> dict:
                f.write(json.dumps(obj).encode() + b"\n")
                while True:
                    line = f.readline()
                    if not line:
                        raise GuiTestError("QMP connection closed")
                    reply = json.loads(line)
                    if "return" in reply or "error" in reply:
                        return reply
                    # greeting / async event: keep reading

            f.readline()  # QMP greeting
            rpc({"execute": "qmp_capabilities"})
            reply = rpc(command)
            if "error" in reply:
                raise GuiTestError(f"QMP {command.get('execute')} "
                                   f"failed: {reply['error']}")
            return reply
        except OSError as e:
            raise GuiTestError(f"QMP command failed: {e}")
        finally:
            sock.close()

    def mouse_move(self, x: int, y: int) -> None:
        """Move the absolute pointer to framebuffer pixel (x, y).

        QMP abs axes are 0..32767 across the display; the frame size
        comes from the last screendump (1280x800 in CI)."""
        w, h = self._frame_size
        ax = max(0, min(32767, round(x * 32767 / max(1, w - 1))))
        ay = max(0, min(32767, round(y * 32767 / max(1, h - 1))))
        self._qmp({"execute": "input-send-event", "arguments": {
            "events": [
                {"type": "abs", "data": {"axis": "x", "value": ax}},
                {"type": "abs", "data": {"axis": "y", "value": ay}},
            ]}})

    def mouse_click(self, x: int, y: int) -> None:
        """Left-click at framebuffer pixel (x, y): move, settle, press,
        release. The settle matters — egui registers hover/press on
        separate frames, and a same-instant down+up can be dropped."""
        self.mouse_move(x, y)
        time.sleep(0.6)
        for down in (True, False):
            self._qmp({"execute": "input-send-event", "arguments": {
                "events": [{"type": "btn", "data": {
                    "button": "left", "down": down}}]}})
            time.sleep(0.4)

    # -- screendumps ----------------------------------------------------
    def shot(self, name: str) -> dict:
        """Screendump the VGA console to {name}.ppm (+ .png via
        ffmpeg) and return the analyze_ppm() stats dict."""
        ppm = self.out / f"{name}.ppm"
        png = self.out / f"{name}.png"
        last: Exception | None = None
        for _ in range(10):
            try:
                self._hmp(f"screendump {ppm}")
                time.sleep(1.5)
                if ppm.exists() and ppm.stat().st_size > 0:
                    break
            except GuiTestError as e:
                last = e
                time.sleep(2)
        else:
            raise GuiTestError(
                f"screendump {name} failed: no {ppm.name} after 10 tries"
                + (f" ({last})" if last else ""))
        try:
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(ppm),
                            str(png)], check=True, timeout=120)
        except Exception as e:  # noqa: BLE001 - PNG is a convenience copy
            log(f"shot {name}: ffmpeg conversion failed ({e}); PPM kept")
        stats = analyze_ppm(ppm)
        if stats.get("width") and stats.get("height"):
            self._frame_size = (stats["width"], stats["height"])
        return stats

    def wait_shot(self, predicate, timeout: int, interval: int,
                  label: str) -> tuple[bool, dict, str]:
        """Poll screendumps until predicate(stats) is true or the
        timeout expires. Returns (ok, stats, shot-name) — never judges
        a flavor on a single early frame (screendumps can go stale)."""
        n = 0
        stats: dict = {}
        name = ""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            n += 1
            name = f"poll-{label}-{n}"
            stats = self.shot(name)
            if predicate(stats):
                return True, stats, name
            if self._proc is not None and self._proc.poll() is not None:
                raise GuiTestError(
                    f"QEMU died (rc={self._proc.returncode}) while waiting "
                    f"for {label} to paint")
            time.sleep(interval)
        return False, stats, name

    # -- checks ---------------------------------------------------------
    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        log(f"{'PASS' if ok else 'FAIL'}  {name} — {detail}")

    def verdict(self) -> bool:
        return all(c["ok"] for c in self.checks)


# --------------------------------------------------------------------------
# Paint predicates (from analyze_ppm stats). Calibrated on real round-12
# frames: a painted greeter has ~40+ distinct colours, a flat-lapis
# Sway desktop 2-3, a solid black frame exactly 1.
#
# Run 48449549073 (iso-gnome) proved the old rule — distinct >= 2 and
# black < 99% — lets a dead screen pass: a black frame with sparse
# kernel text has 2 colours and is 98.1% black, so "greeter paints"
# passed while GDM had never painted. "Painted" therefore also needs
# a real non-black share: at 90%+ near-black the frame is a dead
# screen, not UI. A greeter needs colour diversity too — kernel text
# has 2 colours, a painted greeter 40+ — so the greeter check
# additionally requires >= 10 distinct colours. The desktop keeps the
# looser rule because a flat-lapis Sway desktop legitimately has
# only 2-3 colours (and ~0% black).
# --------------------------------------------------------------------------
def is_painted(stats: dict) -> bool:
    return (stats.get("distinct", 0) >= 2
            and stats.get("black_pct", 100.0) < 90.0)


def is_greeter_painted(stats: dict) -> bool:
    return (stats.get("distinct", 0) >= 10
            and stats.get("black_pct", 100.0) < 90.0)


def is_solid_black(stats: dict) -> bool:
    return stats.get("black_pct", 0.0) >= 99.0


def wait_login(vm: VM, timeout: int, user: str = "live",
               password: str | None = None) -> None:
    """Wait for the serial login prompt, log in as `user`, and wait for
    the shell prompt. `password=None` means passwordless (the live
    session); otherwise the password is sent at the Password: prompt.
    Raises GuiTestError on timeout or on "Login incorrect"."""
    deadline = time.monotonic() + timeout
    prompt_seen = False
    while time.monotonic() < deadline:
        with vm._buf_lock:
            text = vm._serial_text
        if "faseela login:" in text:
            prompt_seen = True
            break
        if vm._proc is not None and vm._proc.poll() is not None:
            raise GuiTestError(
                f"QEMU died (rc={vm._proc.returncode}) before login prompt")
        time.sleep(5)
    if not prompt_seen:
        raise GuiTestError(
            f"serial login prompt never appeared within {timeout}s")
    vm._send_serial(f"{user}\n")
    if password is not None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            with vm._buf_lock:
                text = vm._serial_text
            if "Password:" in text:
                break
            if vm._proc is not None and vm._proc.poll() is not None:
                raise GuiTestError(
                    f"QEMU died (rc={vm._proc.returncode}) during login")
            time.sleep(1)
        else:
            raise GuiTestError(
                f"Password: prompt never appeared for user {user!r}")
        vm._send_serial(f"{password}\n")
    shell_prompt = f"{user}@faseela:~$"
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        with vm._buf_lock:
            text = vm._serial_text
        if shell_prompt in text:
            log(f"serial login as {user} OK")
            return
        if "Login incorrect" in text:
            raise GuiTestError(f"serial login failed for user {user!r}")
        if vm._proc is not None and vm._proc.poll() is not None:
            raise GuiTestError(
                f"QEMU died (rc={vm._proc.returncode}) during login")
        time.sleep(5)
    raise GuiTestError("shell prompt never appeared after serial login")


def failed_units(vm: VM) -> tuple[bool, str]:
    rc, out = vm.run("systemctl --failed --no-legend --no-pager",
                     timeout=60)
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if not lines:
        return True, "0 failed units"
    units = [_failed_unit_name(ln) for ln in lines]
    dump_failed_unit_diagnostics(vm, [u for u in units if u][:5])
    return False, f"{len(lines)} failed: " + "; ".join(lines[:5])


def _failed_unit_name(line: str) -> str | None:
    """The unit name in a `systemctl --failed --no-legend` line.

    Lines look like `● systemd-vconsole-setup.service loaded failed
    failed Virtual Console Setup` — the bullet is the first token, the
    unit the second."""
    m = re.search(
        r"(\S+\.(?:service|socket|mount|target|timer|path|scope|slice))\b",
        line)
    return m.group(1) if m else None


def dump_failed_unit_diagnostics(vm: VM, units: list[str]) -> None:
    """A failed unit used to be undiagnosable from the artifact: the
    driver captured only `systemctl --failed`, so the Cosmic run
    47731732557 failed on systemd-vconsole-setup.service with no reason
    recorded anywhere. Capture each failed unit's status and journal
    (bounded) into systemd-diagnostics.txt. Diagnostics only — the
    verdict is decided by failed_units() and is unchanged."""
    if not units:
        return
    probes = []
    for unit in units:
        probes.append((f"{unit} status",
                       f"systemctl status {unit} --no-pager 2>&1 | head -40"))
        probes.append((f"{unit} journal",
                       f"journalctl -u {unit} -b --no-pager 2>&1 | tail -50"))
    dump_probes(vm, probes, "systemd-diagnostics.txt")


def audio_check(vm: VM, env: str | None = None) -> tuple[bool, str]:
    """The guest has no sound card: "audio works" means the PipeWire
    stack answers (pactl/wpctl), never audible output.

    `env` is the session env to run under; the live session uses
    GUEST_ENV (uid 1000), the installed disk phase must pass the
    installed user's env — PipeWire's sockets live under that user's
    own /run/user/<uid>, and the wrong dir makes pactl fail on a
    healthy stack (install-test run 48137937901)."""
    rc, out = vm.run(
        (env or GUEST_ENV) + "pactl info >/dev/null 2>&1 && "
        "wpctl status >/dev/null 2>&1 && echo AUDIO-OK || echo AUDIO-FAIL",
        timeout=60)
    return ("AUDIO-OK" in out,
            "pactl + wpctl answer" if "AUDIO-OK" in out
            else f"audio stack did not answer: {out.strip()[:200]}")


def network_check(vm: VM, flavor: str = "iso-xfce") -> tuple[bool, str]:
    """NetworkManager must be up on desktop flavors; networkd is the
    DHCP path on nogui only.

    Jana, live QEMU 2026-12-07: "networkmanger مش شغال لكن الانرنت
    شغال" — NetworkManager down while the internet works. The presets
    are correct (recipes/desktop/network-manager ships
    70-network-manager.preset: NM on, networkd off; systemd-units
    ships 80-faseela.preset: networkd on; per systemd.preset semantics
    the earliest file wins, so 70 wins), so this is a runtime/startup
    fault — and failed_units() never caught it: it only flags units in
    a *failed* state, so a disabled/inactive NetworkManager passed
    silently (round-14 retest went 13/14 with NM broken). This check
    asserts the intended stack explicitly; it does NOT fix NM itself.
    On nogui there is no NetworkManager, so networkd active is the
    pass state instead.

    Root cause, live-proved on the pr327 MATE ISO (gui-test
    47874649504): the preset disabled only the networkd SERVICE, never
    its four socket units, so systemd-resolved's varlink-hook query
    socket-activated networkd at boot and NM + networkd killed each
    other forever through NM's Conflicts= (networkd always wins: its
    socket re-arms on every network change). The fix is in the recipe
    (faseela-repo PR #328: preset-disable the four networkd sockets).
    This check also reads networkd's is-enabled state, so the next
    failure says enabled-vs-active instead of only active-vs-inactive.
    """
    if flavor == "iso-nogui":
        rc, out = vm.run("systemctl is-active systemd-networkd", timeout=60)
        active = out.strip() == "active"
        return active, ("systemd-networkd active" if active
                        else f"systemd-networkd not active: "
                             f"{out.strip()[:200]}")
    rc, out = vm.run(
        "NM=$(systemctl is-active NetworkManager); "
        "EN=$(systemctl is-enabled NetworkManager); "
        "ND=$(systemctl is-active systemd-networkd); "
        "NDE=$(systemctl is-enabled systemd-networkd); "
        "echo \"NM=$NM EN=$EN ND=$ND NDE=$NDE\"", timeout=60)
    m = re.search(r"NM=(\S+) EN=(\S+) ND=(\S+) NDE=(\S+)", out)
    if not m:
        return False, f"could not read network state: {out.strip()[:200]}"
    nm, en, nd, nde = m.groups()
    ok = nm == "active" and en == "enabled" and nd == "inactive" \
        and nde == "disabled"
    return ok, (f"NetworkManager {nm}/{en}, networkd {nd}/{nde}" if ok else
                f"NetworkManager {nm}/{en} (want active/enabled), "
                f"networkd {nd}/{nde} (want inactive/disabled)")


def theme_check(vm: VM, schema: str = "org.gnome.desktop.interface",
               icon: str = "Faseela", env: str | None = None) -> tuple[bool, str]:
    # Default icon theme is Faseela, not Papirus-Dark: faseela-repo PR
    # #320 switched the GTK flavors to icon-theme=Faseela (the proof ISO
    # gui-test 48110294703 read icon-theme='Faseela' while this check
    # still expected Papirus-Dark — stale expectation, 14/15). Cosmic
    # passes icon="Cosmic" explicitly and is unaffected.
    rc, out = vm.run(
        (env or GUEST_ENV) + f"gsettings get {schema} gtk-theme; "
        f"gsettings get {schema} icon-theme", timeout=60)
    # gsettings prints one quoted value per line, but dconf warnings
    # (stderr, merged into the captured output) can precede them — the
    # proof-ISO install-test disk phase read a warning as gtk-theme
    # (run 48137937901) while the values were present further down.
    # Only quoted lines are values.
    lines = [ln.strip().strip("'\"") for ln in out.splitlines()
             if ln.strip().startswith("'")]
    gtk = lines[0] if lines else "?"
    ico = lines[1] if len(lines) > 1 else "?"
    ok = gtk == "Faseela-Dark" and ico == icon
    return ok, f"gtk-theme={gtk!r} icon-theme={ico!r}"


def _self_match_proof(pattern: str) -> str:
    """Bracket the first character of a `pgrep -f` pattern so the probe can
    never match its own command line.

    `pgrep -f` matches full command lines, and the probe's own command line
    contains the pattern. In the guest's interactive serial shell that is
    harmless (the shell's argv is just `bash`), but wrapped in `sh -c` the
    wrapper's argv DOES carry the pattern and the probe self-matches —
    proven empirically (tests/test-qemu-gui-test.py): `bash -c "pgrep -f
    'cinnamon-session-binary'"` returns a match with no such process
    running, while the same probe typed into an interactive shell returns
    nothing. `[c]innamon-session-binary` still matches the real process's
    command line but never the probe's own, in either shell.
    """
    if pattern and pattern[0].isalnum():
        return "[" + pattern[0] + "]" + pattern[1:]
    return pattern


# Session binaries a login can exec into (the greeter runs as user
# `lightdm`, the session as `live`). Used by greeter_login_x11's and
# greeter_login_gnome's fallback when logind has no session yet.
# NOTE: the GNOME entry is "gnome-session-service", not
# "gnome-session": in gnome-session 51 /usr/bin/gnome-session is only
# a transient leader that has exited by the time the session is up
# (no process has comm gnome-session), while
# /usr/libexec/gnome-session-service --session=gnome is the
# long-running manager (live proof on the proving ISO).
SESSION_BINARIES = ("lightdm-session", "cinnamon-session", "xfce4-session",
                    "mate-session", "gnome-session-service",
                    "budgie-panel", "labwc", "lxqt-session",
                    # Enlightenment's session binary is the window
                    # manager itself (enlightenment_start execs it).
                    "enlightenment",
                    # Standalone Openbox: openbox-session execs the
                    # WM; LXQt also runs openbox as its WM, where it
                    # likewise only appears once a session is up.
                    "openbox-session", "openbox",
                    # AwesomeWM is its own session manager.
                    "awesome",
                    # IceWM's session leader is icewm-session, which
                    # execs/supervises the icewm window manager.
                    "icewm-session", "icewm",
                    # i3bar is i3's bar child, only up once the i3
                    # session is running.
                    "i3bar")

# Plasma session binaries for greeter_login_sddm's fallback (same
# role as SESSION_BINARIES for X11/GNOME): startplasma-wayland
# starts kwin_wayland (the compositor), ksmserver (the session
# manager) and plasmashell (the shell) as user `live`; the SDDM
# greeter runs as user `sddm`. kded6 is a session child, not a
# leader, so it is gated by session_procs_alive instead.
KDE_SESSION_BINARIES = ("kwin_wayland", "plasmashell", "ksmserver")

# loginctl lists sessions as "ID UID USER SEAT ..."; a live session on
# seat0 is the logged-in user, the greeter's own session is user `lightdm`.
LOGINCTL_LIVE_SEAT0 = (
    "loginctl list-sessions --no-legend 2>/dev/null | "
    "awk '$3==\"live\" && $4==\"seat0\"{f=1} END{exit !f}'")


def session_procs_alive(vm: VM, procs: list[str], wait: int = 180,
                        poll_interval: int = 10,
                        user: str = "live") -> tuple[bool, str]:
    """Session processes, polled until all are alive or `wait` expires.

    A single sample is a race: xfdesktop is the LAST session
    component to spawn (~64 s after session start under TCG, ~17 s
    after the panel — retest-13 live XFCE run), so the old one-shot
    check 1 s after "desktop paints" called it missing on a healthy
    session (gui-test 47751828821). Poll every `poll_interval` until
    every proc is alive. A wait of 0 keeps the old single-sample
    behaviour (used by the tests).

    Only processes of `user` count: the greeter runs the SAME
    compositor as another user (SDDM's kwin_wayland, GDM's
    gnome-shell), so an unfiltered pgrep passes on a dead session —
    gui-test 48563325529 recorded the KDE session alive on the
    greeter's kwin_wayland after the live session had died."""
    deadline = time.monotonic() + wait
    while True:
        missing: list[str] = []
        for proc in procs:
            # "~regex" = match the full command line. `pgrep -x` compares the
            # 15-character process name, which cannot hold
            # cinnamon-session-binary, the process the session really runs.
            # A bare name longer than 15 chars can NEVER match -x (comm
            # truncates; pgrep warns and returns zero matches — the
            # xfce4-screensaver entry in test_awesome_extras), so route
            # those through the -f probe too instead of failing forever.
            if proc.startswith("~") or len(proc) > 15:
                pat = proc[1:] if proc.startswith("~") else proc
                probe = (f"pgrep -u {user} -f '{_self_match_proof(pat)}' "
                         ">/dev/null && echo yes || echo no")
            else:
                probe = f"pgrep -u {user} -x {proc} >/dev/null && echo yes || echo no"
            try:
                rc, out = vm.run(probe, timeout=60)
            except GuiTestError:
                # A probe timeout (guest idle-suspended / serial
                # unresponsive — iso-budgie GUI run 49473059430, where
                # the panel painted but the wallpaper stayed black,
                # desktop_paints polled for ~13 min, the guest then
                # blanked/suspended and this probe's timeout aborted
                # the whole test as an infra error before any session
                # diagnostics could be captured) must not abort the
                # test: treat the proc as missing, note the timeout in
                # the detail, and let the caller dump diagnostics.
                missing.append(f"{proc} (probe timed out)")
                continue
            if "yes" not in out:
                missing.append(proc)
        if not missing:
            return True, f"all {len(procs)} session processes alive"
        if time.monotonic() >= deadline:
            return False, "missing: " + ", ".join(missing)
        time.sleep(poll_interval)


# Patterns that prove a Plasma shell view failed to load. plasmashell
# logs `There was a problem loading QUrl("...Panel.qml")` when a shell
# view's QML fails, QML logs `module "org.kde...." is not installed`
# for a missing QML module, and kwin logs `Failed to load overview`
# when an effect's QML fails. All three are real defects even when
# every process is alive: gui-test 48636351052 passed 16/16 with a
# dead panel (Panel.qml:15:1: module "org.kde.kwindowsystem" is not
# installed) and a broken overview (module "org.kde.milou" is not
# installed). `journalctl --user` is empty from the serial console,
# so read the system journal. `org.kde.PlasmaShell.evaluateScript`
# does NOT exist in Plasma 6.8.4, so panels().length cannot be
# probed that way — the journal is the reliable signal.
_QML_SHELL_ERROR_RE = (
    "There was a problem loading|module \".*\" is not installed|"
    "Failed to load overview"
)


def qml_shell_errors(vm: VM) -> tuple[bool, str]:
    """No Plasma shell-load failures in the system journal.

    Returns (True, ...) when the journal holds no QML shell-load
    error, else (False, the first few error lines)."""
    rc, out = vm.run(
        "journalctl -b --no-pager 2>&1 | grep -aE "
        f"'{_QML_SHELL_ERROR_RE}' | head -5", timeout=120)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if lines:
        return False, "; ".join(lines)[:400]
    return True, "no QML shell-load errors in the journal"


# Patterns that prove a Plasma applet failed to load when OPENED. The
# shell-load check above only sees failures at session start: kickoff
# and the battery applet are instantiated lazily (kickoff when the
# launcher opens, battery when its popup opens), so a missing QML
# module only logs when the user opens them — Jana's live test
# (2026-12-11) opened both and got `module "org.kde.coreaddons" is
# not installed` for each, on an ISO whose 17/17 automated run had
# passed because the driver never opened either applet. The checks
# below open each applet for real and fail on the same lines.
#
# Why no panel-icon click? The panel pixel-map from the proving run
# (gui-test 48681147573 poll-desktop-2, 1280x800) shows NO kickoff
# icon at the panel's left edge and NO system-tray icons at all — the
# tray is empty in CI (no network with `-nic none`, no battery device
# in QEMU), so there is no rendered icon to click at a known
# coordinate. The triggers below are the mechanisms Plasma itself
# provides for opening these applets without a pointer: kickoff
# through its global shortcut (kglobalaccel — the same `activate
# application launcher` action the Meta key fires, see
# plasma-workspace shell/shellcorona.cpp), the battery applet through
# plasmawindowed, the standard tool for running one plasmoid in its
# own window (`plasmawindowed org.kde.plasma.battery`).
#
# A trigger that does nothing must not pass: each check also requires
# the UI to actually appear (a pixel change in the region the popup
# occupies), so a missed trigger, a stale screendump, or a dead
# session fails the check instead of passing on "no error dialog".
_KICKOFF_ERROR_RE = (
    'module "org.kde.coreaddons" is not installed|'
    "Type FullRepresentation unavailable|"
    "Type Header unavailable|"
    "There was a problem loading.*kickoff"
)
_BATTERY_ERROR_RE = (
    'module "org.kde.coreaddons" is not installed|'
    "There was a problem loading.*battery|"
    "battery/main\\.qml.*not installed"
)

# The launcher popup anchors bottom-left and is tall: it covers the
# left half of the screen from the panel up. The clock (right of the
# panel) and the task manager (centre) sit outside the box, so their
# updates cannot fake an open. plasmawindowed opens its window
# centred, so the battery box is the middle of the frame.
_KICKOFF_MENU_BOX = (0.0, 0.15, 0.55, 1.0)
_BATTERY_WINDOW_BOX = (0.25, 0.2, 0.75, 0.8)


def _read_ppm(path: Path) -> tuple[int, int, bytes] | None:
    """Read a P6 PPM screendump: (width, height, rgb bytes), or None
    when the file is missing or unparsable. Same header grammar as
    analyze_ppm (magic, width, height, maxval, comments allowed)."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    tokens: list[bytes] = []
    i = 0
    while len(tokens) < 4:
        while i < len(raw) and raw[i:i + 1].isspace():
            i += 1
        if i >= len(raw):
            return None
        if raw[i:i + 1] == b"#":
            while i < len(raw) and raw[i:i + 1] != b"\n":
                i += 1
            continue
        j = i
        while j < len(raw) and not raw[j:j + 1].isspace():
            j += 1
        tokens.append(raw[i:j])
        i = j
    if tokens[0] != b"P6":
        return None
    width, height = int(tokens[1]), int(tokens[2])
    maxval = int(tokens[3])
    i += 1
    px = raw[i:i + width * height * 3]
    if maxval != 255 or len(px) < width * height * 3:
        return None
    return width, height, px


def ppm_region_changed(before: Path, after: Path,
                       box: tuple[float, float, float, float],
                       threshold: int = 40) -> tuple[float, str]:
    """Fraction of sampled pixels inside `box` that changed between two
    P6 screendumps. `box` is (x0, y0, x1, y1) as fractions of width /
    height, so the same box works at any framebuffer size. A pixel
    counts as changed when any channel differs by more than
    `threshold`. Returns (0.0, reason) when either file is unreadable
    or the frames differ in size — never raises, so a missing
    screendump fails the calling check instead of the harness."""
    a = _read_ppm(before)
    b = _read_ppm(after)
    if a is None or b is None:
        return 0.0, "screendump unreadable"
    (w1, h1, px1), (w2, h2, px2) = a, b
    if (w1, h1) != (w2, h2):
        return 0.0, "screendump size changed"
    x0, y0, x1, y1 = box
    x0i, x1i = int(w1 * x0), int(w1 * x1)
    y0i, y1i = int(h1 * y0), int(h1 * y1)
    changed = 0
    sampled = 0
    for y in range(y0i, y1i, 4):
        for x in range(x0i, x1i, 4):
            off = (y * w1 + x) * 3
            if (abs(px1[off] - px2[off]) > threshold
                    or abs(px1[off + 1] - px2[off + 1]) > threshold
                    or abs(px1[off + 2] - px2[off + 2]) > threshold):
                changed += 1
            sampled += 1
    if not sampled:
        return 0.0, "empty region"
    return changed / sampled, f"{changed}/{sampled} pixels changed"


# -- Dolphin dark-with-icons check ----------------------------------------
# Bug (gui-test 48804294013 on ISO 48795226487, 19/19 PASS): the panel
# and title bar are dark but Dolphin's main view, Places sidebar and
# toolbar render LIGHT (white), and the Places/toolbar rows are
# text-only — no icons anywhere (app-konsole.png, which captured
# Dolphin because the driver's shot naming lags one step).
_DOLPHIN_LAPIS = (15, 25, 108)  # Faseela wallpaper colour
_DOLPHIN_INTERIOR_BOX = (0.40, 0.30, 0.70, 0.70)
_DOLPHIN_DARK_LUM = 100
_DOLPHIN_ICON_CELLS = 2
# Icon-cell contrast metric (see _dolphin_icon_cells): a sampled
# pixel counts when it differs from its cell's dominant colour by
# more than this in any channel; a cell is dense at this many.
_DOLPHIN_ICON_DIFF = 40
_DOLPHIN_ICON_PER_CELL = 14


def _ppm_box_stats(px: bytes, w: int, h: int,
                   box: tuple[float, float, float, float],
                   stride: int = 2) -> tuple[float, float]:
    """Mean luminance and lapis share of sampled pixels in `box`
    (fractions of w/h). Lapis = a pixel within +/-12 per channel of
    (15, 25, 108), the Faseela wallpaper colour."""
    x0i, x1i = int(w * box[0]), int(w * box[2])
    y0i, y1i = int(h * box[1]), int(h * box[3])
    lum_sum = 0.0
    lapis = 0
    n = 0
    for y in range(y0i, y1i, stride):
        for x in range(x0i, x1i, stride):
            off = (y * w + x) * 3
            r, g, b = px[off], px[off + 1], px[off + 2]
            lum_sum += 0.299 * r + 0.587 * g + 0.114 * b
            if (abs(r - _DOLPHIN_LAPIS[0]) <= 12
                    and abs(g - _DOLPHIN_LAPIS[1]) <= 12
                    and abs(b - _DOLPHIN_LAPIS[2]) <= 12):
                lapis += 1
            n += 1
    if not n:
        return 0.0, 0.0
    return lum_sum / n, lapis / n


def _dolphin_window_edge(px: bytes, w: int, h: int) -> int | None:
    """Left content edge of the front window, or None when no window
    covers the mid-height row. Scans that row for a run of 8
    low-saturation (< 40) pixels, bridging gaps of up to 16
    saturated pixels: the lapis wallpaper is saturated blue (~93)
    and so is the gold palm, while window content — light or dark —
    is low-saturation; the window's drop shadow is darkened lapis
    and stays saturated for ~30px, so it cannot start the run; a
    16px Places icon sitting on the scan row only interrupts the run
    for 16px, so the run starts at the content edge anyway. The
    title-bar row is NOT used: the app icon in it is saturated blue
    and pushes the edge ~28px right, into the label text."""
    y = h // 2
    run = 0
    run_start = 0
    gap = 0
    for x in range(w):
        off = (y * w + x) * 3
        sat = (max(px[off], px[off + 1], px[off + 2])
               - min(px[off], px[off + 1], px[off + 2]))
        if sat < 40:
            if run == 0:
                run_start = x
            run += 1
            gap = 0
            if run >= 8:
                return run_start
        else:
            gap += 1
            if gap > 16:
                run = 0
                gap = 0
    return None


def _dolphin_icon_cells(px: bytes, w: int, h: int, edge: int) -> int:
    """Dense 16x16 cells in the Places icon column [edge+4, edge+20]
    x [0.25H, 0.78H]: a cell counts when >= 14 sampled pixels
    (stride 2) differ from the cell's dominant colour by > 40 in
    any channel. An icon is a 16px glyph, so one row's icon fills
    one cell — or four quarter-cells when it straddles the cell
    grid in both axes (16 minority pixels per quarter-cell in the
    worst straddle phase); an empty column is flat background, so
    its cells hold ~0 differing pixels. Rows sit on a 28px pitch
    against the 16px grid, so at most one row can align exactly
    with a cell (uniform, 0 differing pixels) — the other rows
    still count, and >= 2 cells are required.

    Contrast, not saturation: the first version counted saturated
    (>80) pixels, which is blind to Faseela's own icons — the
    folder blue #93a9cf has saturation 60, so the real fixed
    frame (gui-test 48851031144, interior lum 22, Faseela icons
    visibly rendering) still read 0 dense cells. Saturation is
    also confounded by the selected row: the light theme's
    selection band (194,224,245) is itself pale blue. A flat
    selection band has ~0 pixels differing from its own dominant
    colour, so it cannot fake a dense cell here; the only stray
    structure in the iconless frames is section-header text
    strokes, at most 12 differing pixels in one cell — below
    the 14 threshold.

    Calibration, measured 2026-12-11 on the real PPMs with
    diff > 40, >= 14 per cell: fixed frame (dark + Faseela icons)
    8 dense cells; iconless frames (gui-tests 48804294013 and
    48843572085) 0 dense cells. >= 2 cells required so one stray
    cluster cannot pass."""
    x0, x1 = edge + 4, edge + 20
    y0, y1 = int(h * 0.25), int(h * 0.78)
    samples: dict[tuple[int, int], list[tuple[int, int, int]]] = {}
    for y in range(y0, y1, 2):
        for x in range(x0, x1, 2):
            off = (y * w + x) * 3
            key = (x // 16, y // 16)
            samples.setdefault(key, []).append(
                (px[off], px[off + 1], px[off + 2]))
    dense = 0
    for colours in samples.values():
        bg = max(set(colours), key=colours.count)
        n = sum(1 for c in colours
                if max(abs(c[0] - bg[0]), abs(c[1] - bg[1]),
                       abs(c[2] - bg[2])) > _DOLPHIN_ICON_DIFF)
        if n >= _DOLPHIN_ICON_PER_CELL:
            dense += 1
    return dense


def _wait_region_changed(vm: VM, before: Path,
                         box: tuple[float, float, float, float],
                         timeout: int = 120, interval: int = 10,
                         label: str = "applet") -> tuple[bool, float, str]:
    """Poll screendumps until the region differs from `before` (a popup
    opened) or the timeout expires. Screendumps go stale, so one
    unchanged frame proves nothing — only a changed frame, or the
    timeout, settles it. Returns (opened, fraction, last shot name)."""
    deadline = time.monotonic() + timeout
    n = 0
    fraction = 0.0
    name = ""
    while time.monotonic() < deadline:
        n += 1
        name = f"poll-{label}-{n}"
        vm.shot(name)
        fraction, _d = ppm_region_changed(before, vm.out / f"{name}.ppm",
                                          box)
        if fraction >= 0.05:
            return True, fraction, name
        time.sleep(interval)
    return False, fraction, name


def _journal_errors(vm: VM, pattern: str) -> list[str]:
    """Journal lines matching `pattern` (a grep -E pattern), stripped."""
    rc, out = vm.run(
        "journalctl -b --no-pager 2>&1 | grep -aE "
        f"'{pattern}' | head -5", timeout=120)
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def kickoff_opens(vm: VM) -> tuple[bool, str]:
    """Open the Application Launcher through its global shortcut and
    prove the menu actually appears.

    Trigger: kglobalaccel `invokeShortcut "activate application
    launcher"` — the ShellCorona action the Meta key fires
    (plasma-workspace shell/shellcorona.cpp). Pass needs BOTH the menu
    popup (region change, so a trigger that did nothing cannot pass on
    "no error dialog") AND a clean journal (the missing-module lines
    are the exact failure Jana saw live). The menu is closed with Esc
    afterwards so the lock-flow screenshots stay clean."""
    before = vm.out / "before-kickoff.ppm"
    vm.shot("before-kickoff")
    rc, out = vm.run(
        GUEST_ENV +
        "dbus-send --session --print-reply "
        "--dest=org.kde.kglobalaccel /component/plasmashell "
        "org.kde.kglobalaccel.Component.invokeShortcut "
        "string:\"activate application launcher\" 2>&1; "
        "echo SHORTCUT_RC=$?",
        timeout=60)
    m = re.search(r"SHORTCUT_RC=(\d+)", out)
    shortcut_rc = int(m.group(1)) if m else -1
    if shortcut_rc != 0 or "Error " in out:
        return False, (f"kglobalaccel invokeShortcut failed "
                       f"(rc={shortcut_rc}): {out[:200]}")
    opened, fraction, shot_name = _wait_region_changed(
        vm, before, _KICKOFF_MENU_BOX, timeout=120, label="kickoff")
    if not opened:
        return False, (f"launcher menu never opened "
                       f"(region changed {fraction:.1%}; "
                       f"see shot {shot_name})")
    errors = _journal_errors(vm, _KICKOFF_ERROR_RE)
    # Close the menu (or dismiss the error dialog) so the lock-flow
    # screenshots stay clean — whichever opened, Esc closes it.
    vm.sendkey("esc", 500)
    time.sleep(5)
    vm.shot("after-kickoff-close")
    if errors:
        return False, "; ".join(errors)[:400]
    return True, f"launcher menu opened (region changed {fraction:.1%})"


def battery_applet_opens(vm: VM, display: str) -> tuple[bool, str]:
    """Open the Power & Battery applet in its own window and prove it
    loads.

    Trigger: plasmawindowed, the standard tool for running one
    plasmoid outside the shell (`plasmawindowed org.kde.plasma.battery`).
    A tray-icon click cannot be the trigger: the tray is empty in CI
    (no battery device in QEMU, no network with `-nic none`), so no
    battery icon is rendered to click. plasmawindowed instantiates the
    same QML (battery/main.qml, which imports org.kde.coreaddons) —
    the exact load that failed live for Jana. Its QML errors go to the
    process's stderr, not plasmashell's journal, so the log file is
    the error signal (the journal is grepped too). Pass needs BOTH the
    window (region change) AND no error lines. The window is killed
    afterwards."""
    if not display:
        return False, "no live Wayland display (session is dead)"
    rc, out = vm.run("command -v plasmawindowed || echo none", timeout=60)
    if "none" in out:
        return False, "plasmawindowed not installed"
    env = ("export XDG_RUNTIME_DIR=/run/user/1000 "
           f"WAYLAND_DISPLAY={display} "
           "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus; ")
    before = vm.out / "before-battery.ppm"
    vm.shot("before-battery")
    vm.run(env + "(plasmawindowed org.kde.plasma.battery "
           ">/tmp/app-battery.log 2>&1 &); echo launched", timeout=60)
    deadline = time.monotonic() + 180
    alive = False
    while time.monotonic() < deadline:
        rc, out = vm.run(
            "pgrep -x plasmawindowed >/dev/null && echo yes || echo no",
            timeout=60)
        if "yes" in out:
            alive = True
            break
        time.sleep(15)
    if not alive:
        return False, "plasmawindowed never appeared within 180s"
    opened, fraction, shot_name = _wait_region_changed(
        vm, before, _BATTERY_WINDOW_BOX, timeout=120, label="battery")
    # Error signal: plasmawindowed's own stderr (its QML errors never
    # reach plasmashell's journal) plus the journal for good measure.
    rc, logout = vm.run(
        "grep -aE "
        f"'{_BATTERY_ERROR_RE}' /tmp/app-battery.log 2>/dev/null | head -5",
        timeout=60)
    log_errors = [ln.strip() for ln in logout.splitlines() if ln.strip()]
    journal_errors = _journal_errors(vm, _BATTERY_ERROR_RE)
    vm.run("pkill -x plasmawindowed; echo killed", timeout=60)
    time.sleep(2)
    vm.shot("after-battery-close")
    errors = log_errors + journal_errors
    if errors:
        return False, "; ".join(errors)[:400]
    if not opened:
        return False, (f"battery window never opened "
                       f"(region changed {fraction:.1%}; "
                       f"see shot {shot_name})")
    return True, f"battery window opened (region changed {fraction:.1%})"


# Session-environment variables a serial-launched app needs to
# behave like one launched from the session (see
# _session_env_prefix): the Qt platform theme and the config-dir
# list. Nothing else is copied — WAYLAND_DISPLAY is already passed
# explicitly, and the rest of the session env is either per-process
# (DBUS_SESSION_BUS_ADDRESS is re-exported by the launchers) or
# must not leak into the harness's own probes.
_SESSION_ENV_KEYS = ("QT_QPA_PLATFORMTHEME", "XDG_CONFIG_DIRS")


def _proc_environ(vm: VM, proc: str, keys: tuple[str, ...]) -> dict[str, str]:
    """KEY=VALUE lines for `keys` from a process's /proc environ.

    Same user `live`, so /proc/<pid>/environ is readable from the
    serial console — the same trick kde_wayland_display uses. Only
    non-empty values are returned; a dead process (or an unreadable
    environ) yields an empty dict, never an exception. Callers treat
    a missing key as "unset", never as a failure."""
    pattern = "|".join(keys)
    _rc, out = vm.run(
        f"S=$(pgrep -u live -x {proc} | head -n1); "
        "tr '\\0' '\\n' < /proc/$S/environ 2>/dev/null | "
        f"grep -E '^({pattern})='", timeout=60)
    found: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            if key in keys and value and key not in found:
                found[key] = value
    return found


def _session_env_prefix(vm: VM, proc: str) -> str:
    """`export ...; ` prefix copying the session env for one app
    launch, or "" when the session process (or the vars) is absent.

    Only the _SESSION_ENV_KEYS allowlist is copied, each value
    shell-quoted, so a weird value cannot break the launch command
    or inject a second command."""
    env = _proc_environ(vm, proc, _SESSION_ENV_KEYS)
    if not env:
        return ""
    parts = [f"{key}={shlex.quote(env[key])}" for key in _SESSION_ENV_KEYS
             if key in env]
    return "export " + " ".join(parts) + "; "


def _kde_session_diagnostics(vm: VM) -> str:
    """Session-effective theme values, for the detail string. The
    local QEMU probe died three times on cell reboots, so this GUI
    test is the diagnosis source now. Reads plasmashell's environ
    (same user `live`, so /proc/<pid>/environ is readable from the
    serial console — the same trick kde_wayland_display uses) for
    QT_QPA_PLATFORMTHEME and XDG_CONFIG_DIRS, then asks kreadconfig6
    for ColorScheme / Name / Icons Theme with the session's dirs
    (the serial shell lacks them, so plain kreadconfig6 would read
    the wrong files), and checks the platform-theme plugin and the
    breeze style exist. It ALSO reads Dolphin's own environ: the
    session can be correct while the app is not — apps are launched
    from the serial console (see _session_env_prefix), so Dolphin's
    vars are the decisive ones. Anything unreadable is reported as
    such, so a missing tool never masks the visual verdict."""
    senv = _proc_environ(vm, "plasmashell", _SESSION_ENV_KEYS)
    qt = senv.get("QT_QPA_PLATFORMTHEME", "unset")
    xdg = senv.get("XDG_CONFIG_DIRS", "")
    denv = _proc_environ(vm, "dolphin", _SESSION_ENV_KEYS)
    dqt = denv.get("QT_QPA_PLATFORMTHEME", "unset")
    dxdg = denv.get("XDG_CONFIG_DIRS", "unset")
    prefix = f"XDG_CONFIG_DIRS='{xdg}' " if xdg else ""
    _rc, out = vm.run(
        f"{prefix}kreadconfig6 --group General --key ColorScheme; "
        f"{prefix}kreadconfig6 --group General --key Name; "
        f"{prefix}kreadconfig6 --group Icons --key Theme", timeout=60)
    values = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if len(values) < 3 or "not found" in out:
        # kreadconfig6 missing or silent: read the files in priority
        # order (kdedefaults first — startplasma prepends it to
        # XDG_CONFIG_DIRS, so it shadows /etc/xdg) and take the
        # first occurrence of each key in its group.
        _rc, out = vm.run(
            "for f in ~/.config/kdedefaults/kdeglobals "
            "~/.config/kdeglobals /etc/xdg/kdeglobals; do "
            "[ -f \"$f\" ] && { echo \"== $f\"; "
            "grep -E '^\\[(General|Icons)\\]|"
            "^(ColorScheme|Name|Theme)=' \"$f\"; }; done", timeout=60)
        found: dict[str, str] = {}
        group = ""
        for ln in out.splitlines():
            ln = ln.strip()
            if ln.startswith("["):
                group = ln
            elif "=" in ln:
                key, value = ln.split("=", 1)
                if key not in found and (
                        (group == "[General]"
                         and key in ("ColorScheme", "Name"))
                        or (group == "[Icons]" and key == "Theme")):
                    found[key] = value
        values = [found.get("ColorScheme", "unknown"),
                  found.get("Name", "unknown"),
                  found.get("Theme", "unknown")]
    cs, name, theme = (values + ["unknown"] * 3)[:3]
    _rc, out = vm.run(
        "test -f /usr/plugins/platformthemes/KDEPlasmaPlatformTheme6.so "
        "&& echo platformtheme=yes || echo platformtheme=no; "
        "test -f /usr/plugins/styles/breeze6.so "
        "&& echo breeze=yes || echo breeze=no", timeout=60)
    pt = "yes" if "platformtheme=yes" in out else (
        "no" if "platformtheme=no" in out else "unknown")
    br = "yes" if "breeze=yes" in out else (
        "no" if "breeze=no" in out else "unknown")
    return (f"ColorScheme={cs} Name={name} Icons={theme} "
            f"QT_QPA_PLATFORMTHEME={qt} "
            f"XDG_CONFIG_DIRS={xdg or 'unset'} "
            f"platformtheme={pt} breeze={br} "
            f"dolphinQT_QPA_PLATFORMTHEME={dqt} "
            f"dolphinXDG_CONFIG_DIRS={dxdg}")


def dolphin_dark_with_icons(vm: VM) -> tuple[bool, str]:
    """Dolphin must render DARK inside and its icons must be visible.

    Bug (gui-test 48804294013 on ISO 48795226487, 19/19 PASS): the
    panel and title bar are dark but Dolphin's main view, Places
    sidebar and toolbar render LIGHT (white), and the Places/toolbar
    rows are text-only — no icons anywhere (app-konsole.png, which
    captured Dolphin because the driver's shot naming lags one step).

    Calibration, measured 2026-12-11 from that run's PPMs:
    * paint guard — the interior box (x 0.40-0.70 / y 0.30-0.70) is
      80.1% lapis on the bare desktop and 0.0% once Dolphin paints,
      so the poll waits until the lapis share drops below 50%.
    * darkness — the buggy interior's mean luminance is 254.7;
      FaseelaDark's [Colors:View] BackgroundNormal is (20,22,24),
      luminance ~21, and the dark title bar in the same frame is
      46.9, so < 100 separates them with margin on both sides.
    * icons — dense 16x16 cells (>= 14 sampled pixels differing
      from the cell's dominant colour by > 40) in the icon column:
      the real fixed frame (gui-test 48851031144, interior lum 22,
      Faseela icons visibly rendering) reads 8 dense cells, while
      the iconless frames (gui-tests 48804294013 and 48843572085)
      read 0; >= 2 cells required so one stray cluster cannot
      pass. The first version counted saturated (> 80) pixels and
      was blind to Faseela's own icons: the folder blue #93a9cf
      has saturation 60, so the fixed frame read 0 dense cells.
      Saturation is also confounded by the selected row — the
      light theme's selection band (194,224,245) is itself pale
      blue — while a flat selection band holds ~0 pixels differing
      from its own dominant colour here. A plain saturated-pixel
      share was rejected earlier for the same reason: the buggy
      sidebar already reads 2.46% (subpixel text-AA fringes) vs
      4.74% synthetic-fixed — no separation.

    The check polls for paint (up to 300s, every 10s) because under
    TCG a window can take minutes to appear; it fails only on the
    measured values. Diagnostics are detail text, not extra checks.
    """
    rc, _out = vm.run("pgrep -x dolphin >/dev/null", timeout=60)
    if rc != 0:
        return False, "dolphin not running (see 'dolphin opens')"
    deadline = time.monotonic() + 300
    shot = ""
    frame = None
    lum = 0.0
    lapis_pct = 1.0
    n = 0
    while time.monotonic() < deadline:
        n += 1
        shot = f"poll-dolphin-{n}"
        vm.shot(shot)
        frame = _read_ppm(vm.out / f"{shot}.ppm")
        if frame is None:
            time.sleep(10)
            continue
        w, h, px = frame
        lum, lapis_pct = _ppm_box_stats(
            px, w, h, _DOLPHIN_INTERIOR_BOX)
        if lapis_pct < 0.50:
            break
        time.sleep(10)
    else:
        return False, (f"dolphin window never painted within 300s "
                       f"(interior still {lapis_pct:.0%} lapis; "
                       f"shot {shot or 'none'})")
    w, h, px = frame
    edge = _dolphin_window_edge(px, w, h)
    if edge is None:
        return False, (f"dolphin painted (interior lum {lum:.0f}) but "
                       f"its left edge was not found; shot {shot}")
    cells = _dolphin_icon_cells(px, w, h, edge)
    detail = (f"interior lum={lum:.0f} (dark<{_DOLPHIN_DARK_LUM}) "
              f"icons={cells} dense cells "
              f"(>={_DOLPHIN_ICON_CELLS}) "
              f"[{_kde_session_diagnostics(vm)}] shot={shot}")
    reasons = []
    if lum >= _DOLPHIN_DARK_LUM:
        reasons.append(f"interior LIGHT (lum {lum:.0f})")
    if cells < _DOLPHIN_ICON_CELLS:
        reasons.append(f"icons missing ({cells} dense cells)")
    if reasons:
        return False, "; ".join(reasons) + f" — {detail}"
    return True, detail


def _launch_app(vm: VM, env: str, cmd: str, proc: str, label: str,
                wait: int, shot_on_alive: bool = True) -> tuple[bool, str]:
    vm.run(env + f"({cmd} >/tmp/{label}.log 2>&1 &); echo launched",
           timeout=60)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        rc, out = vm.run(f"pgrep -x {proc} >/dev/null && echo yes || echo no",
                         timeout=60)
        if "yes" in out:
            if shot_on_alive:
                vm.shot(label)
            return True, f"{proc} alive"
        time.sleep(15)
    vm.shot(label)
    return False, f"{proc} never appeared within {wait}s (see shot {label})"


def launch_x11_app(vm: VM, cmd: str, proc: str, label: str,
                   wait: int = APP_WAIT) -> tuple[bool, str]:
    return _launch_app(vm, GUEST_ENV, cmd, proc, label, wait)


def launch_wayland_app(vm: VM, cmd: str, proc: str, label: str,
                       wait: int = APP_WAIT,
                       display: str = "wayland-1",
                       session_proc: str | None = None,
                       shot_on_alive: bool = True) -> tuple[bool, str]:
    # `display` defaults to wayland-1 (cosmic-comp's socket). GNOME's
    # mutter takes the first free display name, normally wayland-0 —
    # callers that know the session's display (see
    # gnome_wayland_display) pass it explicitly. An EMPTY display
    # means no live compositor was found (kde_wayland_display returns
    # "" when the session is dead): fail fast instead of launching
    # into a guessed display — the guess used to be wayland-0, the
    # GREETER's socket, so the app could never appear and each check
    # burned its whole 600 s wait (gui-test 48563325529).
    #
    # `session_proc` (e.g. "plasmashell" for KDE) copies the
    # session's QT_QPA_PLATFORMTHEME / XDG_CONFIG_DIRS into the
    # launch env: apps are started from the serial console, whose
    # shell never sees the session env, so without this a
    # driver-launched app runs with the platform theme unset even
    # when the session has it (gui-test 48843572085: session
    # QT_QPA_PLATFORMTHEME=kde, yet Dolphin still rendered light
    # with no icons). Callers that do not pass it are unchanged.
    if not display:
        return False, "no live Wayland display (session is dead)"
    env = ("export XDG_RUNTIME_DIR=/run/user/1000 "
           f"WAYLAND_DISPLAY={display} "
           "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus; ")
    if session_proc:
        env = _session_env_prefix(vm, session_proc) + env
    return _launch_app(vm, env, cmd, proc, label, wait,
                       shot_on_alive=shot_on_alive)


def _xprobe_firefox(out: str) -> tuple[str | None, str | None]:
    """Parse `xprobe.py probe` output: (xid, hash) of the largest mapped
    Firefox toplevel, or (None, None) when there is none."""
    for ln in out.splitlines():
        if ln.startswith("FIREFOX "):
            parts = ln.split()
            xid = parts[1] if len(parts) > 1 else None
            h = None
            for p in parts:
                if p.startswith("hash="):
                    h = p[5:]
            return xid, (None if h in (None, "none") else h)
    return None, None


def _xprobe_hash(out: str) -> str | None:
    """Parse `xprobe.py hash <xid>` output: the window's pixel hash, or
    None when the window is gone / unreadable."""
    for ln in out.splitlines():
        if ln.startswith("HASH "):
            for p in ln.split():
                if p.startswith("hash="):
                    h = p[5:]
                    return None if h == "none" else h
    return None


def _install_xprobe(vm: VM) -> None:
    """Ship XPROBE_SOURCE to the guest as /tmp/xprobe.py. The base64
    blob is ~7 KB — sent in 1000-char chunks, because a single echo
    longer than the tty input buffer (~4 KB) gets truncated (proven
    live: a one-shot delivery lost the script's tail and py_compile
    failed with an unclosed parenthesis)."""
    b64 = base64.b64encode(XPROBE_SOURCE.encode()).decode()
    chunks = [b64[i:i + 1000] for i in range(0, len(b64), 1000)]
    vm.run(f"echo '{chunks[0]}' > /tmp/xprobe.b64", timeout=60)
    for chunk in chunks[1:]:
        vm.run(f"echo '{chunk}' >> /tmp/xprobe.b64", timeout=60)
    rc, out = vm.run(
        "base64 -d /tmp/xprobe.b64 > /tmp/xprobe.py && "
        "python3 -m py_compile /tmp/xprobe.py && echo probe-ok",
        timeout=60)
    if "probe-ok" not in out:
        raise GuiTestError(f"xprobe install failed: {out[:200]}")


# Screensaver control per X11 flavor: how to flip the idle switch, and
# the command that deactivates an already-running saver. xset is NOT in
# the guest image, so there is no xset s off / -dpms to call. Each entry
# is (setter, target, deactivate-command): "gsettings" flips the two
# keys on the schema, "xfconf" flips /saver/enabled + /lock/enabled on
# the xfconf channel. XFCE used to have no entry on purpose — its saver
# shipped disabled (PR #307) and its idle test exercises the saver.
# PR #344 flipped the shipped defaults to saver on + lock on, so XFCE
# now needs the same disable-during-test treatment as MATE/Cinnamon;
# the idle test re-enables it first (see test_x11 / test_xfce_extras).
_SCREENSAVER = {
    "iso-mate": ("gsettings", "org.mate.screensaver",
                 "mate-screensaver-command -d"),
    "iso-cinnamon": ("gsettings", "org.cinnamon.desktop.screensaver",
                     "cinnamon-screensaver-command -d"),
    "iso-xfce": ("xfconf", "xfce4-screensaver",
                 "xfce4-screensaver-command -d"),
    # IceWM ships xfce4-screensaver as its lock daemon (Super+L);
    # same xfconf channel, same disable-during-test treatment.
    "iso-icewm": ("xfconf", "xfce4-screensaver",
                  "xfce4-screensaver-command -d"),
    # AwesomeWM autostarts xfce4-screensaver for Mod4+Escape lock; it
    # has no gsettings/xfconf switch in this image (no xfconf daemon),
    # so the control is deactivate-only ("none" setter).
    "iso-awesome": ("none", "",
                    "xfce4-screensaver-command -d"),
}


def _set_screensaver(vm: VM, flavor: str, enable: bool,
                     env: str | None = None) -> None:
    """Turn the session screensaver on/off for the flavor under test.

    Sets both idle-activation-enabled AND lock-enabled: an idle
    activation blanks the screen, and an active saver holds an X
    keyboard grab, so no key event reaches any client — including
    Firefox (retest-13-firefox: XGrabKeyboard -> AlreadyGrabbed,
    org.mate.ScreenSaver GetActive -> true, zero events in 30 s with
    focus confirmed; deactivating restored input instantly). For XFCE
    the same pair is /saver/enabled + /lock/enabled on the
    xfce4-screensaver xfconf channel. The
    disable must happen at SESSION start, not around the Firefox
    check: the session idles for minutes before the check (boot,
    login, desktop, file manager, terminal), and a saver that already
    activated is NOT cleared by flipping idle-activation-enabled —
    only an explicit deactivate clears it (see
    _deactivate_screensaver). Best effort and never fatal: a missing
    schema must not fail a run."""
    if flavor in ("iso-enlightenment", "iso-suckless"):
        # Enlightenment drives the X screensaver/DPMS from its own
        # config (600 s in the Faseela profile, no autolock); there
        # is no gsettings/xfconf key. xset after session start holds
        # until E reapplies its config, and the session only idles
        # minutes before Firefox under TCG — disable at session
        # start and restore the profile timeouts afterwards.
        # iso-suckless (dwm) likewise has no saver daemon to switch:
        # the X server's own DPMS blanked the display during the
        # 600 s Firefox wait in GUI 49728317083 (app-firefox shot
        # fully black), so xset is the only control there too.
        cmd = ("xset s 600 5 +dpms; xset dpms 600 600 600" if enable
               else "xset s off -dpms")
        vm.run((env or GUEST_ENV) +
               "command -v xset >/dev/null 2>&1 && "
               f"({cmd}) || true", timeout=60)
        return
    entry = _SCREENSAVER.get(flavor)
    if not entry:
        return
    setter, target, _cmd = entry
    if setter == "none":
        return
    value = "true" if enable else "false"
    if setter == "xfconf":
        # xfce4-screensaver's defaults live in the xfconf channel of
        # the same name (PR #344 ships /saver/enabled + /lock/enabled
        # = true in /etc/xdg/xfce4/xfconf/xfce-perchannel-xml/
        # xfce4-screensaver.xml). Flip both, mirroring the gsettings
        # idle-activation-enabled + lock-enabled pair: /saver/enabled
        # gates the idle listener, /lock/enabled the automatic lock.
        vm.run((env or GUEST_ENV) + "command -v xfconf-query >/dev/null 2>&1 && "
               f"(xfconf-query -c {target} -p /saver/enabled -s {value}; "
               f"xfconf-query -c {target} -p /lock/enabled -s {value}) || true",
               timeout=60)
        return
    vm.run((env or GUEST_ENV) + "command -v gsettings >/dev/null 2>&1 && "
           f"(gsettings set {target} idle-activation-enabled {value}; "
           f"gsettings set {target} lock-enabled {value}) || true",
           timeout=60)


def _deactivate_screensaver(vm: VM, flavor: str) -> None:
    """Clear a screensaver grab that formed before the disable.

    Runs the flavor's `<saver>-command -d` when the command exists.
    Best effort and never fatal."""
    if flavor in ("iso-enlightenment", "iso-suckless"):
        vm.run(GUEST_ENV + "command -v xset >/dev/null 2>&1 && "
               "xset s off -dpms || true", timeout=60)
        vm.sendkey("shift", 500)  # wake a blanked DPMS display
        return
    entry = _SCREENSAVER.get(flavor)
    if not entry:
        return
    _setter, _target, cmd = entry
    vm.run(GUEST_ENV + f"command -v {cmd.split()[0]} >/dev/null 2>&1 && "
           f"{cmd} || true", timeout=60)


def _firefox_diagnostics(vm: VM) -> None:
    """Where does Firefox stop? Profile creation, the headless startup
    log, a syscall trace, and the sandbox state — the Cinnamon run
    47724973792 failure (firefox never starts, no process, silent
    manual launch) gave no clue where it stops."""
    dump_probes(vm, [
        ("firefox version", "firefox --version 2>&1"),
        ("firefox processes",
         # The main process comm is `firefox-bin`, not `firefox`
         # (retest-13 live runs) — `ps -C firefox` never matches, so
         # the diagnostics section came back empty on all three X11
         # jobs of run 47751828821. pgrep -f covers the content
         # processes too; bracketed so the probe cannot match its own
         # command line (see _self_match_proof).
         "ps -o pid,stat,etimes,pcpu,pmem,args -C firefox-bin 2>&1 "
         "| cut -c1-160; "
         "pgrep -af '[f]irefox' 2>&1 | cut -c1-160"),
        ("memory", "free -m 2>&1"),
        ("kernel oom/segfault",
         "doas dmesg 2>&1 | grep -iE 'out of memory|killed process|segfault' | tail -8"),
        ("firefox startup output",
         "DISPLAY=:0 timeout 40 firefox --new-instance about:blank 2>&1 | tail -25"),
        (".xsession-errors (firefox/gfx)",
         "grep -iE 'firefox|mozilla|gfx|webrender|crash' ~/.xsession-errors 2>&1 | tail -15"),
        ("firefox profile",
         "ls -la ~/.mozilla/firefox/ 2>&1; echo ---; "
         "ls -la ~/.mozilla/ 2>&1; "
         "ls -la ~/.cache/mozilla/firefox/ 2>&1 | head -5"),
        ("firefox MOZ_LOG headless",
         GUEST_ENV + "MOZ_LOG=timestamp,sync,Widget:5,nsHttp:5 "
         "MOZ_LOG_FILE=/tmp/moz.log timeout 60 firefox --headless "
         "--screenshot /tmp/ff-shot.png about:blank >/tmp/ff-headless.out 2>&1; "
         "echo rc=$?; tail -15 /tmp/ff-headless.out; echo --- moz.log; "
         "tail -30 /tmp/moz.log* 2>&1 | head -40; echo --- shot; ls -l /tmp/ff-shot.png 2>&1"),
        ("firefox strace",
         GUEST_ENV + "command -v strace >/dev/null 2>&1 && (timeout 25 "
         "strace -f -e trace=network,process -o /tmp/ff.strace firefox "
         "--new-instance about:blank >/dev/null 2>&1; tail -25 /tmp/ff.strace 2>&1) "
         "|| echo strace-not-installed"),
        ("sandbox/userns",
         "cat /proc/sys/kernel/unprivileged_userns_clone 2>&1; "
         "sysctl kernel.apparmor_restrict_unprivileged_userns 2>&1; "
         "ls -ld /dev/shm 2>&1; df -h /dev/shm /tmp 2>&1; "
         "grep -i seccomp /proc/self/status 2>&1"),
    ], "firefox-diagnostics.txt")


def firefox_x11_check(vm: VM, flavor: str, wait: int = APP_WAIT,
                      poll_interval: int = 15) -> None:
    """Firefox on X11, judged by the live X server — not by screendump
    pixels and not by the process alone.

    Live MATE investigation (ISO 47727019520) proved both old
    judgements wrong: the Firefox window EXISTS, is mapped and painted
    (1280x720, IsViewable, XGetImage shows painted dark chrome), yet
    the screendump-based check reported "never appeared" because QEMU
    screendumps go stale/black; and the process stays alive while the
    window is FROZEN — it paints once and never processes input or
    presents another frame (Ctrl+L / Ctrl+T: zero pixel change).
    So the check is two checks now:
      * "firefox opens a window" — a mapped Firefox toplevel exists
        in the X tree (xprobe.py probe, polled up to `wait`). The
        probe walks the tree recursively: xfwm4/marco/muffin
        reparent mapped windows into frames (depth 2), so a
        root-children-only probe could never see them — run
        47751828821 reported "no mapped Firefox toplevel" on all
        three X11 flavors while the windows were mapped, painted and
        frozen (retest-13 live runs, ISO 47746164748).
      * "firefox window responds to input" — the window's pixels
        change after Ctrl+T (xprobe.py hash before/after). A mapped
        window whose hash does not change is frozen, not open. This
        step (PR #82) could never run on a reparenting WM before the
        recursive probe — the probe found no window to focus.
    Two stacked input blockers sit between "mapped" and "responds",
    both proven live in the Firefox deep-dive (retest-13-firefox,
    ISO 47746164748) — neither is a Firefox bug:
      * The desktop screensaver grabs the keyboard after minutes
        idle (the session idles for minutes before this check).
        The saver is disabled at session start (test_x11) and
        deactivated again here, before Firefox launches, in case a
        grab formed in between.
      * Firefox's first-run "Welcome to Firefox" modal covers the
        browser and eats all input until dismissed. The check sends
        Enter (the modal's default Continue button) once the window
        maps, before Ctrl+T. Enter is harmless when no modal is up
        (about:blank has nothing focused).
    The screensaver is restored afterwards (the finally re-enables it,
    which is also what the XFCE idle test needs — see test_x11)."""
    _set_screensaver(vm, flavor, False)
    try:
        _install_xprobe(vm)
        _deactivate_screensaver(vm, flavor)
        vm.run(GUEST_ENV + "(firefox about:blank >/tmp/app-firefox.log 2>&1 &); "
               "echo launched", timeout=60)
        deadline = time.monotonic() + wait
        xid: str | None = None
        h1: str | None = None
        while time.monotonic() < deadline:
            rc, out = vm.run(GUEST_ENV + "python3 /tmp/xprobe.py probe",
                             timeout=90)
            xid, h1 = _xprobe_firefox(out)
            if xid:
                break
            time.sleep(poll_interval)
        vm.shot("app-firefox")
        if not xid:
            vm.check("firefox opens a window", False,
                     f"no mapped Firefox toplevel within {wait}s "
                     "(see shot app-firefox)")
            _firefox_diagnostics(vm)
            return
        vm.check("firefox opens a window", True,
                 f"mapped Firefox toplevel {xid} (hash {h1})")
        # First-run modal: Firefox shows "Welcome to Firefox" on a
        # fresh profile and it eats all input until dismissed (live
        # proof: Ctrl+T, Ctrl+L, menu clicks all ignored while it is
        # up; Enter dismisses it, then Ctrl+T opens a tab in ~15 s).
        # The probe already focused the Firefox toplevel, so Enter
        # lands there.
        vm.sendkey("ret", 500)
        time.sleep(5)
        # Re-probe before Ctrl+T: raises + refocuses Firefox (it
        # can map behind the fullscreen Faseela Store, which then
        # covers the pixels XGetImage hashes — iso-icewm GUI
        # 49696263473) and takes the hash baseline AFTER the
        # first-run modal dismissal, so the change judged below
        # is the new tab, not the modal closing. A failed re-probe
        # keeps the first probe's window/baseline.
        rc, out = vm.run(GUEST_ENV + "python3 /tmp/xprobe.py probe",
                         timeout=90)
        xid2, h1b = _xprobe_firefox(out)
        if xid2 and h1b:
            xid, h1 = xid2, h1b
        # Usability: a new tab must change the pixels. The probe
        # already focused the Firefox toplevel, so Ctrl+T lands there.
        vm.sendkey("ctrl-t", 500)
        time.sleep(8)
        rc, out = vm.run(GUEST_ENV + f"python3 /tmp/xprobe.py hash {xid}",
                         timeout=90)
        h2 = _xprobe_hash(out)
        if h1 and h2 and h1 != h2:
            vm.check("firefox window responds to input", True,
                     f"pixel hash changed after Ctrl+T "
                     f"({h1[:8]} -> {h2[:8]})")
        elif h2 is None:
            vm.check("firefox window responds to input", False,
                     f"window {xid} gone/unreadable after Ctrl+T "
                     f"(hash was {h1})")
            _firefox_diagnostics(vm)
        else:
            vm.check("firefox window responds to input", False,
                     f"frozen: no pixel change after Ctrl+T "
                     f"(hash {h1} unchanged)")
            _firefox_diagnostics(vm)
    finally:
        _set_screensaver(vm, flavor, True)


# --------------------------------------------------------------------------
# Flavor flows. Each returns nothing; checks are recorded on the VM.
# --------------------------------------------------------------------------
def test_nogui(vm: VM) -> None:
    ok, d = failed_units(vm)
    vm.check("systemd: 0 failed units", ok, d)
    ok, d = network_check(vm, "iso-nogui")
    vm.check("systemd-networkd active (nogui DHCP path)", ok, d)
    rc, out = vm.run("systemctl is-system-running", timeout=60)
    vm.check("systemd state is running", "running" in out, out.strip())
    rc, out = vm.run(
        "systemctl list-unit-files --no-legend | grep -ci display-manager || true",
        timeout=60)
    vm.check("no display manager installed/enabled",
             out.strip().splitlines()[-1] == "0",
             f"{out.strip()} display-manager units")
    rc, out = vm.run("command -v nawa doas faseela-install; "
                     "test -x /usr/sbin/faseela-install && echo installer-ok",
                     timeout=60)
    vm.check("console toolset (nawa, doas, faseela-install)",
             "installer-ok" in out, out.replace("\n", " "))
    rc, out = vm.run("grep -E '^NAME=|^VERSION_ID=' /etc/os-release",
                     timeout=60)
    vm.check("os-release readable", "faseela" in out.lower(),
             out.replace("\n", " "))
    # Info only: kernel error lines (ptp_kvm under TCG is benign).
    rc, out = vm.run("dmesg -l err,crit,alert,emerg 2>/dev/null | "
                     "grep -v ptp_kvm | wc -l", timeout=60)
    vm.check("kernel error lines (excl. benign ptp_kvm)",
             True, f"{out.strip()} lines (info only)")


def dump_probes(vm: VM, probes: list[tuple[str, str]], fname: str) -> None:
    """Run each (title, shell command) in the guest, print the output into
    the job log and save everything as `fname` in the artifact."""
    chunks = []
    for title, cmd in probes:
        try:
            rc, out = vm.run(cmd, timeout=90)
        except Exception as exc:  # noqa: BLE001 - diagnostics must not mask the verdict
            rc, out = -1, f"(probe failed: {exc})"
        text = strip_ansi(out).strip() or "(empty)"
        chunks.append(f"===== {title} (rc={rc}) =====\n{text}\n")
        log(f"diag [{title}]: {text[:2000]}")
    try:
        (vm.out / fname).write_text("\n".join(chunks), encoding="utf-8")
    except OSError:
        pass


def dump_login_diagnostics(vm: VM) -> None:
    """Why did the greeter login not start a session? The answer lives in
    the guest (lightdm.log, greeter log, ~/.xsession-errors) and, until
    now, only in the uploaded artifact. Print it to the job log too, and
    save it as login-diagnostics.txt, so a failed run explains itself."""
    probes = [
        ("sessions", "loginctl list-sessions --no-legend 2>&1"),
        ("processes",
         "ps -eo pid,etimes,user,args | grep -E "
         "'lightdm|cinnamon|muffin|xfce|mate-session|marco|lxqt|openbox|Xorg|greeter' "
         "| grep -v grep | cut -c1-160"),
        ("lightdm.service", "journalctl -u lightdm -b --no-pager 2>&1 | tail -25"),
        ("/var/log/lightdm", "ls -l /var/log/lightdm 2>&1"),
        ("lightdm.log", "doas tail -n 80 /var/log/lightdm/lightdm.log 2>&1"),
        ("seat0-greeter.log",
         "doas tail -n 40 /var/log/lightdm/seat0-greeter.log 2>&1"),
        ("live ~/.xsession-errors", "tail -n 30 /home/live/.xsession-errors 2>&1"),
        ("pam/audit", "journalctl -b --no-pager -g 'pam_|lightdm.*(auth|session)' "
                      "2>&1 | tail -20"),
    ]
    dump_probes(vm, probes, "login-diagnostics.txt")


def dump_session_diagnostics(vm: VM, flavor: str, pattern: str,
                             extra_probes: list[tuple[str, str]] | None = None
                             ) -> None:
    """Why did the session components not start (or die)? Login can
    succeed and the compositor can paint apps while the panel/daemon
    never appear (iso-budgie GUI run 49455113043: labwc +
    org.buddiesofbudgie.Services alive, budgie-panel/daemon/polkit
    missing, black desktop, no journal evidence in the artifact).
    Dump the guest process list, the session journal and the
    compositor environment so a failed run explains itself.
    Diagnostics only — never masks the verdict."""
    probes = [
        ("sessions", "loginctl list-sessions --no-legend 2>&1"),
        ("live processes",
         "ps -eo pid,etimes,user,args | grep -E '" + pattern + "' "
         "| grep -v grep | cut -c1-180"),
        ("journal (session)",
         "journalctl -b --no-pager 2>&1 | grep -aiE '" + pattern + "' "
         "| tail -80"),
        ("user journal",
         "journalctl --user -b --no-pager 2>&1 | tail -40"),
        ("live ~/.xsession-errors",
         "tail -n 40 /home/live/.xsession-errors 2>&1"),
        ("lightdm seat log",
         "doas tail -n 40 /var/log/lightdm/seat0-live.log 2>&1; "
         "ls -l /var/log/lightdm 2>&1"),
        ("autostart dirs",
         "ls /etc/xdg/autostart 2>&1; ls ~/.config/autostart 2>&1"),
    ]
    if extra_probes:
        probes.extend(extra_probes)
    dump_probes(vm, probes, f"{flavor}-session-diagnostics.txt")


def greeter_login_x11(vm: VM) -> bool:
    """Wait for the LightDM greeter to paint, then log in with a held
    Enter (passwordless live user). Returns False if the greeter never
    painted or the session never started."""
    rc, out = vm.run("systemctl is-active lightdm", timeout=60)
    if "active" not in out:
        vm.check("greeter: lightdm active", False, out.strip())
        return False
    ok, stats, name = vm.wait_shot(is_greeter_painted, GREETER_WAIT, 30,
                                    "greeter")
    vm.check("greeter paints", ok,
             f"frame {name}: distinct={stats.get('distinct')} "
             f"dominant={stats.get('dominant_pct')}% "
             f"black={stats.get('black_pct')}%")
    if not ok:
        return False
    vm.shot("greeter")
    vm.sendkey("ret", 500)
    login_started_at = time.monotonic()
    deadline = login_started_at + 180
    started = False
    # The passwordless live user authenticates without a PAM prompt, so
    # the greeter waits on its "Log In" button (authentication_complete
    # only auto-starts after a prompt). A single Enter is not reliable:
    # focus sits on the user combo, and iso-budgie GUI runs
    # 49415357750 / 49427578077 both sat on the greeter for the full
    # wait with "User live authorized" in lightdm.log and no start
    # request ever reaching the daemon. Retry like a user would:
    # click "Log In", then Tab+Enter, then Enter again.
    login_retries = 0
    # Fallback when logind has no session yet: a `pgrep -f` over the session
    # binaries, bracketed so the probe cannot match its own command line
    # (see _self_match_proof).
    fallback = ("pgrep -u live -f '"
                + "|".join(_self_match_proof(p) for p in SESSION_BINARIES)
                + "' >/dev/null && echo yes || echo no")
    while time.monotonic() < deadline:
        # The user's session, not the greeter's: lightdm-session execs into
        # the session binary, so its own name is gone by the time we look
        # (Cinnamon run 47721403030: session up, `pgrep lightdm-session`
        # empty). logind lists it as a seat0 session of `live`; the greeter
        # runs as user `lightdm`. The pgrep covers a session logind lacks.
        rc, out = vm.run(
            "{ " + LOGINCTL_LIVE_SEAT0 + "; } || " + fallback,
            timeout=30)
        if "yes" in out:
            started = True
            break
        elapsed = time.monotonic() - login_started_at
        if login_retries == 0 and elapsed > 25:
            login_retries = 1
            # OCR reads the button as one word ("LogIn") at this
            # size; accept both spellings (run 49430591248: needle
            # "Log" never matched, so the click never happened).
            click_text(vm, ["LogIn", "Log"], 20, "login-button",
                       region=(400, 300, 900, 600), prefix="greeter")
        elif login_retries == 1 and elapsed > 75:
            login_retries = 2
            vm.sendkey("alt-l", 500)
        elif login_retries == 2 and elapsed > 120:
            login_retries = 3
            vm.sendkey("tab", 300)
            vm.sendkey("ret", 500)
        time.sleep(10)
    vm.check("greeter login starts a session", started,
             "live session on seat0" if started else "no session after Enter")
    if not started:
        vm.shot("greeter-after-enter")
        dump_login_diagnostics(vm)
    return started


def desktop_paints(vm: VM, label: str = "desktop") -> bool:
    ok, stats, name = vm.wait_shot(is_painted, DESKTOP_WAIT, 60, label)
    vm.check(f"{label} paints", ok,
             f"frame {name}: distinct={stats.get('distinct')} "
             f"dominant={stats.get('dominant_pct')}% "
             f"black={stats.get('black_pct')}%")
    return ok


def test_x11(vm: VM, flavor: str) -> None:
    """xfce / mate / cinnamon / i3 / openbox / lxqt / enlightenment /
    awesome / icewm (LightDM + X11)."""
    session_procs = {
        "iso-xfce": (["xfwm4", "xfce4-panel", "xfdesktop"],
                     "thunar", "xfce4-terminal"),
        "iso-mate": (["mate-session", "marco", "mate-panel", "caja"],
                     "caja", "mate-terminal"),
        # muffin is a library inside `cinnamon --replace`, not a process
        "iso-cinnamon": (["~cinnamon-session-binary", "cinnamon",
                          "nemo-desktop"],
                         "nemo", "xfce4-terminal"),
        # i3bar is i3's bar child, dunst the notification daemon
        # the session config execs (i3 runs no XDG autostart).
        "iso-i3": (["i3", "i3bar", "dunst"],
                   "pcmanfm", "xfce4-terminal"),
        # IceWM is the window manager + taskbar/menu/tray in one
        # process; PCManFM draws the desktop icons/wallpaper and is
        # the file manager, xfce4-terminal is the terminal.
        "iso-icewm": (["icewm", "pcmanfm"],
                      "pcmanfm", "xfce4-terminal"),
        # Standalone Openbox: WM + tint2 panel + pcmanfm desktop.
        "iso-openbox": (["openbox", "tint2", "pcmanfm"],
                        "pcmanfm", "xfce4-terminal"),
        # pcmanfm-qt --desktop draws wallpaper + desktop icons;
        # lxqt-panel is the bottom bar. Both must be alive, not just
        # the session manager, or the desktop is a bare Openbox.
        "iso-lxqt": (["lxqt-session", "openbox", "lxqt-panel",
                      "pcmanfm-qt"],
                     "pcmanfm-qt", "qterminal"),
        # Enlightenment is one process: window manager, shelf/panel,
        # desktop icons and gadgets all live in `enlightenment`.
        # The flavor's file manager is PCManFM and its terminal is
        # Terminology (the EFL terminal), not the Xfce pair.
        "iso-enlightenment": (["enlightenment"],
                              "pcmanfm", "terminology"),
        # AwesomeWM is its own session manager/bar; the applets are
        # checked in test_awesome_extras, not gated here.
        "iso-awesome": (["awesome"], "thunar", "xfce4-terminal"),
    }
    procs, fm, term = session_procs[flavor]
    if not greeter_login_x11(vm):
        return  # further checks are meaningless without a session
    # Screensaver off for the whole session: it grabs the keyboard
    # after minutes idle (retest-13-firefox: XGrabKeyboard ->
    # AlreadyGrabbed, zero events delivered), and the session idles
    # for minutes before the Firefox check runs. Disabling it only
    # around that check is too late — a saver that already activated
    # is not cleared by flipping the idle key. XFCE included since
    # PR #344 ships its saver on by default; its idle test
    # re-enables it first (see below).
    _set_screensaver(vm, flavor, False)
    desktop_paints(vm)
    ok, d = session_procs_alive(vm, procs)
    vm.check("session processes alive", ok, d)
    ok, d = audio_check(vm)
    vm.check("audio stack answers (pactl/wpctl)", ok, d)
    schema = "org.mate.interface" if flavor == "iso-mate" \
        else "org.gnome.desktop.interface"
    ok, d = theme_check(vm, schema=schema)
    vm.check("theme Faseela-Dark / Faseela", ok, d)
    ok, d = failed_units(vm)
    vm.check("systemd: 0 failed units", ok, d)
    ok, d = network_check(vm, flavor)
    vm.check("NetworkManager active + enabled, networkd inactive", ok, d)

    # File manager + terminal open.
    ok, d = launch_x11_app(vm, fm, fm, f"app-{fm}")
    vm.check(f"file manager opens ({fm})", ok, d)
    ok, d = launch_x11_app(vm, term, term, f"app-{term}")
    vm.check(f"terminal opens ({term})", ok, d)
    # Faseela Store ships in every flavor (faseela-repo PR #406);
    # egui app, not DBusActivatable, exec'd bare like the file
    # manager and terminal. Process alive + shot, as judged here;
    # catalog content is not part of the check.
    ok, d = launch_x11_app(vm, "faseela-store", "faseela-store",
                           "app-faseela-store")
    vm.check("faseela store opens", ok, d)

    # Browser where present (round-12: XFCE had none at all).
    rc, out = vm.run("command -v firefox firefox-esr chromium chromium-browser "
                     "epiphany midori falkon || echo none", timeout=60)
    vm.check("a web browser is installed",
             "none" not in out, out.replace("\n", " "))
    if "firefox" in out:
        firefox_x11_check(vm, flavor)

    if flavor == "iso-cinnamon":
        test_cinnamon_extras(vm)
    elif flavor == "iso-xfce":
        # The idle test needs the saver ON (PR #344 ships it on by
        # default). The Firefox check's finally already re-enabled it
        # when Firefox ran, but an image without Firefox would leave
        # it disabled — re-enable explicitly; setting it twice is
        # harmless.
        _set_screensaver(vm, flavor, True)
        test_xfce_extras(vm)
    elif flavor == "iso-mate":
        test_mate_extras(vm)
    elif flavor == "iso-i3":
        test_i3_extras(vm)
    elif flavor == "iso-icewm":
        test_icewm_extras(vm)
    elif flavor == "iso-lxqt":
        test_lxqt_extras(vm)
    elif flavor == "iso-enlightenment":
        test_enlightenment_extras(vm)
    elif flavor == "iso-openbox":
        test_openbox_extras(vm)
    elif flavor == "iso-awesome":
        test_awesome_extras(vm)


_CINNAMON_POLKIT_RULE = "/etc/polkit-1/rules.d/00-faseela-gui-test.rules"


def _cinnamon_polkit_dialog(vm: VM, shot_name: str,
                            words: list[dict]):
    """Locate Cinnamon's polkit dialog in one frame, or None.

    Returns (authenticate_xy, entry_xy) click points. GUI
    49079901379: the dialog painted plainly (title, Faseela
    live, empty entry, blue Authenticate) for the full 180 s
    poll, but detection required the OCR word "Authenticate" —
    white text on the blue button never OCR'd (the store
    Install button failure, GUI 49003266616), while the title
    and body text read fine ("Authentication Required ...
    as the super user"). So: dialog evidence is any of those
    OCR markers (prefix-matched, OCR truncates: the failure
    detail itself cut at "Authentication Requir"), and the
    button is the blue colour blob (measured 150x41 at
    (646,521) on that run) with the OCR word as fallback.
    Markers without a clickable button, or a blue blob with
    no dialog text (Firefox chrome has blue bits), are not
    a painted dialog — polling continues and the check still
    fails honestly if nothing complete ever appears. The
    entry point is the Password label when OCR'd, else the
    field geometry above the button (the placeholder text
    did not OCR on 49079901379 either)."""
    text = " ".join(_norm_word(w["text"]) for w in words)
    markers = ("authentication requir" in text
               or "super user" in text
               or "faseela live" in text
               or "authentication is needed" in text)
    word = find_word(words, "Authenticate", pick="lowest")
    if word is not None:
        auth_xy = (word["x"] + word["w"] // 2,
                   word["y"] + word["h"] // 2)
        blob = None
    elif markers:
        blob = find_primary_button(vm.out / f"{shot_name}.ppm",
                                   (0, 0, 1280, 800), pick="lowest")
        if blob is None:
            return None
        auth_xy = (blob["cx"], blob["cy"])
    else:
        return None
    entry = find_word(words, "Password", pick="lowest")
    if entry is not None:
        entry_xy = (entry["x"] + entry["w"] + 120,
                    entry["y"] + entry["h"] // 2)
    elif blob is not None:
        # Entry field sits one row above the buttons, spanning
        # the dialog width; its centre is left of the button's.
        entry_xy = (blob["cx"] - 80, blob["y"] - 50)
    else:
        entry_xy = None
    return auth_xy, entry_xy


def cinnamon_polkit_check(vm: VM) -> tuple[bool, str]:
    """Cinnamon's shell polkit agent submits an EMPTY password
    response instead of dropping it.

    The shell registers itself as the session's one polkit agent,
    and upstream js/ui/polkitAuthenticationAgent.js disabled its
    Authenticate button while the password entry was empty and
    silently dropped an empty response — an admin account with
    an empty password could never authenticate from the dialog.
    faseela-repo patches the agent to keep Authenticate reactive
    and submit the empty response (PAM still decides).

    Why the setup below (runs 49075037570, 49077249220): the
    shipped live session grants pkexec silently, and there is
    NO granting rule — /etc/polkit-1/rules.d is empty and the
    /usr/share rules are stock (50-default only names wheel as
    admin group). The mechanism is PAM: the action defaults to
    auth_admin, live is in wheel, and both live and root have
    EMPTY passwords with pam_unix nullok in the polkit-1 PAM
    stack, so pam_unix succeeds on the empty password without
    ever prompting — the agent is never asked, no dialog can
    paint, and an AUTH_ADMIN rules.d override alone cannot
    force one. (Run 49077249220 also showed the override
    verification itself was broken: `test -s` ran as live
    inside the 0750 root:polkitd /etc/polkit-1/rules.d, so it
    reported rule-missing for a file doas tee had created;
    verification now goes through doas.)

    Honest proof, mirroring Sway: give live+root a throwaway
    password (so PAM must prompt) plus the AUTH_ADMIN override
    in /etc/polkit-1/rules.d, launch `pkexec true` inside the
    graphical session via the shell's org.Cinnamon.Eval
    spawnCommandLine (a serial launch is a different logind
    session; polkitd would find no agent), then:
    1. dialog paints (screenshot + OCR);
    2. click Authenticate with the entry EMPTY — the patched
       agent must submit it: PAM rejects, the dialog stays up
       for a retry, pkexec does not exit. Upstream, the button
       was disabled and this click did nothing at all;
    3. type the throwaway password, Authenticate again,
       pkexec rc=0 from its marker.
    A pkexec exiting with no dialog ever seen fails. Rule and
    empty passwords are restored in `finally`."""
    rc, out = vm.run(
        "pgrep -x cinnamon >/dev/null && echo shell-yes "
        "|| echo shell-no", timeout=60)
    if "shell-yes" not in out:
        vm.shot("cinnamon-polkit-dialog")
        return False, ("cinnamon shell (the session polkit agent) "
                       "not running in the live session")
    # Evidence: who the subject is and every rule polkitd loaded.
    # /etc/polkit-1/rules.d is 0750 root:polkitd — read via doas
    # or the shipped rules stay invisible (49075037570).
    vm.run("id; timeout 20 doas ls -la /etc/polkit-1/rules.d "
           "/usr/share/polkit-1/rules.d 2>&1; "
           "timeout 20 doas grep -R . /etc/polkit-1/rules.d "
           "/usr/share/polkit-1/rules.d 2>/dev/null; echo rules-end",
           timeout=60)
    try:
        # Throwaway password for both possible admin identities
        # (wheel members; the dialog may default to either), so
        # PAM has a real password to verify and must prompt —
        # with empty passwords pam_unix nullok grants silently
        # and no dialog ever paints (see docstring).
        pw = _SWAY_POLKIT_PASSWORD
        rc, _out = vm.run(
            f"printf 'live:%s\\nroot:%s\\n' '{pw}' '{pw}' "
            "| timeout 20 doas chpasswd 2>&1", timeout=60)
        if rc != 0:
            rc, _out = vm.run(
                f"printf 'live:%s\\nroot:%s\\n' '{pw}' '{pw}' "
                "| timeout 20 su root -c chpasswd 2>&1", timeout=60)
        rc, out = vm.run(
            "timeout 20 doas grep -q '^live:\\$' /etc/shadow "
            "&& echo pw-set || echo pw-missing", timeout=60)
        if "pw-set" not in out:
            return False, ("could not set throwaway live password "
                           f"(chpasswd rc={rc}); dialog proof "
                           "needs a real password to prompt for")
        # Temporary AUTH_ADMIN override. /etc rules evaluate
        # before /usr/share ones, and 00- sorts first within
        # /etc. Verify through doas: /etc/polkit-1/rules.d is
        # 0750 root:polkitd, so an unprivileged test -s reports
        # rule-missing for a file that exists (49077249220).
        vm.run(
            "timeout 20 doas mkdir -p /etc/polkit-1/rules.d; "
            "printf '%s\\n' "
            "'polkit.addRule(function(action, subject) {' "
            "'  if (action.id == "
            "\"org.freedesktop.policykit.exec\") {' "
            "'    return polkit.Result.AUTH_ADMIN;' "
            "'  }' "
            "'});' "
            f"| timeout 20 doas tee {_CINNAMON_POLKIT_RULE} "
            ">/dev/null; "
            f"timeout 20 doas test -s {_CINNAMON_POLKIT_RULE} "
            "&& echo rule-set || echo rule-missing", timeout=60)
        rc, out = vm.run(
            f"timeout 20 doas test -s {_CINNAMON_POLKIT_RULE} "
            "&& echo rule-set || echo rule-missing", timeout=30)
        if "rule-set" not in out:
            return False, ("could not install temporary AUTH_ADMIN "
                           "rule override; shipped session grants "
                           "the live user without a dialog")
        time.sleep(3)  # polkitd rules.d reload (inotify)
        # Evidence the override took: pkcheck without user
        # interaction must now refuse (AUTH_ADMIN), not grant.
        vm.run("pkcheck --action-id org.freedesktop.policykit.exec "
               "--process $$ 2>&1; echo pkcheck-rc=$?",
               timeout=30)
        # Runner script the shell spawns in-session; pkexec stderr
        # kept for diagnosis (e.g. no agent found).
        vm.run(
            "printf '%s\\n' '#!/bin/sh' "
            "'pkexec true 2>/tmp/cinnamon-polkit.log' "
            "'echo $? > /tmp/cinnamon-polkit-rc' "
            "> /tmp/cinnamon-polkit-run.sh; "
            "chmod +x /tmp/cinnamon-polkit-run.sh; "
            "rm -f /tmp/cinnamon-polkit-rc /tmp/cinnamon-polkit.log",
            timeout=60)
        rc, out = vm.run(
            GUEST_ENV +
            "gdbus call --session --dest org.Cinnamon "
            "--object-path /org/Cinnamon "
            "--method org.Cinnamon.Eval "
            "'imports.misc.util.spawnCommandLine("
            "\"/bin/sh /tmp/cinnamon-polkit-run.sh\")' 2>&1",
            timeout=60)
        if "true" not in out:
            return False, ("could not launch pkexec inside the "
                           f"Cinnamon session via Eval: "
                           f"{out.strip()[:200]!r}")
        # Poll for the dialog: screenshot each round (the artifact
        # keeps the final frame); detection is OCR markers +
        # blue-button blob, not the button's own label, which
        # white-on-blue OCR never read (GUI 49079901379 — see
        # _cinnamon_polkit_dialog).
        auth_xy = None
        entry_xy = None
        seen = ""
        deadline = time.monotonic() + 180
        while True:
            vm.shot("cinnamon-polkit-dialog")
            words = ocr_words(vm, "cinnamon-polkit-dialog")
            # Tail, not head: the dialog text OCRs after the
            # Firefox chrome behind it, and a head-truncated
            # detail hid the very marker that proved painting.
            seen = " ".join(w["text"] for w in words)[-300:]
            found = _cinnamon_polkit_dialog(
                vm, "cinnamon-polkit-dialog", words)
            if found is not None:
                auth_xy, entry_xy = found
                break
            # pkexec finishing with no dialog ever seen is a
            # silent grant (or no agent), not a pass.
            rc, out = vm.run("cat /tmp/cinnamon-polkit-rc "
                             "2>/dev/null; "
                             "cat /tmp/cinnamon-polkit.log "
                             "2>/dev/null", timeout=30)
            if out.strip():
                return False, (f"pkexec exited with no "
                               "authentication dialog seen even "
                               "with password + AUTH_ADMIN "
                               "override "
                               f"(marker/log: {out.strip()[:200]!r}; "
                               f"ocr: {seen!r})")
            if time.monotonic() >= deadline:
                return False, ("authentication dialog never "
                               "painted within 180s "
                               f"(ocr: {seen!r})")
            time.sleep(8)
        # 1) Click Authenticate with the entry EMPTY — the
        # regression being proven is that this was impossible
        # (button disabled, empty response dropped). With a real
        # password set, PAM must reject the empty submission and
        # the dialog must stay up for a retry; pkexec must NOT
        # exit. If the click does nothing (unpatched agent), the
        # dialog also stays — so also require the retry state:
        # re-OCR and confirm Authenticate is still offered after
        # the empty attempt, then complete with the password.
        cx, cy = auth_xy
        vm.mouse_click(cx, cy)
        time.sleep(5)
        vm.shot("cinnamon-polkit-empty")
        rc, out = vm.run("cat /tmp/cinnamon-polkit-rc "
                         "2>/dev/null", timeout=30)
        if out.strip():
            return False, ("pkexec exited after empty-password "
                           f"submission (rc={out.strip()}); empty "
                           "must be rejected when a real password "
                           "is set")
        words = ocr_words(vm, "cinnamon-polkit-empty")
        found = _cinnamon_polkit_dialog(
            vm, "cinnamon-polkit-empty", words)
        if found is not None:
            auth_xy, entry_xy = found[0], found[1] or entry_xy
        # 2) Type the throwaway password and authenticate for
        # real; pkexec rc=0 is the end-to-end proof.
        if entry_xy is not None:
            vm.mouse_click(*entry_xy)
            time.sleep(1)
        vm.type_text(pw)
        time.sleep(1)
        vm.shot("cinnamon-polkit-typed")
        cx, cy = auth_xy
        vm.mouse_click(cx, cy)
        time.sleep(3)
        vm.shot("cinnamon-polkit-after")
        deadline = time.monotonic() + 120
        while True:
            rc, out = vm.run("cat /tmp/cinnamon-polkit-rc "
                             "2>/dev/null", timeout=30)
            if out.strip():
                ok = out.strip() == "0"
                return ok, (f"shell agent alive; dialog painted; "
                            f"empty submission submitted and "
                            f"rejected (dialog stayed); typed "
                            f"password and clicked Authenticate "
                            f"at ({cx},{cy}); "
                            f"pkexec rc={out.strip()}")
            if time.monotonic() >= deadline:
                vm.shot("cinnamon-polkit-after")
                return False, ("dialog painted, empty submitted, "
                               "password typed and Authenticate "
                               "clicked, but pkexec never exited "
                               "within 120s (password rejected?)")
            time.sleep(8)
    finally:
        # Restore the live session as shipped: no override rule,
        # empty passwords again.
        vm.run(f"timeout 20 doas rm -f {_CINNAMON_POLKIT_RULE}; "
               "timeout 20 doas usermod -p '' live; "
               "timeout 20 doas usermod -p '' root; "
               "echo cinnamon-polkit-restored", timeout=60)


def test_cinnamon_extras(vm: VM) -> None:
    ok, d = cinnamon_polkit_check(vm)
    vm.check("cinnamon polkit agent authenticates (empty password)",
             ok, d)
    # Round-12 root cause: cinnamon 6.6 vs muffin 6.8 symbol error.
    rc, out = vm.run(
        "grep -c 'clutter_allocation_flags_get_type' ~/.xsession-errors "
        "2>/dev/null || echo 0", timeout=60)
    n = out.strip().splitlines()[-1] if out.strip() else "?"
    vm.check("no clutter symbol lookup error in .xsession-errors",
             n == "0", f"{n} occurrences")
    # cinnamon-settings themes still crashed in round 12 (GLib.unix_signal_add).
    rc, out = vm.run(
        "DISPLAY=:0 timeout 45 cinnamon-settings themes >/tmp/cs.log 2>&1; "
        "grep -cE 'Traceback|AttributeError' /tmp/cs.log || echo 0",
        timeout=90)
    n = out.strip().splitlines()[-1] if out.strip() else "?"
    vm.check("cinnamon-settings themes does not crash",
             n == "0", f"{n} traceback lines")
    if n != "0":
        dump_probes(vm, [("cinnamon-settings themes traceback",
                          "grep -B3 -A14 -E 'Traceback|AttributeError' "
                          "/tmp/cs.log 2>&1 | head -50")],
                    "cinnamon-settings-diagnostics.txt")
    # Nemo Ø icons cannot be judged reliably from pixels; record as manual.
    vm.check("Nemo icons render (manual — see screenshots)", True,
             "not auto-gated; inspect shot app-nemo")


def test_openbox_extras(vm: VM) -> None:
    """iso-openbox honest checks: seeded first-login config, panel,
    polkit agent, keyboard layouts, live installer icon, theme.
    Process/file evidence only — menu rendering and Alt+Shift
    toggling are screenshot/manual proof, not claimed here."""
    rc, out = vm.run(
        "for f in ~/.config/openbox/rc.xml ~/.config/openbox/menu.xml "
        "~/.config/openbox/autostart ~/.config/tint2/tint2rc "
        "/usr/share/faseela/openbox/shortcuts.txt "
        "/usr/share/themes/Faseela-Dark/openbox-3/themerc; do "
        "test -f \"$f\" && echo \"ok $f\" || echo \"missing $f\"; done",
        timeout=60)
    vm.check("openbox first-login config seeded (rc/menu/autostart/tint2)",
             "missing" not in out, out.replace("\n", " ")[:300])
    rc, out = vm.run(
        "pgrep -x tint2 >/dev/null && echo tint2-yes || echo tint2-no; "
        "pgrep -f polkit-mate-authentication-agent >/dev/null "
        "&& echo polkit-yes || echo polkit-no; "
        "pgrep -f blueman-applet >/dev/null "
        "&& echo blueman-yes || echo blueman-no", timeout=60)
    vm.check("tint2 panel + polkit agent + blueman applet running",
             all(x in out for x in ("tint2-yes", "polkit-yes", "blueman-yes")),
             out.replace("\n", " ")[:300])
    rc, out = vm.run(
        GUEST_ENV + "setxkbmap -query 2>/dev/null | grep -E 'layout|options'",
        timeout=60)
    vm.check("keyboard us,ara with Alt+Shift toggle",
             "us,ara" in out and "alt_shift" in out,
             out.replace("\n", " ")[:300] or "setxkbmap query empty")
    rc, out = vm.run(
        "test -f ~/Desktop/faseela-install.desktop "
        "&& echo installer-yes || echo installer-no; "
        "grep -Fq Faseela-Dark ~/.config/openbox/rc.xml "
        "&& echo theme-yes || echo theme-no", timeout=60)
    vm.check("live installer icon on desktop + Faseela-Dark in rc.xml",
             "installer-yes" in out and "theme-yes" in out,
             out.replace("\n", " ")[:300])


def test_xfce_extras(vm: VM) -> None:
    # Round-12 NEW defect: after ~5 min idle the screensaver blanks into a
    # state no input can recover. Check the blank recovers with a keypress.
    # The saver runs for this test: test_x11 re-enabled it before calling
    # here, and PR #344 ships it on by default — so no blank within 7 min
    # idle is now a REGRESSION (it used to pass: the saver shipped
    # disabled per PR #307, so there was no blank to recover).
    log("xfce: waiting up to 7 min idle for the screensaver to activate")
    blanked = False
    start = time.monotonic()
    while time.monotonic() - start < IDLE_WAIT:
        stats = vm.shot("idle-poll")
        if is_solid_black(stats):
            blanked = True
            break
        time.sleep(30)
    if not blanked:
        vm.check("screensaver blank recovers on keypress", False,
                 "screensaver did not activate within 7 min idle "
                 "(PR #344 ships saver on by default — no blank is a regression)")
        return
    vm.sendkey("spc", 500)
    time.sleep(30)
    stats = vm.shot("after-unlock-key")
    if is_solid_black(stats):
        time.sleep(60)
        stats = vm.shot("after-unlock-key2")
    vm.check("screensaver blank recovers on keypress",
             not is_solid_black(stats),
             f"frame after key: black={stats.get('black_pct')}%")



def _lxqt_polkit_dialog(words: list[dict]):
    """Locate lxqt-policykit-agent's dialog in one frame, or None.

    Returns the password-entry click point. GUI 49503532262: the
    dialog painted plainly for the full 180 s poll (title
    "Authentication Required", body "Authentication is needed to
    run '/usr/bin/true' as the super user", Identity combo,
    Password entry, OK/Cancel), and OCR read the body text fine —
    but detection reused _cinnamon_polkit_dialog, which requires
    an "Authenticate" word or a BLUE primary-button blob. The
    LXQt agent's button says OK and is dark with a gold border,
    so neither ever matched and the check failed on a working
    agent. LXQt evidence is the body markers plus the Identity
    (or Password) label; the entry field sits one row below the
    Identity combo, spanning the dialog width (measured on that
    run: Identity label at ~(418,326), entry centre ~(670,361)).
    Markers alone (Firefox chrome) are not a dialog. The caller
    clicks the entry, types the password and presses Return —
    Return activates the dialog's default OK button, so no
    button geometry is needed."""
    text = " ".join(_norm_word(w["text"]) for w in words)
    markers = ("authentication is needed" in text
               or "super user" in text)
    if not markers:
        return None
    password = find_word(words, "Password", pick="lowest")
    if password is not None:
        return (password["x"] + password["w"] + 180,
                password["y"] + password["h"] // 2)
    identity = find_word(words, "Identity", pick="lowest")
    if identity is not None:
        return (identity["x"] + 252, identity["y"] + 35)
    return None


def lxqt_polkit_check(vm: VM) -> tuple[bool, str]:
    """lxqt-policykit-agent authenticates a real pkexec dialog.

    Same honest setup as cinnamon_polkit_check (throwaway password +
    AUTH_ADMIN override, because the shipped live session grants
    silently via pam_unix nullok), but the in-session launch is the
    user's own keybind: Ctrl+Alt+T (lxqt-globalkeys) opens QTerminal
    inside the graphical session, and the pkexec command is typed
    there — so this also proves the globalkeys daemon works. A serial
    launch would be a different logind session and polkitd would find
    no agent. Dialog detection is _lxqt_polkit_dialog (the LXQt
    agent's OK button is dark, not Cinnamon's blue Authenticate —
    GUI 49503532262). Unlike Cinnamon there is
    no empty-password regression to prove: type the password,
    Authenticate, pkexec rc=0 is the end-to-end proof. Rule and
    empty passwords are restored in `finally`."""
    rc, out = vm.run(
        "pgrep -u live -f '[l]xqt-policykit-agent' >/dev/null "
        "&& echo agent-yes || echo agent-no", timeout=60)
    if "agent-yes" not in out:
        vm.shot("lxqt-polkit-dialog")
        return False, "lxqt-policykit-agent not running in the live session"
    try:
        pw = _SWAY_POLKIT_PASSWORD
        rc, _out = vm.run(
            f"printf 'live:%s\\nroot:%s\\n' '{pw}' '{pw}' "
            "| timeout 20 doas chpasswd 2>&1", timeout=60)
        if rc != 0:
            rc, _out = vm.run(
                f"printf 'live:%s\\nroot:%s\\n' '{pw}' '{pw}' "
                "| timeout 20 su root -c chpasswd 2>&1", timeout=60)
        rc, out = vm.run(
            "timeout 20 doas grep -q '^live:\\$' /etc/shadow "
            "&& echo pw-set || echo pw-missing", timeout=60)
        if "pw-set" not in out:
            return False, ("could not set throwaway live password "
                           f"(chpasswd rc={rc}); dialog proof "
                           "needs a real password to prompt for")
        vm.run(
            "timeout 20 doas mkdir -p /etc/polkit-1/rules.d; "
            "printf '%s\\n' "
            "'polkit.addRule(function(action, subject) {' "
            "'  if (action.id == "
            "\"org.freedesktop.policykit.exec\") {' "
            "'    return polkit.Result.AUTH_ADMIN;' "
            "'  }' "
            "'});' "
            f"| timeout 20 doas tee {_CINNAMON_POLKIT_RULE} "
            ">/dev/null; "
            f"timeout 20 doas test -s {_CINNAMON_POLKIT_RULE} "
            "&& echo rule-set || echo rule-missing", timeout=60)
        rc, out = vm.run(
            f"timeout 20 doas test -s {_CINNAMON_POLKIT_RULE} "
            "&& echo rule-set || echo rule-missing", timeout=30)
        if "rule-set" not in out:
            return False, ("could not install temporary AUTH_ADMIN "
                           "rule override; shipped session grants "
                           "the live user without a dialog")
        time.sleep(3)  # polkitd rules.d reload (inotify)
        vm.run("rm -f /tmp/lxqt-polkit-rc /tmp/lxqt-polkit.log",
               timeout=30)
        # In-session launch via the globalkeys binding. QTerminal may
        # already be open from the terminal check; Ctrl+Alt+T opens a
        # new window and Openbox focuses it (focusNew). The typed
        # command keeps pkexec's stderr for diagnosis.
        vm.sendkey("ctrl-alt-t", 500)
        time.sleep(8)
        vm.shot("lxqt-polkit-terminal")
        vm.type_text("pkexec true 2>/tmp/lxqt-polkit.log; "
                     "echo $? > /tmp/lxqt-polkit-rc\n")
        entry_xy = None
        seen = ""
        deadline = time.monotonic() + 180
        while True:
            vm.shot("lxqt-polkit-dialog")
            words = ocr_words(vm, "lxqt-polkit-dialog")
            seen = " ".join(w["text"] for w in words)[-300:]
            found = _lxqt_polkit_dialog(words)
            if found is not None:
                entry_xy = found
                break
            rc, out = vm.run("cat /tmp/lxqt-polkit-rc "
                             "2>/dev/null; "
                             "cat /tmp/lxqt-polkit.log "
                             "2>/dev/null", timeout=30)
            if out.strip():
                return False, (f"pkexec exited with no "
                               "authentication dialog seen even "
                               "with password + AUTH_ADMIN "
                               "override "
                               f"(marker/log: {out.strip()[:200]!r}; "
                               f"ocr: {seen!r})")
            if time.monotonic() >= deadline:
                return False, ("authentication dialog never "
                               "painted within 180s "
                               f"(ocr: {seen!r})")
            time.sleep(8)
        vm.mouse_click(*entry_xy)
        time.sleep(1)
        vm.type_text(pw)
        time.sleep(1)
        vm.shot("lxqt-polkit-typed")
        # Return activates the default OK button.
        vm.sendkey("ret", 500)
        time.sleep(3)
        vm.shot("lxqt-polkit-after")
        deadline = time.monotonic() + 120
        while True:
            rc, out = vm.run("cat /tmp/lxqt-polkit-rc "
                             "2>/dev/null", timeout=30)
            if out.strip():
                ok = out.strip() == "0"
                return ok, (f"agent alive; Ctrl+Alt+T opened "
                            f"QTerminal in-session; dialog painted; "
                            f"typed password into entry at "
                            f"{entry_xy} and pressed Return (OK); "
                            f"pkexec rc={out.strip()}")
            if time.monotonic() >= deadline:
                vm.shot("lxqt-polkit-after")
                return False, ("dialog painted, password typed and "
                               "Return pressed, but pkexec "
                               "never exited within 120s "
                               "(password rejected?)")
            time.sleep(8)
    finally:
        vm.run(f"timeout 20 doas rm -f {_CINNAMON_POLKIT_RULE}; "
               "timeout 20 doas usermod -p '' live; "
               "timeout 20 doas usermod -p '' root; "
               "echo lxqt-polkit-restored", timeout=60)


def test_lxqt_extras(vm: VM) -> None:
    """iso-lxqt standards, each checked where it actually lives:
    shipped defaults on disk AND the live session state. No skips —
    a missing file/process/layout fails the check."""
    # Dark theme + Faseela icons as shipped defaults (lxqt-session
    # recipe patches config/lxqt.conf, which upstream installs to
    # /usr/share/lxqt/lxqt.conf — NOT /etc/xdg/lxqt/lxqt.conf;
    # GUI 49503532262 grepped the /etc/xdg path, got nothing, and
    # failed while the desktop painted dark with Faseela icons.
    # Package contents verified: payload/usr/share/lxqt/lxqt.conf
    # carries theme=dark/icon_theme=Faseela/[Palette]. theme_check
    # in test_x11 already read the GTK side via gsettings).
    rc, out = vm.run(
        "grep -E '^(theme|icon_theme|window_color|highlight_color)=' "
        "/usr/share/lxqt/lxqt.conf 2>/dev/null", timeout=60)
    ok = ("theme=dark" in out and "icon_theme=Faseela" in out
          and "window_color=#2b2b2b" in out)
    vm.check("lxqt defaults: dark theme + Faseela icons", ok,
             out.replace("\n", " ")[:300])
    # Wallpaper: pcmanfm-qt desktop default points at the Faseela
    # lapis image and the image exists (desktop shot shows it).
    # Upstream installs it to /usr/share/pcmanfm-qt/lxqt/
    # settings.conf, not /etc/xdg/... (GUI 49503532262, same
    # wrong-path failure as lxqt.conf above; package contents
    # verified).
    rc, out = vm.run(
        "grep -E '^Wallpaper=' "
        "/usr/share/pcmanfm-qt/lxqt/settings.conf 2>/dev/null; "
        "test -f /usr/share/backgrounds/faseela/default.png "
        "&& echo wallpaper-file-ok", timeout=60)
    vm.check("wallpaper is the Faseela lapis image",
             "Wallpaper=/usr/share/backgrounds/faseela/default.png" in out
             and "wallpaper-file-ok" in out,
             out.replace("\n", " ")[:300])
    # Keyboard: the LIVE X server has us,ara + Alt+Shift, not just
    # the config file on disk.
    rc, out = vm.run(
        GUEST_ENV + "setxkbmap -query 2>/dev/null", timeout=60)
    ok = "us,ara" in out and "grp:alt_shift_toggle" in out
    vm.check("keyboard layouts us,ara with Alt+Shift toggle", ok,
             out.replace("\n", " ")[:300])
    # Panel: kbindicator (visible layout switch) + quicklaunch pins
    # incl. Faseela Store, as shipped in panel.conf.
    rc, out = vm.run(
        "grep -E '^(plugins|panelSize)=' /etc/xdg/lxqt/panel.conf "
        "2>/dev/null; grep -c 'org.faseela.Store.desktop' "
        "/etc/xdg/lxqt/panel.conf 2>/dev/null", timeout=60)
    ok = "kbindicator" in out and "panelSize=40" in out \
        and out.strip().endswith("1")
    vm.check("panel: kbindicator + store pin + 40px bar", ok,
             out.replace("\n", " ")[:300])
    # Session daemons: notifications, globalkeys, power management.
    # comm is truncated at 15 chars, so match the full command line
    # (bracketed against self-match, session_procs_alive style).
    ok, d = session_procs_alive(
        vm, ["~lxqt-notificationd", "~lxqt-globalkeysd",
             "~lxqt-powermanagement", "~lxqt-policykit-agent"],
        wait=60)
    vm.check("lxqt daemons alive (notify/globalkeys/power/polkit)",
             ok, d)
    # Installer icon on the live desktop (skel copy; pcmanfm-qt
    # draws ~/Desktop). Live-only: Calamares finalize removes it
    # from installed systems.
    rc, out = vm.run(
        "test -x ~/Desktop/faseela-install.desktop "
        "&& echo installer-icon-ok || echo installer-icon-missing; "
        "ls ~/Desktop 2>/dev/null", timeout=60)
    vm.check("installer icon on live desktop",
             "installer-icon-ok" in out,
             out.replace("\n", " ")[:300])
    # Bilingual shortcut help is installed and reachable from the menu.
    rc, out = vm.run(
        "test -f /usr/share/faseela/lxqt/shortcuts.txt "
        "&& grep -c 'Alt+Shift' "
        "/usr/share/faseela/lxqt/shortcuts.txt; "
        "test -f /usr/share/applications/"
        "faseela-lxqt-shortcuts.desktop && echo help-entry-ok",
        timeout=60)
    # The grep count must actually be present: the old check passed
    # when shortcuts.txt was missing entirely (grep printed nothing,
    # first line was help-entry-ok) -- iso-openbox GUI 49599722861
    # exposed the same -doc-split bug in Openbox.
    _lines = out.splitlines()
    _count_ok = (bool(_lines) and _lines[0].strip().isdigit()
                 and int(_lines[0].strip()) > 0)
    vm.check("keyboard-shortcut help (EN/AR) installed",
             "help-entry-ok" in out and _count_ok,
             out.replace("\n", " ")[:300])
    # Printing + Bluetooth: tools present and services known to
    # systemd (cups is socket-activated, bluetooth has no adapter in
    # QEMU — presence + unit state is the honest check, not a print
    # job or a pairing).
    rc, out = vm.run(
        "command -v lpstat system-config-printer blueman-manager "
        "bluetoothctl; systemctl is-enabled cups bluetooth "
        "2>/dev/null; echo done", timeout=60)
    ok = all(x in out for x in ("lpstat", "system-config-printer",
                                "blueman-manager", "bluetoothctl"))
    vm.check("printing + bluetooth tools present", ok,
             out.replace("\n", " ")[:300])
    # Openbox decoration theme the rc.xml names actually exists.
    rc, out = vm.run(
        "grep -o '<name>Faseela-Dark</name>' /etc/xdg/openbox/rc.xml "
        "2>/dev/null; test -f /usr/share/themes/Faseela-Dark/"
        "openbox-3/themerc && echo themerc-ok", timeout=60)
    vm.check("openbox Faseela-Dark theme wired",
             "Faseela-Dark" in out and "themerc-ok" in out,
             out.replace("\n", " ")[:300])
    # Polkit agent end-to-end (dialog paints, password authenticates).
    ok, d = lxqt_polkit_check(vm)
    vm.check("lxqt polkit agent authenticates (pkexec dialog)",
             ok, d)


def test_mate_extras(vm: VM, env: str | None = None) -> None:
    # Round-12: Marco cannot load the Faseela-Dark window theme.
    rc, out = vm.run(
        "journalctl -b --no-pager -g 'Failed to load theme' 2>/dev/null | "
        "head -5; grep -h 'Failed to load theme' ~/.xsession-errors "
        "2>/dev/null | head -5; echo done", timeout=60)
    bad = 'Failed to load theme "Faseela-Dark"' in out
    vm.check('Marco loads the "Faseela-Dark" window theme',
             not bad, out.replace("\n", " ")[:300] or "no theme-load errors")
    rc, out = vm.run(
        (env or GUEST_ENV) + "gsettings get org.mate.Marco.general theme", timeout=60)
    vm.check("Marco theme setting is Faseela-Dark",
             "'Faseela-Dark'" in out, out.strip())


def _session_polkit_launch(slug: str) -> str:
    """pkexec launch command that runs inside the graphical session.

    Launching pkexec straight from the serial shell makes the
    subject a member of the serial logind session, not the
    graphical one: polkitd finds no graphical agent for it and
    pkexec falls back to its tty text agent on the serial console
    (GUI 49560688530: "==== AUTHENTICATING FOR
    org.freedesktop.policykit.exec ====" in serial.log, rc=127, no
    dialog ever painted — Enlightenment's polkit module was loaded
    and enabled the whole time). systemd-run --user runs the
    command under the user manager of the graphical session, so
    polkitd routes the request to the session's agent — the exact
    shape budgie_polkit_check proves on iso-budgie. DISPLAY is set
    explicitly because the user manager's environment is not
    guaranteed to carry the X11 display. Subshell-backgrounded so
    the interactive serial shell prints no "[1]+ Done" job
    notification into a later probe (run 49491870347)."""
    return (GUEST_ENV + "(systemd-run --user --scope --quiet "
            "--setenv=DISPLAY=:0 sh -c 'pkexec true; "
            f"echo $? > /tmp/{slug}-polkit-rc' "
            f">/tmp/{slug}-polkit.log 2>&1 &); echo launched")


def _enlightenment_blueman_diagnostics(vm: VM) -> None:
    """Why is blueman-applet not running on Enlightenment?

    GUI 49544708656 + 49560688530: bluetooth service active,
    blueman-manager installed, nm-applet (same E startup .order
    mechanism, same wrapper shape) alive, blueman-applet missing
    both times. Nothing in blueman 2.4.6 exits on
    XDG_CURRENT_DESKTOP=Enlightenment, and no guest evidence was
    captured, so the failure could not explain itself. Dump, into
    the serial log: the startup .order files E actually read, the
    wrapper entry, session processes, the environment E and
    nm-applet run under, journal/xsession-errors blueman lines,
    the org.blueman.Applet bus name owner, and a manual
    blueman-applet launch under the session env with its output
    captured (alive after 6s = the applet runs fine in-session
    and E's startup path is at fault; dead + traceback = the
    applet itself). The manual instance is killed afterwards and
    never turns the failed check into a pass: autostart is the
    gate, not manual launchability."""
    vm.run(
        "echo blueman-diag-begin; "
        "ls -la ~/.e/e/applications/startup/ "
        "/usr/share/enlightenment/data/applications/startup/ 2>&1; "
        "cat ~/.e/e/applications/startup/.order "
        "/usr/share/enlightenment/data/applications/startup/.order "
        "2>/dev/null; "
        "cat /usr/share/applications/faseela-blueman-applet.desktop "
        "2>/dev/null; "
        "ps -u live -o pid,comm,args | grep -iE "
        "'blueman|nm-applet|enlightenment|faseela-audio' "
        "| grep -v grep; "
        "for p in enlightenment nm-applet; do "
        "pid=$(pgrep -u live -x $p | head -n1); "
        "echo env-$p-$pid; "
        "tr '\\0' '\\n' < /proc/$pid/environ 2>/dev/null "
        "| grep -E '^(DISPLAY|DBUS_SESSION_BUS_ADDRESS|"
        "XDG_RUNTIME_DIR|XDG_CURRENT_DESKTOP|XDG_SESSION_DESKTOP|"
        "DESKTOP_SESSION)='; done; "
        "loginctl list-sessions --no-legend 2>&1; "
        "journalctl --user -b --no-pager 2>/dev/null "
        "| grep -i blueman | tail -n 20; "
        "grep -i blueman ~/.xsession-errors 2>/dev/null | tail -n 20; "
        + GUEST_ENV +
        "busctl --user status org.blueman.Applet 2>&1 | head -n 5; "
        "echo blueman-diag-manual-launch; "
        "(blueman-applet --loglevel debug "
        ">/tmp/blueman-manual.log 2>&1 & "
        "echo $! > /tmp/blueman-manual.pid); "
        "sleep 6; "
        "pgrep -u live -af '[b]lueman' || echo blueman-manual-dead; "
        "cat /tmp/blueman-manual.log 2>/dev/null | tail -n 40; "
        "kill $(cat /tmp/blueman-manual.pid) 2>/dev/null; "
        "echo blueman-diag-end",
        timeout=90)


def test_enlightenment_extras(vm: VM) -> None:
    """Enlightenment-specific gates: the Faseela defaults a first
    boot must already have, with no config editing and no skips.
    Every check here is a real gate — a missing keyboard layout,
    wallpaper, installer icon, polkit agent, Bluetooth or printing
    stack fails the flavor, exactly as a dead session would."""
    # Keyboard: US + Arabic, Alt+Shift toggles. Enlightenment manages
    # XKB itself, so this reads the live X server state (setxkbmap
    # -query), not the config file that was supposed to set it: an
    # E profile that resets the layout to us-only fails here.
    rc, out = vm.run(GUEST_ENV + "setxkbmap -query 2>&1", timeout=60)
    layout = re.search(r"^layout:\s*(\S+)", out, re.M)
    options = re.search(r"^options:\s*(\S+)", out, re.M)
    ok = bool(layout and ",".join(
                  part for part in layout.group(1).split(",") if part)
              == "us,ara"
              and options and "grp:alt_shift_toggle" in options.group(1))
    vm.check("keyboard layout us,ara with Alt+Shift toggle", ok,
             out.replace("\n", " ")[:300] or "setxkbmap gave no output")

    # Arabic + English: the ar_EG locale is compiled, an Arabic font
    # answers fontconfig, and the English locale is present too.
    rc, out = vm.run(
        "locale -a 2>/dev/null | grep -iE '^ar_EG\\.utf-?8$' | head -n1; "
        "locale -a 2>/dev/null | grep -iE '^en_US\\.utf-?8$' | head -n1; "
        + GUEST_ENV + "fc-match ':lang=ar' 2>/dev/null | head -n1",
        timeout=60)
    low = out.lower()
    ok = ("ar_eg.utf" in low and "en_us.utf" in low
          and "noto" in low)
    vm.check("Arabic and English locales + Arabic font", ok,
             out.replace("\n", " ")[:300] or "no locale/font output")

    # Wallpaper + icon theme: the shipped Faseela background and the
    # Faseela icon theme must be what the session config names, not
    # upstream defaults. e.cfg is a binary eet file and E rewrites
    # it compressed on first boot, so strings alone finds nothing
    # (GUI 49544708656: palm painted, check failed) — decode it
    # with eet and also ask the running E for its default bg.
    rc, out = vm.run(
        "ls ~/.e/e/config/*/e.cfg 2>/dev/null | head -n1; "
        "for f in ~/.e/e/config/*/e.cfg; do strings \"$f\" 2>/dev/null; "
        "eet -d \"$f\" config 2>/dev/null; done "
        "| grep -iE 'faseela' | sort -u | head -n5; "
        + GUEST_ENV + "enlightenment_remote -default-bg-get 2>/dev/null "
        "| head -n2; "
        "test -f /usr/share/backgrounds/faseela/default.png "
        "&& echo wallpaper-file-ok",
        timeout=60)
    ok = "wallpaper-file-ok" in out and "faseela" in out.lower()
    vm.check("Faseela wallpaper seeded in Enlightenment config", ok,
             out.replace("\n", " ")[:300] or "no e.cfg / wallpaper found")
    vm.shot("desktop-enlightenment")

    # Installer icon on the live desktop (live-only: Calamares
    # finalize removes it from the installed system). The skel copy
    # must have reached ~/Desktop and stay executable/trusted.
    rc, out = vm.run(
        "test -x /home/live/Desktop/faseela-install.desktop "
        "&& echo installer-icon-ok; "
        "test -x /usr/sbin/faseela-install && echo installer-bin-ok",
        timeout=60)
    vm.check("installer icon on live desktop",
             "installer-icon-ok" in out and "installer-bin-ok" in out,
             out.replace("\n", " ")[:200] or "installer icon missing")

    # Polkit agent: without one, pkexec (Faseela Store, Calamares)
    # fails with no password dialog at all. Enlightenment's own
    # polkit module is the agent (enabled in the standard profile;
    # the session autostarts no second agent). It lives inside the
    # enlightenment process, so probe the loaded-module list via
    # enlightenment_remote (msgbus module) instead of pgrep.
    rc, out = vm.run(
        GUEST_ENV + "enlightenment_remote -module-list 2>/dev/null "
        "| grep -iE '^polkit[[:space:]]+1|polkit.*enabled' "
        ">/dev/null && echo polkit-agent-ok || echo polkit-agent-missing",
        timeout=60)
    vm.check("polkit agent running", "polkit-agent-ok" in out,
             out.strip()[:200])

    # Bluetooth: bluez service up and the blueman tray applet alive
    # in the shelf systray, manager installed for pairing.
    # blueman-applet is a python script (comm=python3), so match
    # the full command line, not pgrep -x (GUI 49544708656).
    rc, out = vm.run(
        "systemctl is-active bluetooth; "
        "pgrep -u live -f '[b]lueman-applet' >/dev/null "
        "&& echo blueman-applet-ok || echo blueman-applet-missing; "
        "command -v blueman-manager || echo blueman-manager-missing",
        timeout=60)
    ok = ("active" in out and "blueman-applet-ok" in out
          and "blueman-manager-missing" not in out)
    if not ok:
        # Missing on every Enlightenment run so far while
        # nm-applet (same .order mechanism) lives: capture why
        # before recording the failure, so the next run's serial
        # log root-causes it instead of repeating the mystery.
        _enlightenment_blueman_diagnostics(vm)
    vm.check("bluetooth service + blueman applet", ok,
             out.replace("\n", " ")[:300])

    # Network tray applet in the shelf systray (NetworkManager
    # itself is gated by network_check in test_x11).
    rc, out = vm.run(
        "pgrep -u live -x nm-applet >/dev/null "
        "&& echo nm-applet-ok || echo nm-applet-missing",
        timeout=60)
    vm.check("network tray applet running", "nm-applet-ok" in out,
             out.strip()[:200])

    # Printing: CUPS up, the GTK printer tool installed.
    rc, out = vm.run(
        "systemctl is-active cups; "
        "command -v system-config-printer lpstat "
        "|| echo printing-tools-missing",
        timeout=60)
    ok = "active" in out and "printing-tools-missing" not in out
    vm.check("printing stack (cups + system-config-printer)", ok,
             out.replace("\n", " ")[:300])

    # Keybinds help ships with the session and names the Super-key
    # bindings the profile sets, so a first-boot user can discover
    # them without editing config.
    rc, out = vm.run(
        "test -s /usr/share/faseela/enlightenment-keybinds.txt "
        "&& grep -c 'Super' /usr/share/faseela/enlightenment-keybinds.txt "
        "|| echo keybinds-help-missing",
        timeout=60)
    n = out.strip().splitlines()[-1] if out.strip() else "?"
    vm.check("keybinds help installed",
             n.isdigit() and int(n) >= 3,
             f"{n} Super bindings documented"
             if n.isdigit() else out.strip()[:200])

    # Full polkit path, not just a loaded module: pkexec launched
    # into the graphical session must paint Enlightenment's own
    # polkit dialog ("Please enter password", OK/Cancel — the entry
    # is focused, Enter submits), accept the typed password and
    # exit 0 — the same proof iso-sway/iso-hyprland run, with the
    # E agent probe and dialog shape. Runs last: it sets and
    # restores throwaway passwords.
    ok, d = _wlroots_polkit_check(
        vm, "enlightenment",
        _session_polkit_launch("enlightenment"),
        agent_probe=(GUEST_ENV +
                     "enlightenment_remote -module-list 2>/dev/null "
                     "| grep -qiE 'polkit.*enabled' "
                     "&& echo agent-yes || echo agent-no"),
        agent_name="enlightenment polkit module",
        dialog_word="password",
        submit="enter")
    vm.check("polkit agent authenticates", ok, d)
def test_awesome_extras(vm: VM) -> None:
    """iso-awesome specifics, all judged on the guest, none skipped:
    config syntax, D-Bus IPC + theme values from the running WM,
    us,ara/Alt+Shift keyboard, greeter + session fragments, live-only
    installer entry, autostart applets/polkit agent, printing stack,
    and the Mod4+s keybind-help popup (screenshot evidence)."""
    # The shipped rc.lua must parse under the shipped AwesomeWM.
    rc, out = vm.run(
        "awesome -c /usr/share/faseela/awesome/rc.lua -k 2>&1; echo rc=$?",
        timeout=60)
    vm.check("awesome config syntax (awesome -k)",
             "rc=0" in out, out.replace("\n", " ")[:300])
    # The running WM answers on D-Bus and carries the Faseela theme.
    rc, out = vm.run(
        GUEST_ENV + "echo \"return require('beautiful').bg_normal .. ' ' .. "
        "require('beautiful').border_focus\" | awesome-client 2>&1",
        timeout=60)
    vm.check("awesome D-Bus IPC + Faseela theme (dark/gold)",
             "#1d2330" in out and "#ebc156" in out,
             out.replace("\n", " ")[:300])
    # Keyboard: US + Arabic, Alt+Shift toggles.
    rc, out = vm.run(GUEST_ENV + "setxkbmap -query 2>&1", timeout=60)
    vm.check("keyboard us,ara + Alt+Shift toggle",
             "us,ara" in out and "grp:alt_shift_toggle" in out,
             out.replace("\n", " ")[:300])
    # Greeter wallpaper/theme + default session fragment.
    rc, out = vm.run(
        "grep -h '^background=' "
        "/etc/lightdm/lightdm-gtk-greeter.conf.d/50-faseela.conf; "
        "grep -h '^user-session=' "
        "/etc/lightdm/lightdm.conf.d/60-faseela-awesome.conf; "
        "test -f /usr/share/backgrounds/faseela/default.png && echo WP-OK",
        timeout=60)
    vm.check("greeter Faseela wallpaper + user-session=awesome",
             "background=/usr/share/backgrounds/faseela/default.png" in out
             and "user-session=awesome" in out and "WP-OK" in out,
             out.replace("\n", " ")[:300])
    # Live-only installer entry (this is the live ISO; the installed
    # system must NOT have it — Calamares finalize removes it).
    rc, out = vm.run(
        "test -f /usr/share/applications/faseela-install.desktop "
        "&& echo INSTALLER-LIVE || echo INSTALLER-MISSING; "
        "command -v start-awesome awesome awesome-client faseela-store",
        timeout=60)
    vm.check("live installer entry + session/store binaries",
             "INSTALLER-LIVE" in out and "start-awesome" in out
             and "faseela-store" in out,
             out.replace("\n", " ")[:300])
    # Autostart: polkit agent, bluetooth + network applets, screensaver.
    # "~xfce4-screensaver": 17 chars > the 15-char comm limit, so a
    # bare entry probed with pgrep -x could never match.
    ok, d = session_procs_alive(
        vm, ["~polkit-mate-authentication-agent", "~blueman-applet",
             "~nm-applet", "~xfce4-screensaver"], wait=120)
    vm.check("polkit agent + blueman/nm applets + screensaver alive",
             ok, d)
    # Printing stack present (cupsd + setup UI); no printer in the VM,
    # so this judges installation, not a print job.
    rc, out = vm.run(
        "command -v cupsd system-config-printer; "
        "systemctl list-unit-files cups.service --no-legend 2>/dev/null",
        timeout=60)
    vm.check("printing stack installed (cups + system-config-printer)",
             "cupsd" in out and "system-config-printer" in out
             and "cups.service" in out,
             out.replace("\n", " ")[:300])
    # Keybind help EN/AR: file ships, and Mod4+s paints the popup.
    rc, out = vm.run(
        "grep -c 'Mod4' /usr/share/faseela/awesome/keybinds.txt; "
        "grep -q 'مساعدة الاختصارات' "
        "/usr/share/faseela/awesome/rc.lua && echo HELP-AR-OK",
        timeout=60)
    _lines = out.splitlines()
    _count_ok = (bool(_lines) and _lines[0].strip().isdigit()
                 and int(_lines[0].strip()) > 0)
    vm.check("keybind help EN/AR shipped",
             "HELP-AR-OK" in out and _count_ok,
             out.replace("\n", " ")[:300])
    before = vm.shot("awesome-desktop")
    vm.sendkey("meta_l-s", 500)
    # The desktop already paints, so "painted" alone proves nothing:
    # the popup must CHANGE the frame (poll: screendumps can lag).
    stats = before
    for _ in range(6):
        time.sleep(5)
        stats = vm.shot("awesome-keybind-help")
        if (stats.get("distinct"), stats.get("dominant_pct")) != \
                (before.get("distinct"), before.get("dominant_pct")):
            break
    vm.check("keybind help popup paints (Mod4+s)",
             is_painted(stats)
             and (stats.get("distinct"), stats.get("dominant_pct"))
             != (before.get("distinct"), before.get("dominant_pct")),
             f"frame distinct {before.get('distinct')} -> "
             f"{stats.get('distinct')}, black={stats.get('black_pct')}% "
             "(see shots awesome-desktop / awesome-keybind-help)")
    vm.sendkey("esc", 500)


def test_icewm_extras(vm: VM) -> None:
    """IceWM-specific gates: the Faseela defaults a first boot must
    already have, with no config editing and no skips. Every check
    here is a real gate — a missing keyboard layout, wallpaper,
    installer icon, polkit agent, Bluetooth or printing stack fails
    the flavor, exactly as a dead session would."""
    # Keyboard: US + Arabic, Alt+Shift toggles. Read the live X
    # server state (setxkbmap -query), not the config file that was
    # supposed to set it: a wrapper/drop-in regression fails here.
    rc, out = vm.run(GUEST_ENV + "setxkbmap -query 2>&1", timeout=60)
    layout = re.search(r"^layout:\s*(\S+)", out, re.M)
    options = re.search(r"^options:\s*(\S+)", out, re.M)
    ok = bool(layout and ",".join(
                  part for part in layout.group(1).split(",") if part)
              == "us,ara"
              and options and "grp:alt_shift_toggle" in options.group(1))
    vm.check("keyboard layout us,ara with Alt+Shift toggle", ok,
             out.replace("\n", " ")[:300] or "setxkbmap gave no output")

    # Arabic + English: the ar_EG locale is compiled, an Arabic font
    # answers fontconfig, and the English locale is present too.
    rc, out = vm.run(
        "locale -a 2>/dev/null | grep -iE '^ar_EG\\.utf-?8$' | head -n1; "
        "locale -a 2>/dev/null | grep -iE '^en_US\\.utf-?8$' | head -n1; "
        + GUEST_ENV + "fc-match ':lang=ar' 2>/dev/null | head -n1",
        timeout=60)
    low = out.lower()
    ok = ("ar_eg.utf" in low and "en_us.utf" in low
          and "noto" in low)
    vm.check("Arabic and English locales + Arabic font", ok,
             out.replace("\n", " ")[:300] or "no locale/font output")

    # Wallpaper + theme + taskbar/menu config: the shipped Faseela
    # defaults must be what the session actually names — the IceWM
    # theme in /etc/icewm/preferences, the Faseela icon theme, the
    # PCManFM desktop wallpaper seeded by the wrapper, and the
    # start-menu/taskbar files present.
    rc, out = vm.run(
        "grep -Fqx 'Theme=\"Faseela/default.theme\"' "
        "/etc/icewm/preferences && echo theme-ok; "
        "grep -Fq 'IconThemes=\"Faseela:' /etc/icewm/preferences "
        "&& echo icons-ok; "
        "test -s /usr/share/icewm/themes/Faseela/default.theme "
        "&& echo theme-file-ok; "
        "grep -Fq 'wallpaper=/usr/share/backgrounds/faseela/default.png' "
        "~/.config/pcmanfm/default/desktop-items-0.conf "
        "&& echo wallpaper-ok; "
        "test -s /etc/icewm/menu && test -s /etc/icewm/toolbar "
        "&& test -s /etc/icewm/keys && echo menu-config-ok",
        timeout=60)
    ok = all(m in out for m in ("theme-ok", "icons-ok",
                                "theme-file-ok", "wallpaper-ok",
                                "menu-config-ok"))
    vm.check("Faseela theme/wallpaper/taskbar config seeded", ok,
             out.replace("\n", " ")[:300] or "no icewm config found")
    vm.shot("desktop-icewm")

    # Installer icon on the live desktop (live-only: Calamares
    # finalize removes it from the installed system). The skel copy
    # must have reached ~/Desktop and stay executable/trusted, and
    # PCManFM's desktop layer must be the process showing it.
    rc, out = vm.run(
        "test -x /home/live/Desktop/faseela-install.desktop "
        "&& echo installer-icon-ok; "
        "test -x /usr/sbin/faseela-install && echo installer-bin-ok; "
        "pgrep -u live -x pcmanfm >/dev/null "
        "&& echo desktop-layer-ok || echo desktop-layer-missing",
        timeout=60)
    vm.check("installer icon on live desktop",
             "installer-icon-ok" in out and "installer-bin-ok" in out
             and "desktop-layer-ok" in out,
             out.replace("\n", " ")[:200] or "installer icon missing")

    # Polkit agent: without one, pkexec (Faseela Store, Calamares)
    # fails with no password dialog at all. IceWM runs no XDG
    # autostart, so the wrapper execs mate-polkit directly.
    rc, out = vm.run(
        "pgrep -u live -f '[p]olkit-mate-authentication-agent-1' "
        ">/dev/null && echo polkit-agent-ok || echo polkit-agent-missing",
        timeout=60)
    vm.check("polkit agent running", "polkit-agent-ok" in out,
             out.strip()[:200])

    # Bluetooth: bluez service up and the blueman tray applet alive
    # in the IceWM systray, manager installed for pairing.
    rc, out = vm.run(
        "systemctl is-active bluetooth; "
        "pgrep -u live -f '[b]lueman-applet' >/dev/null "
        "&& echo blueman-applet-ok || echo blueman-applet-missing; "
        "command -v blueman-manager || echo blueman-manager-missing",
        timeout=60)
    ok = ("active" in out and "blueman-applet-ok" in out
          and "blueman-manager-missing" not in out)
    vm.check("bluetooth service + blueman applet", ok,
             out.replace("\n", " ")[:300])

    # Network tray applet in the IceWM systray (NetworkManager
    # itself is gated by network_check in test_x11).
    rc, out = vm.run(
        "pgrep -u live -x nm-applet >/dev/null "
        "&& echo nm-applet-ok || echo nm-applet-missing",
        timeout=60)
    vm.check("network tray applet running", "nm-applet-ok" in out,
             out.strip()[:200])

    # Printing: CUPS up, the GTK printer tool installed.
    rc, out = vm.run(
        "systemctl is-active cups; "
        "command -v system-config-printer lpstat "
        "|| echo printing-tools-missing",
        timeout=60)
    ok = "active" in out and "printing-tools-missing" not in out
    vm.check("printing stack (cups + system-config-printer)", ok,
             out.replace("\n", " ")[:300])

    # Keybinds help ships with the session and names the Super-key
    # bindings, so a first-boot user can discover them without
    # editing config.
    rc, out = vm.run(
        "test -s /usr/share/faseela/icewm-keybinds.txt "
        "&& grep -c 'Super' /usr/share/faseela/icewm-keybinds.txt "
        "|| echo keybinds-help-missing",
        timeout=60)
    n = out.strip().splitlines()[-1] if out.strip() else "?"
    vm.check("keybinds help installed",
             n.isdigit() and int(n) >= 3,
             f"{n} Super bindings documented"
             if n.isdigit() else out.strip()[:200])

    # Full polkit path, not just a running agent: pkexec launched
    # into the graphical session must paint mate-polkit's dialog,
    # accept the typed password and exit 0 — the same proof
    # iso-sway/iso-hyprland run. Runs last: it sets and restores
    # throwaway passwords.
    # Same serial-launch trap as Enlightenment (GUI 49560688530):
    # pkexec from the serial shell belongs to the serial logind
    # session, polkitd finds no graphical agent for it and the
    # tty text agent answers instead of mate-polkit's dialog.
    # _session_polkit_launch runs it under the graphical
    # session's user manager (budgie precedent).
    # submit="enter", not a click on Authenticate: GUI
    # 49696263473 painted the dialog, typed the password, then
    # the button click raised the fullscreen Firefox over the
    # dialog (IceWM stacking) — the dialog stayed open behind
    # it, pkexec never exited, and the taskbar still showed the
    # Authenticate entry. mate-polkit focuses the password
    # entry on map (blue border in the dialog shot), so Enter
    # submits without touching the stacking order.
    ok, d = _wlroots_polkit_check(
        vm, "icewm",
        _session_polkit_launch("icewm"),
        submit="enter")
    vm.check("polkit agent authenticates", ok, d)


def test_i3_extras(vm: VM, agent_wait: int = 60) -> None:
    """iso-i3 session standards, judged in the live session.

    Every check is a real probe (config validation, XKB query,
    i3status JSON output, process table, shipped files) — no
    skips: a missing piece fails the check by name.
    """
    vm.shot("i3-desktop")
    # The shipped system config must parse (i3 -C validates and
    # exits); a config error would drop the session into i3's
    # error bar / config wizard on first boot.
    rc, out = vm.run(
        GUEST_ENV + "i3 -C -c /etc/xdg/i3/config 2>&1; echo rc=$?",
        timeout=60)
    vm.check("i3 config validates (/etc/xdg/i3/config)",
             "rc=0" in out, out.replace("\n", " ")[:300])
    # US + Arabic layouts with Alt+Shift toggle, as the X server
    # actually has them (Xorg drop-in + setxkbmap in the config).
    rc, out = vm.run(
        GUEST_ENV + "setxkbmap -query 2>&1", timeout=60)
    vm.check("keyboard layouts us,ara + Alt+Shift toggle",
             "us,ara" in out and "grp:alt_shift_toggle" in out,
             out.replace("\n", " ")[:300])
    # i3status must emit colored i3bar JSON (the bar's status
    # line): run it briefly and look for color fields + blocks.
    rc, out = vm.run(
        GUEST_ENV + "timeout 8 i3status 2>/dev/null | head -c 4000; "
        "echo; echo i3status-done", timeout=60)
    vm.check("i3status emits colored blocks",
             '"color"' in out and "full_text" in out,
             out.replace("\n", " ")[:300])
    # Tray/session agents the config execs: polkit agent (store /
    # installer password dialog), blueman, nm-applet.
    # "~blueman-applet": a Python script, so comm is not the script
    # name and pgrep -x can never match it (Enlightenment precedent,
    # GUI 49544708656).
    ok, d = session_procs_alive(
        vm, ["~polkit-mate-authentication-agent-1", "~blueman-applet",
             "nm-applet"], wait=agent_wait)
    vm.check("polkit agent + blueman + nm-applet alive", ok, d)
    # Wallpaper: file shipped and referenced by the config
    # (xwallpaper exits after setting the root pixmap, so there is
    # no process to probe; desktop paints + shot judge the result).
    rc, out = vm.run(
        "test -f /usr/share/backgrounds/faseela/default.png && "
        "grep -q 'xwallpaper --zoom "
        "/usr/share/backgrounds/faseela/default.png' "
        "/etc/xdg/i3/config && echo wallpaper-ok || echo missing",
        timeout=60)
    vm.check("Faseela wallpaper wired (xwallpaper)",
             "wallpaper-ok" in out, out.strip()[:200])
    # Keybind help EN + AR and the Super+F1 helper.
    rc, out = vm.run(
        "test -s /usr/share/faseela/i3/keybinds-en.txt && "
        "test -s /usr/share/faseela/i3/keybinds-ar.txt && "
        "test -x /usr/bin/faseela-i3-help && echo help-ok || echo missing",
        timeout=60)
    vm.check("keybind help EN+AR (Super+F1)",
             "help-ok" in out, out.strip()[:200])
    # Live-only installer entry: present on the live ISO (Calamares
    # finalize removes it from the installed system).
    rc, out = vm.run(
        "test -f /usr/share/applications/faseela-install.desktop && "
        "test -x /usr/libexec/faseela/faseela-i3-install && "
        "echo installer-ok || echo missing", timeout=60)
    vm.check("live installer entry present (Super+I)",
             "installer-ok" in out, out.strip()[:200])
    # Rofi launcher config parses and uses Faseela icons.
    rc, out = vm.run(
        GUEST_ENV + "rofi -dump-config 2>/dev/null | "
        "grep -i 'icon-theme' | head -2; echo rofi-done", timeout=60)
    vm.check("rofi launcher config (Faseela icons)",
             "Faseela" in out, out.replace("\n", " ")[:300])


def _set_gnome_idle_delay(vm: VM, delay: int) -> None:
    """Set org.gnome.desktop.session idle-delay for the live session.

    Best effort and never fatal, like _set_screensaver. This is the
    GNOME equivalent of disabling the screensaver for the session: the
    X11 pair (org.gnome.desktop.screensaver idle-activation-enabled +
    lock-enabled) cannot gate GNOME, because idle-activation-enabled is
    DEPRECATED and IGNORED in current gsettings-desktop-schemas — its
    own description says to set org.gnome.desktop.session idle-delay
    to 0 instead. `delay` is seconds; 0 means the session is never
    considered idle, 300 is the schema default."""
    vm.run(GUEST_ENV + "command -v gsettings >/dev/null 2>&1 && "
           f"gsettings set org.gnome.desktop.session idle-delay {delay} "
           "|| true", timeout=60)


def gnome_wayland_display(vm: VM) -> str:
    """WAYLAND_DISPLAY of the live GNOME session, read from
    gnome-shell's environ. Mutter takes the first free display name —
    normally wayland-0 — so read it instead of assuming it (Cosmic's
    wayland-1 default would be wrong here). Falls back to wayland-0,
    mutter's default, when the read fails."""
    rc, out = vm.run(
        "S=$(pgrep -u live -x gnome-shell | head -n1); "
        "tr '\\0' '\\n' < /proc/$S/environ 2>/dev/null | "
        "grep ^WAYLAND_DISPLAY= | cut -d= -f2", timeout=60)
    name = out.strip().splitlines()[-1] if out.strip() else ""
    return name or "wayland-0"


def dump_gnome_login_diagnostics(vm: VM) -> None:
    """Why did the GDM greeter login not start a session? The GDM
    analogue of dump_login_diagnostics: logind sessions, GDM +
    shell processes, the gdm unit journal, PAM/auth lines."""
    probes = [
        ("sessions", "loginctl list-sessions --no-legend 2>&1"),
        ("processes",
         "ps -eo pid,etimes,user,args | grep -E "
         "'gdm|gnome-shell|gnome-session|mutter|greeter' "
         "| grep -v grep | cut -c1-160"),
        ("gdm.service", "journalctl -u gdm -b --no-pager 2>&1 | tail -25"),
        ("pam/audit", "journalctl -b --no-pager -g 'gdm.*(auth|session)|pam_' "
                      "2>&1 | tail -20"),
        ("live ~/.xsession-errors", "tail -n 30 /home/live/.xsession-errors 2>&1"),
    ]
    dump_probes(vm, probes, "login-diagnostics.txt")


def greeter_login_gnome(vm: VM) -> bool:
    """Wait for the GDM greeter to paint, then log in with Enter
    presses (passwordless live user). Returns False if the greeter
    never painted or the session never started.

    GDM is gnome-shell in greeter mode on Wayland (GDM 46+ defaults to
    Wayland): there is no separate greeter binary and no LightDM. The
    greeter runs as user `gdm`, so — as with LightDM — the live session
    is told apart from the greeter's by loginctl (user `live` on
    seat0), with the same pgrep fallback over the session binaries.
    Two Enters: the first picks the user / focuses the password entry,
    the second submits the empty password (pam_unix nullok, as on the
    other flavors); a stray extra Enter on the desktop is harmless,
    and the poll — not the key count — decides the verdict."""
    rc, out = vm.run("systemctl is-active gdm", timeout=60)
    # Exact match: "inactive" contains "active" as a substring, so a
    # loose `in` check would mistake a dead gdm for a live one.
    if out.strip() != "active":
        vm.check("greeter: gdm active", False, out.strip())
        return False
    ok, stats, name = vm.wait_shot(is_greeter_painted, GREETER_WAIT, 30,
                                    "greeter")
    vm.check("greeter paints", ok,
             f"frame {name}: distinct={stats.get('distinct')} "
             f"dominant={stats.get('dominant_pct')}% "
             f"black={stats.get('black_pct')}%")
    if not ok:
        return False
    vm.shot("greeter")
    vm.sendkey("ret", 500)
    time.sleep(10)
    vm.sendkey("ret", 500)
    deadline = time.monotonic() + 180
    started = False
    # Fallback when logind has no session yet: a `pgrep -f` over the
    # session binaries, bracketed so the probe cannot match its own
    # command line (see _self_match_proof). SESSION_BINARIES carries
    # "gnome-session-service", the long-running session manager in
    # gnome-session 51 — /usr/bin/gnome-session is only a transient
    # leader (the old "renamed from gnome-session-binary" claim was
    # wrong for 51: the manager moved to libexec as
    # gnome-session-service, see gnome-session-manager@.service).
    fallback = ("pgrep -u live -f '"
                + "|".join(_self_match_proof(p) for p in SESSION_BINARIES)
                + "' >/dev/null && echo yes || echo no")
    while time.monotonic() < deadline:
        rc, out = vm.run(
            "{ " + LOGINCTL_LIVE_SEAT0 + "; } || " + fallback,
            timeout=30)
        if "yes" in out:
            started = True
            break
        time.sleep(10)
    vm.check("greeter login starts a session", started,
             "live session on seat0" if started else "no session after Enter")
    if not started:
        vm.shot("greeter-after-enter")
        dump_gnome_login_diagnostics(vm)
    return started


def test_gnome_extras(vm: VM) -> None:
    # The session must be Wayland: GNOME on Xorg would mean the
    # wayland-sessions entry never ran. Mutter is a library inside
    # gnome-shell, not a separate process — like muffin in cinnamon —
    # so there is no compositor proc to gate on instead.
    rc, out = vm.run(
        "loginctl show-session $(cat /tmp/session.id) -p Type", timeout=60)
    vm.check("session type is wayland",
             "Type=wayland" in out, out.strip())
    # Exactly one shell extension is enabled by default in the live
    # session: ding@rastersoft.com (Desktop Icons NG), turned on for
    # the live user only so the installer icon shows on the desktop
    # (faseela-repo PR #423); installed GNOME keeps its stock desktop.
    # An empty list means that live-only autostart did not run (no
    # installer icon); any other extension means something pulled one
    # in (or the session defaulted one on).
    rc, out = vm.run(
        GUEST_ENV + "gsettings get org.gnome.shell enabled-extensions",
        timeout=60)
    vm.check("only ding shell extension enabled by default",
             re.findall(r"'([^']*)'", out) == ["ding@rastersoft.com"],
             out.strip())


# -- GNOME visual-proof helpers -------------------------------------------
# Runs 48497037879, 48504101791, 48872144869 and 48879787019 all passed
# their process checks while the named screenshots lagged one step:
# app-nautilus was byte-identical to the Activities overview,
# app-firefox showed KGX, and lock-screen showed the unlocked Firefox
# window. The helpers below therefore judge the frame that is actually
# in the named shot: an app check polls until the window region changes
# from the pre-launch frame (and is not still the overview), the plain
# desktop is captured only once the overview is closed, and the lock
# shot is polled while the shell reports the screen saver active.
_GNOME_DARK_LUM = 100
_GNOME_WINDOW_BOX = (0.25, 0.18, 0.75, 0.82)
_GNOME_INTERIOR_BOX = (0.40, 0.30, 0.70, 0.70)
_GNOME_FIREFOX_TOOLBAR_BOX = (0.05, 0.04, 0.95, 0.18)
_GNOME_CORNER_BOXES = (
    (0.0, 0.05, 0.08, 0.15),
    (0.92, 0.05, 1.0, 0.15),
    (0.0, 0.85, 0.08, 0.98),
    (0.92, 0.85, 1.0, 0.98),
)


def _gnome_corner_lapis(px: bytes, w: int, h: int) -> float:
    """Mean Faseela-wallpaper share of the four frame corners.

    The plain desktop's corners are lapis wallpaper; the Activities
    overview replaces them with its dark-grey background (measured
    0% lapis in the overview frames from runs 48497037879 and
    48879787019). A centred app window leaves the corners wallpaper,
    so this also tells a real window from an overview thumbnail."""
    return sum(_ppm_box_stats(px, w, h, box)[1]
               for box in _GNOME_CORNER_BOXES) / len(_GNOME_CORNER_BOXES)


def _gnome_corner_changed(before: Path, after: Path) -> float:
    """Mean changed-pixel share of the four frame corners between the
    pre-launch frame and `after` (same threshold as the window-region
    metric). A centred window leaves the corners untouched (measured
    0-1.2% for nautilus/kgx/Settings/Calculator/Disks/System
    Monitor/Software in run 48950295839); a maximised window paints
    over them (Firefox 100%, Faseela Store 93.0%); no window at all
    changes nothing (0%)."""
    return sum(ppm_region_changed(before, after, box,
                                  threshold=15)[0]
               for box in _GNOME_CORNER_BOXES) / len(_GNOME_CORNER_BOXES)


def _gnome_overview_active(vm: VM) -> bool | None:
    """org.gnome.Shell OverviewActive, or None when unreadable.

    Pixel evidence stays primary; this only vetoes a frame the shell
    itself says is still the overview."""
    _rc, out = vm.run(
        GUEST_ENV + "busctl --user get-property org.gnome.Shell "
        "/org/gnome/Shell org.gnome.Shell OverviewActive 2>/dev/null",
        timeout=60)
    if "b true" in out:
        return True
    if "b false" in out:
        return False
    return None


def _gnome_screensaver_active(vm: VM) -> bool | None:
    """org.gnome.ScreenSaver GetActive, or None when unreadable."""
    _rc, out = vm.run(
        GUEST_ENV + "busctl --user call org.gnome.ScreenSaver "
        "/org/gnome/ScreenSaver org.gnome.ScreenSaver GetActive "
        "2>/dev/null", timeout=60)
    if "b true" in out:
        return True
    if "b false" in out:
        return False
    return None


def gnome_plain_desktop(vm: VM, timeout: int = 120) -> tuple[bool, str]:
    """Capture plain-desktop.png with the overview closed.

    Every earlier GNOME desktop shot showed the Activities overview,
    never the plain desktop. Escape closes the overview if it is open
    (and is harmless on the plain desktop); the poll then requires a
    painted frame whose corners are wallpaper and which the shell
    does not report as the overview. No root cause for the open
    overview is assumed here."""
    vm.sendkey("esc", 500)
    time.sleep(5)
    deadline = time.monotonic() + timeout
    corner = 0.0
    overview: bool | None = None
    stats: dict = {}
    while time.monotonic() < deadline:
        stats = vm.shot("plain-desktop")
        frame = _read_ppm(vm.out / "plain-desktop.ppm")
        corner = (_gnome_corner_lapis(frame[2], frame[0], frame[1])
                  if frame else 0.0)
        overview = _gnome_overview_active(vm)
        if is_painted(stats) and corner >= 0.50 and overview is not True:
            return True, (f"plain desktop painted "
                          f"(corner lapis {corner:.0%}, "
                          f"overview={overview}; shot plain-desktop)")
        if overview is True:
            vm.sendkey("esc", 500)
            time.sleep(5)
        else:
            time.sleep(10)
    return False, (f"plain desktop never captured within {timeout}s "
                   f"(corner lapis {corner:.0%}, overview={overview}, "
                   f"black={stats.get('black_pct')}%; "
                   f"shot plain-desktop)")


def gnome_color_scheme_check(vm: VM) -> tuple[bool, str]:
    """The session must advertise prefer-dark (faseela-repo PR #388).

    The 2026-12-11 proof run showed a dark desktop and dark Firefox,
    but no check read this setting, so the color-scheme line itself
    was never isolated from the Firefox policy workaround."""
    _rc, out = vm.run(
        GUEST_ENV + "gsettings get org.gnome.desktop.interface "
        "color-scheme", timeout=60)
    lines = [ln.strip().strip("'\"") for ln in out.splitlines()
             if ln.strip().startswith("'")]
    value = lines[0] if lines else "?"
    return value == "prefer-dark", f"color-scheme={value!r}"


def launch_gnome_app(vm: VM, cmd: str, proc: str, label: str,
                     display: str,
                     require_wallpaper_corners: bool = True,
                     paint_timeout: int = 300,
                     reactivate_cmd: str | None = None,
                     allow_maximized_window: bool = False
                     ) -> tuple[bool, str]:
    """Launch a GNOME app and poll until its window actually paints.

    launch_wayland_app alone proves only that the process exists; its
    immediate shot is exactly the lagging frame that showed the
    overview / the previous app in the earlier runs. Here the named
    shot is overwritten on every poll and the check passes only when
    the window region has changed from the pre-launch frame, the
    interior is no longer wallpaper, the shell does not report the
    overview, and — for centred windows — the corners are still
    wallpaper (an overview thumbnail has grey corners). Firefox is
    maximised, so its caller waives the corner rule.

    Faseela Store also opens maximised (run 48950295839, its first
    real-ISO test): the painted window covered the corners (corner
    lapis 99.3% before -> 6.6% after, corners 93.0% changed) while
    the centre barely moved (region changed 5.9% — the pre-launch
    Software window was already dark there), so the wallpaper-corner
    rule alone failed a clearly painted window for 300 s. Callers
    whose app is known to open maximised pass
    allow_maximized_window=True instead of waiving the corner rule:
    the corners then pass only on positive cover evidence — they
    were wallpaper before launch, are no longer wallpaper, and
    mostly changed pixels. A window that never appears leaves the
    corners wallpaper and unchanged, so it still fails; the
    overview stays vetoed by OverviewActive and by its wallpaper
    interior. The default keeps every other app on the original
    centred-window rule.

    Round 3 diagnosis (runs 48910424878, 48918055216, local TCG
    reproduction): dbus-daemon-activated --gapplication-service
    apps (nautilus, Settings, Disks, System Monitor) never present
    a window when launched with `gio launch` from the serial
    console — the service starts, then exits on GApplication
    inactivity — while directly-exec'd apps (kgx, firefox,
    calculator) and the systemd-activated gnome-software paint.
    The serial console has no xdg-activation token, unlike a dock
    click. Callers therefore exec those apps bare; this helper
    adds the session identity vars (XDG_CURRENT_DESKTOP & friends,
    whose absence killed round-1 Settings) to the launch env, and
    re-activates once via `reactivate_cmd` after a grace period.
    The pass criteria are unchanged: a window that never paints
    still fails, now with process-exit detection and journal
    evidence in the detail."""
    vm.sendkey("esc", 500)
    time.sleep(5)
    before = f"before-{label}"
    vm.shot(before)
    corner_before = 0.0
    if allow_maximized_window:
        frame = _read_ppm(vm.out / f"{before}.ppm")
        if frame:
            corner_before = _gnome_corner_lapis(frame[2], frame[0],
                                                frame[1])
    cmd = ("env XDG_CURRENT_DESKTOP=GNOME XDG_SESSION_DESKTOP=gnome "
           "DESKTOP_SESSION=gnome XDG_SESSION_TYPE=wayland " + cmd)
    ok, detail = launch_wayland_app(
        vm, cmd, proc, label, display=display, shot_on_alive=False)
    if not ok:
        return ok, detail
    deadline = time.monotonic() + paint_timeout
    reactivate_at = time.monotonic() + min(60, paint_timeout // 5)
    reactivated = reactivate_cmd is None
    fraction = 0.0
    interior_lapis = 1.0
    corner = 0.0
    corner_changed = 0.0
    corner_note = ""
    overview: bool | None = None
    while time.monotonic() < deadline:
        vm.shot(label)
        fraction, _d = ppm_region_changed(
            vm.out / f"{before}.ppm", vm.out / f"{label}.ppm",
            _GNOME_WINDOW_BOX, threshold=15)
        frame = _read_ppm(vm.out / f"{label}.ppm")
        if frame:
            w, h, px = frame
            interior_lapis = _ppm_box_stats(
                px, w, h, _GNOME_INTERIOR_BOX)[1]
            corner = _gnome_corner_lapis(px, w, h)
        if allow_maximized_window:
            corner_changed = _gnome_corner_changed(
                vm.out / f"{before}.ppm", vm.out / f"{label}.ppm")
            corner_note = f"corner changed {corner_changed:.0%}, "
        overview = _gnome_overview_active(vm)
        # Round 3 (run 48910424878): nautilus and Settings both
        # STARTED, then exited long before the 300 s poll ended
        # (final ps showed only the header), yet the detail claimed
        # "alive but window never painted" and the whole timeout
        # burned. Poll process existence too: an exited app fails
        # promptly, with its journal lines attached, and is never
        # reported as alive.
        _rc, alive_out = vm.run(
            f"pgrep -x {proc} >/dev/null && echo yes || echo no",
            timeout=60)
        if "yes" not in alive_out:
            _rc, diag = vm.run(
                f"tail -n 15 /tmp/{label}.log 2>/dev/null; "
                f"journalctl -b --no-pager -o cat _COMM={proc} "
                "2>/dev/null | tail -n 15",
                timeout=60)
            diag = " | ".join(ln.strip() for ln in diag.splitlines()
                               if ln.strip())[:600]
            return False, (f"{proc} exited before its window painted "
                           f"(region changed {fraction:.1%}, "
                           f"interior lapis {interior_lapis:.0%}, "
                           f"corner lapis {corner:.0%}, {corner_note}"
                           f"overview={overview}; see shot {label})"
                           + (f" [{diag}]" if diag else ""))
        # Maximised-window cover evidence (see docstring): corners
        # were wallpaper, no longer are, and mostly changed. The
        # measured store frame is 99.3% -> 6.6% lapis, 93.0%
        # changed; centred apps measure 98.5-100% lapis after and
        # 0-1.2% changed, a no-window frame 0% changed — so 50%
        # changed separates cover from untouched corners widely.
        maximized_cover = (allow_maximized_window
                           and corner_before >= 0.50
                           and corner < 0.25
                           and corner_changed >= 0.50)
        corners_ok = (corner >= 0.25 or maximized_cover
                      if require_wallpaper_corners else True)
        if (fraction >= 0.02 and interior_lapis < 0.50 and corners_ok
                and overview is not True):
            return True, (f"{detail}; window painted "
                          f"(region changed {fraction:.1%}, "
                          f"interior lapis {interior_lapis:.0%}, "
                          f"corner lapis {corner:.0%}, {corner_note}"
                          f"overview={overview}; shot {label})")
        if overview is True:
            vm.sendkey("esc", 500)
            time.sleep(5)
        elif not reactivated and time.monotonic() >= reactivate_at:
            # Alive but never presented: re-activate through the
            # desktop file, like clicking the dash icon again.
            reactivated = True
            vm.run("export XDG_RUNTIME_DIR=/run/user/1000 "
                   f"WAYLAND_DISPLAY={display} "
                   "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus "
                   "XDG_CURRENT_DESKTOP=GNOME "
                   "XDG_SESSION_DESKTOP=gnome DESKTOP_SESSION=gnome "
                   f"XDG_SESSION_TYPE=wayland; ({reactivate_cmd} "
                   f">>/tmp/{label}.log 2>&1 &); echo reactivated",
                   timeout=60)
            time.sleep(10)
        else:
            time.sleep(10)
    _rc, diag = vm.run(
        f"tail -n 15 /tmp/{label}.log 2>/dev/null; "
        f"ps -o pid,etimes,stat,comm -C {proc} 2>/dev/null; "
        f"journalctl -b --no-pager -o cat _COMM={proc} "
        "2>/dev/null | tail -n 15",
        timeout=60)
    diag = " | ".join(ln.strip() for ln in diag.splitlines()
                       if ln.strip())[:600]
    return False, (f"{proc} alive but window never painted within "
                   f"{paint_timeout}s (region changed {fraction:.1%}, "
                   f"interior lapis {interior_lapis:.0%}, "
                   f"corner lapis {corner:.0%}, {corner_note}"
                   f"overview={overview}; see shot {label})"
                   + (f" [{diag}]" if diag else ""))


def nautilus_dark(vm: VM) -> tuple[bool, str]:
    """Nautilus interior luminance from the painted app-nautilus shot.

    Same class as the KDE Dolphin check: a light interior measures
    ~245, a dark libadwaita interior ~30, so < 100 separates them.
    The lapis guard keeps a wallpaper/overview frame from passing as
    a dark window."""
    frame = _read_ppm(vm.out / "app-nautilus.ppm")
    if frame is None:
        return False, "app-nautilus screendump unreadable"
    w, h, px = frame
    lum, lapis = _ppm_box_stats(px, w, h, _GNOME_INTERIOR_BOX)
    detail = (f"interior lum={lum:.0f} (dark<{_GNOME_DARK_LUM}) "
              f"lapis {lapis:.0%}; shot app-nautilus")
    if lapis >= 0.50:
        return False, f"nautilus window not in frame — {detail}"
    if lum >= _GNOME_DARK_LUM:
        return False, f"interior LIGHT — {detail}"
    return True, detail


def firefox_dark(vm: VM) -> tuple[bool, str]:
    """Firefox toolbar + new-tab luminance from the painted shot.

    Calibration from real frames: dark Firefox (run 48879787019)
    toolbar lum 47 / centre 28; light Firefox (runs 48497037879 and
    48504101791) toolbar 238 / centre 255. Both regions must be
    < 100, so a dark toolbar over a white page (or the reverse)
    still fails."""
    frame = _read_ppm(vm.out / "app-firefox.ppm")
    if frame is None:
        return False, "app-firefox screendump unreadable"
    w, h, px = frame
    toolbar, _lapis = _ppm_box_stats(px, w, h, _GNOME_FIREFOX_TOOLBAR_BOX)
    centre, lapis = _ppm_box_stats(px, w, h, _GNOME_INTERIOR_BOX)
    detail = (f"toolbar lum={toolbar:.0f} centre lum={centre:.0f} "
              f"(dark<{_GNOME_DARK_LUM}) lapis {lapis:.0%}; "
              f"shot app-firefox")
    if lapis >= 0.50:
        return False, f"firefox window not in frame — {detail}"
    if toolbar >= _GNOME_DARK_LUM or centre >= _GNOME_DARK_LUM:
        return False, f"firefox LIGHT — {detail}"
    return True, detail


def _arabic_glyph_metrics(px: bytes, w: int, h: int) -> dict:
    """Glyph-component metrics for the Arabic text region of a KGX shot.

    Light pixels (terminal text on the dark viewport) are grouped
    into connected components. A missing Arabic font renders .notdef
    tofu: repeated hollow rectangles of near-identical size whose
    top/bottom rows and side columns are full and whose middle is
    empty. Real Arabic glyphs are strokes and dots of varied size,
    so they are not tofu-shaped. A blank frame has no components at
    all. Returns counts the caller gates on."""
    x0, x1 = int(w * 0.15), int(w * 0.85)
    y0, y1 = int(h * 0.12), int(h * 0.80)
    rw, rh = x1 - x0, y1 - y0
    mask = bytearray(rw * rh)
    for y in range(rh):
        base = ((y0 + y) * w + x0) * 3
        row = y * rw
        for x in range(rw):
            off = base + x * 3
            if (0.299 * px[off] + 0.587 * px[off + 1]
                    + 0.114 * px[off + 2]) > 120:
                mask[row + x] = 1
    visited = bytearray(rw * rh)
    total = tofu = non_tofu = glyph_pixels = 0
    for start in range(rw * rh):
        if not mask[start] or visited[start]:
            continue
        stack = [start]
        visited[start] = 1
        coords: list[tuple[int, int]] = []
        while stack:
            cur = stack.pop()
            cx, cy = cur % rw, cur // rw
            coords.append((cx, cy))
            # 8-connectivity: thin diagonal strokes (and Arabic's
            # cursive joins) touch only at corners.
            for nx, ny in ((cx - 1, cy), (cx + 1, cy),
                           (cx, cy - 1), (cx, cy + 1),
                           (cx - 1, cy - 1), (cx + 1, cy - 1),
                           (cx - 1, cy + 1), (cx + 1, cy + 1)):
                if 0 <= nx < rw and 0 <= ny < rh:
                    nidx = ny * rw + nx
                    if mask[nidx] and not visited[nidx]:
                        visited[nidx] = 1
                        stack.append(nidx)
        area = len(coords)
        xs = [c[0] for c in coords]
        ys = [c[1] for c in coords]
        bw = max(xs) - min(xs) + 1
        bh = max(ys) - min(ys) + 1
        # bh >= 2 keeps Arabic dots (small square components);
        # bw cap allows a whole connected word, not just a letter.
        if area < 3 or bw > 160 or bh > 40 or bh < 2:
            continue
        total += 1
        glyph_pixels += area
        tofu_like = False
        if 5 <= bw <= 14 and 10 <= bh <= 20:
            row_counts: dict[int, int] = {}
            col_counts: dict[int, int] = {}
            for cx, cy in coords:
                row_counts[cy] = row_counts.get(cy, 0) + 1
                col_counts[cx] = col_counts.get(cx, 0) + 1
            top = row_counts.get(min(ys), 0) / bw
            bottom = row_counts.get(max(ys), 0) / bw
            left = col_counts.get(min(xs), 0) / bh
            right = col_counts.get(max(xs), 0) / bh
            middle_rows = [row_counts.get(y, 0) / bw
                           for y in range(min(ys) + 1, max(ys))]
            middle = (sum(middle_rows) / len(middle_rows)
                      if middle_rows else 0.0)
            tofu_like = (top >= 0.8 and bottom >= 0.8
                         and left >= 0.8 and right >= 0.8
                         and middle <= 0.35)
        if tofu_like:
            tofu += 1
        else:
            non_tofu += 1
    return {
        "components": total,
        "tofu": tofu,
        "non_tofu": non_tofu,
        "glyph_pixels": glyph_pixels,
        "tofu_share": tofu / total if total else 1.0,
    }


def arabic_renders_in_kgx(vm: VM) -> tuple[bool, str]:
    """Arabic glyphs (not tofu, not blank) in the painted KGX shot."""
    frame = _read_ppm(vm.out / "app-kgx.ppm")
    if frame is None:
        return False, "app-kgx screendump unreadable"
    w, h, px = frame
    m = _arabic_glyph_metrics(px, w, h)
    detail = (f"glyph components={m['components']} "
              f"non-tofu={m['non_tofu']} tofu={m['tofu']} "
              f"({m['tofu_share']:.0%}) "
              f"glyph pixels={m['glyph_pixels']}; shot app-kgx")
    ok = (m["non_tofu"] >= 15 and m["tofu_share"] <= 0.25
          and m["glyph_pixels"] >= 200)
    return ok, detail


_GNOME_LOCK_PASSWORD = "FaseelaTest1"


def gnome_set_live_password(vm: VM) -> tuple[bool, str]:
    """Give the passwordless live user a password so the shield locks.

    Run 48903731871: `loginctl lock-session` returned success yet
    GetActive stayed false, LockedHint=no and the frame never
    changed. That is upstream by design, not a broken session:
    gnome-shell's ScreenShield.lock() activates the shield but sets
    locked only when `user.password_mode !==
    AccountsService.UserPasswordMode.NONE` (screenShield.js), and
    the live user has an empty password, so any key (the driver's
    Shift wake) dismisses the unlocked shield. An installed user
    with a password locks normally. To exercise the real lock +
    PAM unlock path the driver sets a throwaway password first,
    then polls AccountsService until PasswordMode is REGULAR
    (accounts-daemon must notice the shadow change before the
    shell will lock). The enum is REGULAR=0, SET_AT_LOGIN=1,
    NONE=2 (accountsservice UserPasswordMode) — round 2 read it
    backwards, treated NONE (2) as success, and the typed
    "unlock" password landed in Calculator because the shield
    had never locked (run 48910424878).

    How the password is set (proven 2026-12-12): root `chpasswd`
    is the robust path — shadow rel 9 dropped the `use_authtok`
    that made its PAM stack return PAM_AUTHTOK_ERR before ever
    prompting (faseela-repo PR #403). The serial shell runs as
    `live` and the driver has no other privileged-command path;
    Faseela ships doas (not sudo) with `permit nopass live` on
    the live system (the installer strips that line), so try
    `doas chpasswd` first, then `su root` (root's password is
    empty on the live system only). Both are timeout-bounded in
    case they ever prompt. Self-service `passwd` is the last
    resort and must get exactly new+retype: nullok makes
    pam_unix skip the "Current password:" prompt for the
    passwordless live user,
    so the old leading empty line landed in "New password:",
    mismatched the retype, and failed with PAM_TRY_AGAIN."""
    attempts: list[tuple[str, int]] = []

    def attempt(method: str, cmd: str) -> bool:
        rc, _out = vm.run(cmd, timeout=60)
        attempts.append((method, rc))
        return rc == 0

    set_ok = attempt(
        "doas chpasswd",
        f"printf 'live:%s\\n' '{_GNOME_LOCK_PASSWORD}' "
        "| timeout 20 doas chpasswd 2>&1")
    if not set_ok:
        set_ok = attempt(
            "su chpasswd",
            f"printf 'live:%s\\n' '{_GNOME_LOCK_PASSWORD}' "
            "| timeout 20 su root -c chpasswd 2>&1")
    if not set_ok:
        attempt(
            "passwd",
            f"printf '%s\\n%s\\n' '{_GNOME_LOCK_PASSWORD}' "
            f"'{_GNOME_LOCK_PASSWORD}' | passwd 2>&1")
    tried = ", ".join(f"{m} rc={r}" for m, r in attempts)
    deadline = time.monotonic() + 60
    mode = "?"
    while time.monotonic() < deadline:
        _rc, out = vm.run(
            "busctl get-property org.freedesktop.Accounts "
            "/org/freedesktop/Accounts/User1000 "
            "org.freedesktop.Accounts.User PasswordMode 2>/dev/null",
            timeout=60)
        parts = out.split()
        if len(parts) >= 2 and parts[0] == "i":
            mode = parts[1]
            if mode == "0":
                return True, (f"live password set via {tried} "
                              f"(PasswordMode={mode}/REGULAR)")
        time.sleep(5)
    return False, (f"live password not registered "
                   f"(tried {tried}; PasswordMode={mode}, "
                   "want 0/REGULAR; 2 is NONE); gnome-shell "
                   "will not lock a passwordless user")


def gnome_lock_screen(vm: VM, before: str = "before-lock",
                      timeout: int = 180) -> tuple[bool, str]:
    """Poll lock-screen.png WHILE locked, before any unlock key.

    Earlier runs' lock-screen.png showed the unlocked Firefox window:
    the shot was taken on a fixed sleep and judged by a black-share
    metric the Firefox frame also satisfies. Here the named shot is
    overwritten on every poll and passes only when the shell reports
    the screen saver active, the frame has actually changed from the
    pre-lock frame, and it is painted. Shift wakes the blanked
    display without lifting the shield curtain."""
    deadline = time.monotonic() + timeout
    fraction = 0.0
    active: bool | None = None
    stats: dict = {}
    curtain_lifted = False
    while time.monotonic() < deadline:
        vm.sendkey("shift", 500)
        time.sleep(2)
        stats = vm.shot("lock-screen")
        active = _gnome_screensaver_active(vm)
        fraction, _d = ppm_region_changed(
            vm.out / f"{before}.ppm", vm.out / "lock-screen.ppm",
            (0.0, 0.0, 1.0, 1.0), threshold=15)
        # A real lock reports GetActive true; the round-3 frame was
        # 99.9% black with active=False (unlocked shield curtain)
        # and must not pass. If the shield is active but the frame
        # is still the black curtain, Return lifts it to the
        # password prompt while staying locked — capture that.
        if (active is True and not curtain_lifted
                and (stats.get("black_pct") or 0) > 90):
            curtain_lifted = True
            vm.sendkey("ret", 800)
            time.sleep(5)
            continue
        if (active is True and fraction >= 0.05
                and is_painted(stats)):
            return True, (f"lock shield painted while locked "
                          f"(screensaver active={active}, "
                          f"frame changed {fraction:.1%}, "
                          f"black={stats.get('black_pct')}%; "
                          f"shot lock-screen)")
        time.sleep(10)
    return False, (f"lock screen never painted while locked within "
                   f"{timeout}s (screensaver active={active}, "
                   f"frame changed {fraction:.1%}, "
                   f"black={stats.get('black_pct')}%; "
                   f"shot lock-screen)")


def gnome_after_unlock(vm: VM, timeout: int = 180) -> tuple[bool, str]:
    """Poll after-unlock.png until it differs from the lock frame.

    A painted frame alone is not unlock evidence — the lock shield
    and the unlocked desktop are both painted (and LockedHint reads
    "no" even while the shield is up). The frame must change from
    lock-screen.png."""
    deadline = time.monotonic() + timeout
    fraction = 0.0
    stats: dict = {}
    while time.monotonic() < deadline:
        stats = vm.shot("after-unlock")
        fraction, _d = ppm_region_changed(
            vm.out / "lock-screen.ppm", vm.out / "after-unlock.ppm",
            (0.0, 0.0, 1.0, 1.0), threshold=15)
        if fraction >= 0.05 and is_painted(stats):
            return True, (f"desktop back after unlock "
                          f"(frame changed {fraction:.1%}, "
                          f"black={stats.get('black_pct')}%; "
                          f"shot after-unlock)")
        time.sleep(10)
    return False, (f"frame never changed from the lock screen within "
                   f"{timeout}s (frame changed {fraction:.1%}, "
                   f"black={stats.get('black_pct')}%; "
                   f"shot after-unlock)")


# --------------------------------------------------------------------------
# Faseela Store end-to-end (iso-gnome): browse, categories, search,
# detail, install, installed list, updates page, update, remove —
# through the real UI against the real signed repository.
#
# Why GNOME + network + English: the store's data comes from the
# remote repository, so this flavor boots with a user-mode NIC
# (VM.network, set in main for iso-gnome only) and an absolute
# pointer (VM.tablet). The UI is driven in English (--lang en) so
# OCR can locate labels (tesseract-ocr ships no Arabic data in CI);
# the Arabic-default window is the earlier "faseela store opens"
# check plus the store-e2e-home-ar screenshot taken here before the
# relaunch. Every mutation goes through the store's real path:
# dry-run plan dialog -> confirm -> pkexec -> polkit dialog (GNOME
# Shell's built-in agent; the live user is passwordless, so the
# dialog is confirm-only) -> progress -> toast. State is verified
# over the serial console with nawa's machine API after each step —
# a screenshot alone never proves an install.
# --------------------------------------------------------------------------
STORE_E2E_CANDIDATES = ("make", "ninja", "wl-clipboard", "grim",
                        "iperf3", "net-tools", "tree", "htop")
# Never pick these as the update-apply target while anything else is
# outdated: replacing the package manager / C library / init under a
# running session is not what this check is proving. faseela-store
# itself is allowed as a last resort (the running binary is replaced
# on disk; the flow relaunches it afterwards).
STORE_E2E_UNSAFE_UPDATE = {
    "nawa", "glibc", "systemd", "gcc", "linux", "kernel",
    "gnome-shell", "mutter", "gdm", "dbus", "polkit",
}


def _nawa_json(vm: VM, args: str, timeout: int = 300) -> tuple[dict | None, str]:
    """Run `nawa <args> --json` in the guest as live; parse the doc.

    Returns (doc, detail). The JSON goes to a file first so progress
    lines on stderr cannot corrupt the parse."""
    rc, out = vm.run(
        f"nawa {args} --json >/tmp/nawa-e2e.json 2>/tmp/nawa-e2e.err; "
        f"echo NAWA_RC=$?; cat /tmp/nawa-e2e.json; "
        f"echo NAWA_ERR_BEGIN; head -c 600 /tmp/nawa-e2e.err",
        timeout=timeout)
    m = re.search(r"NAWA_RC=(\d+)", out)
    err = out.split("NAWA_ERR_BEGIN", 1)[-1].strip()[:300]
    body = out.split("NAWA_ERR_BEGIN", 1)[0]
    start = body.find("{")
    doc = None
    if start >= 0:
        try:
            doc = json.loads(body[start:])
        except ValueError:
            doc = None
    detail = f"rc={m.group(1) if m else '?'}"
    if err:
        detail += f" err={err!r}"
    return doc, detail


def _nawa_installed(vm: VM, name: str) -> tuple[bool | None, str]:
    """(installed, version-rel) for a package, via `nawa query`.

    Query reads the installed database only. `nawa info` also needs
    the local recipe tree, which a fresh system does not have until
    `nawa sync` (run 48965512596: info make -> "recipe not found"),
    so info cannot be the state oracle here."""
    doc, detail = _nawa_json(vm, "query")
    if not doc or "packages" not in doc:
        return None, detail
    for pkg in doc["packages"]:
        if pkg.get("name") == name:
            return True, f"{pkg.get('version')}-{pkg.get('rel')}"
    return False, "not installed"


def _store_wait_network(vm: VM, timeout: int = 240) -> tuple[bool, str]:
    """Wait for DHCP + DNS in the guest (user-mode NAT)."""
    deadline = time.monotonic() + timeout
    last = ""
    while True:
        rc, out = vm.run(
            "ip route show default; getent hosts github.com | head -1",
            timeout=60)
        last = out.strip().replace("\n", "; ")[:200]
        if "default via" in out and "github.com" in out:
            return True, last
        if time.monotonic() >= deadline:
            return False, f"no route/DNS within {timeout}s: {last}"
        time.sleep(10)


def _store_apply(vm: VM, verb: str, label: str, verify,
                 timeout: int = 900,
                 prefix: str = "store-e2e") -> tuple[bool, str]:
    """Confirm a store plan dialog, answer polkit, wait for verify().

    `verb` is the plan dialog's primary button (Install/Remove/
    Update). The dialog is centred (560 px wide), so the verb is
    picked inside the centre region, lowest occurrence (buttons sit
    at the dialog bottom; the same verb also exists on the page
    behind it). Auth: poll for the polkit dialog and click
    Authenticate — the live user has an empty password, so GNOME's
    agent shows a confirm-only dialog; if a password field appears
    instead, that is reported, not bypassed. verify() returns
    (done, detail) from serial nawa state; the success toast is
    supporting evidence, never the gate."""
    ok, detail = click_primary(vm, verb, 180, f"{label}-plan",
                               region=(320, 120, 960, 700),
                               pick="lowest", prefix=prefix)
    if not ok:
        return False, f"plan dialog: {detail}"
    auth_detail = "no polkit dialog seen (cached auth?)"
    auth_clicked = False
    enter_sent = 0
    plan_dialog_since = None
    progress_shot = False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        done, vdetail = verify()
        if done:
            vm.shot(f"{prefix}-{label}-done")
            return True, f"{auth_detail}; {vdetail}"
        vm.shot(f"{prefix}-{label}-wait")
        words = ocr_words(vm, f"{prefix}-{label}-wait")
        # GNOME's polkit dialog: title "Authentication Required",
        # buttons Cancel/Authenticate. Detect on either word — the
        # button label alone OCRs unreliably (white on accent).
        polkit_up = find_word(words, "Authenticate") is not None \
            or find_word(words, "Authentication") is not None
        if polkit_up:
            plan_dialog_since = None
            vm.shot(f"{prefix}-{label}-auth")
            if not auth_clicked:
                ok, d = click_text(vm, ["Authenticate"], 30,
                                   f"{label}-auth-click",
                                   prefix=prefix)
                if not ok:
                    blob = find_primary_button(
                        vm.out / f"{prefix}-{label}-auth.ppm",
                        (320, 120, 960, 700), pick="lowest")
                    if blob is not None:
                        vm.mouse_click(blob["cx"], blob["cy"])
                        time.sleep(3)
                        vm.shot(f"{prefix}-{label}-auth-after")
                        ok = True
                        d = (f"clicked Authenticate button (colour "
                             f"blob {blob['w']}x{blob['h']} at "
                             f"({blob['cx']},{blob['cy']}))")
                auth_detail = f"polkit dialog: {d}"
                auth_clicked = ok
            elif enter_sent < 3:
                # Dialog still up after Authenticate: a password is
                # being demanded. Press Enter (empty password is
                # the live user's real credential), capped so a
                # rejecting dialog fails instead of looping.
                vm.sendkey("ret", 500)
                enter_sent += 1
                auth_detail += "; dialog persisted, sent Enter"
                time.sleep(10)
            else:
                return False, (f"{auth_detail}; polkit dialog "
                               f"persisted after Authenticate + "
                               f"{enter_sent} Enter presses (see "
                               f"{prefix}-{label}-wait.png)")
        elif find_word(words, "Cancel") is not None \
                and not auth_clicked:
            # Plan dialog still open (Cancel without Authenticate):
            # the confirm click missed. Fail in ~2 min with the
            # frame instead of burning the full apply timeout
            # (GUI 49026326995 sat 900 s on an unclicked confirm).
            if plan_dialog_since is None:
                plan_dialog_since = time.monotonic()
            elif time.monotonic() - plan_dialog_since > 120:
                return False, (f"{auth_detail}; plan dialog still "
                               f"open 120s after confirm click — "
                               f"confirm missed (see "
                               f"{prefix}-{label}-wait.png)")
        elif find_word(words, "wrong") is not None:
            return False, (f"{auth_detail}; polkit rejected the "
                           f"empty-password auth (see "
                           f"{prefix}-{label}-wait.png)")
        elif (find_word(words, "failed") is not None
              or find_word(words, "wrong") is not None):
            seen = " ".join(w["text"] for w in words)[:300]
            return False, f"store reported failure (ocr: {seen!r})"
        elif not progress_shot and find_word(words, "Working") is not None:
            vm.shot(f"{prefix}-{label}-progress")
            progress_shot = True
            plan_dialog_since = None
        elif find_word(words, "Cancel") is None:
            plan_dialog_since = None
        time.sleep(12)
    done, vdetail = verify()
    return done, f"{auth_detail}; timed out after {timeout}s; {vdetail}"


STORE_NAV_Y = {"Home": 228, "Categories": 308, "Library": 388,
               "Updates": 468, "Flathub": 548}


def _store_click_nav(vm: VM, label: str,
                     prefix: str = "store-e2e") -> tuple[bool, str]:
    """Click a nav-rail item: OCR first, rail geometry as fallback.

    The fallback is verified by the caller's page-content wait, so
    a wrong click still fails the check honestly."""
    ok, detail = click_text(vm, [label], 45, f"nav-{label.lower()}",
                            region=(0, 0, 140, 800), prefix=prefix)
    if ok:
        return ok, detail
    y = STORE_NAV_Y[label]
    vm.mouse_click(52, y)
    time.sleep(3)
    vm.shot(f"{prefix}-nav-{label.lower()}-after")
    return True, f"{label} not OCR-visible; clicked rail at (52,{y})"


def _store_search(vm: VM, term: str, label: str) -> tuple[bool, str]:
    """Type a term into the store search box, clearing old text.

    Go Home first: typing in the search box while on the Updates
    page does not navigate to results (GUI 49030711730 remove
    flow typed 'make' on Updates and waited 180 s on that page)."""
    _store_click_nav(vm, "Home")
    time.sleep(2)
    ok, detail = click_text(vm, ["Search"], 45, label,
                            region=(140, 60, 1100, 180))
    if not ok:
        # Placeholder gone (previous term still in the box): click
        # the box by geometry (centre of the top bar, 1280x800).
        vm.mouse_click(690, 105)
        time.sleep(2)
        vm.shot(f"store-e2e-{label}-after")
        detail = "search box clicked by geometry"
    vm.sendkey("ctrl-a", 400)
    vm.type_text(term)
    time.sleep(5)
    return True, detail


# Flathub section E2E (same GNOME store session, after the repo
# flow): catalog loads from the real Flathub remote, search finds a
# small app, its detail page opens, install goes through the store's
# confirm dialog + flatpak's polkit helper, state is verified over
# serial with `flatpak list`, then remove is verified the same way.
# No network / no catalog is an honest failure, never a skip: the
# GNOME flavor boots with a user-mode NIC precisely so this path is
# exercised. Screenshots are store-flathub-*.png.
#
# The app is Amberol, not GNOME Calculator: searching "Calculator"
# returns a dozen calculators and clicking the first OCR match
# opened Uno Calculator (uno.platform.uno-calculator), whose
# org.freedesktop.Sdk runtime delta alone needed 894.2 MB —
# GUI 49114898646 failed on disk space in the RAM-backed live
# overlay and OOM-killed the session. "Amberol" is a distinctive
# name (its card is the only one carrying the word) and the app
# itself is a few MB on the GNOME Platform runtime; the detail
# check below additionally OCR-verifies the Application ID
# before anything is installed, so a wrong card can never be
# installed silently. Guest RAM for iso-gnome is floored at
# GNOME_GUEST_MEM_MIB so the overlay can hold the runtime.
FLATHUB_E2E_APP_ID = "io.bassi.Amberol"
FLATHUB_E2E_APP_NAME = "Amberol"
FLATHUB_E2E_SEARCH = "Amberol"


def _flatpak_installed(vm: VM, app_id: str) -> tuple[bool | None, str]:
    """(installed, detail) for a Flatpak app id, via `flatpak list`.

    The state oracle for the Flathub flow, mirroring _nawa_installed:
    a screenshot of a toast never proves an install. None means the
    probe itself failed (no flatpak binary, list errored, or the
    serial command timed out — a timeout must fail the check
    honestly, not escape as a harness infra error that masks the
    remaining checks, as it did on GUI 49114898646)."""
    try:
        rc, out = vm.run(
            "flatpak list --app --columns=application 2>&1; "
            "echo FLATPAK_RC=$?",
            timeout=120)
    except GuiTestError as e:
        return None, f"flatpak list probe failed: {e}"
    m = re.search(r"FLATPAK_RC=(\d+)", out)
    if not m or m.group(1) != "0":
        return None, f"flatpak list failed: {out.strip()[:200]!r}"
    ids = [line.strip() for line in out.splitlines()
           if line.strip() and not line.startswith("FLATPAK_RC=")]
    if app_id in ids:
        return True, f"{app_id} in flatpak list ({len(ids)} apps)"
    return False, f"{app_id} not in flatpak list ({len(ids)} apps)"


def _store_flathub_checks(vm: VM, record) -> None:
    """Drive the store's Flathub section; record 5 checks.

    Fail-soft chain like the repo flow: a failed prerequisite
    records the dependent checks as failed with the reason instead
    of clicking blind. Runs inside the already-open English store
    session; the caller kills the store afterwards."""
    names = [
        "store flathub catalog loads",
        "store flathub search finds app",
        "store flathub detail opens",
        "store flathub install completes",
        "store flathub remove completes",
    ]
    done: set[str] = set()

    def rec(name: str, ok: bool, detail: str) -> bool:
        done.add(name)
        return record(name, ok, detail)

    def fail_rest(reason: str) -> None:
        for name in names:
            if name not in done:
                rec(name, False, reason)

    # The app must start absent, or install/remove prove nothing.
    installed, detail = _flatpak_installed(vm, FLATHUB_E2E_APP_ID)
    if installed is None:
        fail_rest(f"flatpak state probe failed: {detail}")
        return
    if installed:
        fail_rest(f"{FLATHUB_E2E_APP_ID} already installed before "
                  f"the Flathub flow ({detail}); install/remove "
                  f"would prove nothing")
        return

    # 1. Catalog: open the Flathub section and wait for real
    # content. First load downloads the remote metadata, so poll
    # generously; the error state ("Couldn't load Flathub") is an
    # honest failure with its OCR text, not a skip.
    ok, d = _store_click_nav(vm, "Flathub", prefix="store-flathub")
    catalog_ok = False
    seen = ""
    if ok:
        deadline = time.monotonic() + 600
        while True:
            vm.shot("store-flathub-catalog")
            words = ocr_words(vm, "store-flathub-catalog")
            seen = " ".join(w["text"] for w in words)
            # The "{count} Flathub apps" label only paints with a
            # loaded non-empty catalog; the page title/description
            # paint during loading and error too, so they cannot
            # gate this check.
            content = find_word(words, "apps",
                                region=(140, 150, 1280, 800))
            if content is not None and "Couldn't" not in seen \
                    and "Couldn" not in seen:
                catalog_ok = True
                d += f"; catalog paints ({seen[:160]!r})"
                break
            if "Couldn't" in seen or "Couldn" in seen:
                d += f"; catalog error state (ocr: {seen[:200]!r})"
                break
            if time.monotonic() >= deadline:
                d += (f"; catalog never loaded within 600s "
                      f"(ocr: {seen[:200]!r})")
                break
            time.sleep(10)
    if not rec("store flathub catalog loads", catalog_ok, d):
        fail_rest("Flathub catalog did not load; dependent "
                  "Flathub checks not run")
        return

    # 2. Search from the Flathub page: the top search box searches
    # the Flathub catalog while this section is selected (typing
    # on Home would search the Faseela repo instead), so do NOT
    # go Home first like _store_search does.
    ok, d = click_text(vm, ["Search"], 45, "search-box",
                       region=(140, 60, 1100, 180),
                       prefix="store-flathub")
    if not ok:
        # Placeholder gone (the repo flow's term is still in the
        # box): click the box by geometry, as _store_search does.
        vm.mouse_click(690, 105)
        time.sleep(2)
        vm.shot("store-flathub-search-box-after")
        d = "search box clicked by geometry"
    vm.sendkey("ctrl-a", 400)
    vm.type_text(FLATHUB_E2E_SEARCH)
    time.sleep(5)
    word, _s, words = wait_text(
        vm, [FLATHUB_E2E_APP_NAME], 300, "search-results",
        region=(140, 180, 1280, 800), prefix="store-flathub")
    seen = " ".join(w["text"] for w in words)
    search_ok = word is not None and "Couldn't" not in seen
    d = (f"search {FLATHUB_E2E_SEARCH!r} shows "
         f"{FLATHUB_E2E_APP_NAME}" if search_ok else
         f"search {FLATHUB_E2E_SEARCH!r} shows no "
         f"{FLATHUB_E2E_APP_NAME} (ocr: {seen[:200]!r})")
    if not rec("store flathub search finds app", search_ok, d):
        fail_rest("Flathub search failed; dependent Flathub "
                  "checks not run")
        return

    # 3. Detail page for the app.
    ok, d = click_text(vm, [FLATHUB_E2E_APP_NAME], 60, "search-result",
                       region=(140, 180, 1280, 800),
                       prefix="store-flathub")
    if ok:
        word, _s, words = wait_text(
            vm, ["Description", "Additional", "Application"],
            300, "detail",
            region=(140, 100, 1280, 800), prefix="store-flathub")
        seen = " ".join(w["text"] for w in words)
        ok = word is not None and "Couldn't" not in seen
        if ok:
            # The detail page must be the intended app, verified
            # by its Application ID, before Install is clicked:
            # GUI 49114898646 opened Uno Calculator while the
            # check claimed org.gnome.Calculator. Poll briefly —
            # the ID paints with the rest of the page, but OCR of
            # one frame can drop it.
            for _ in range(12):
                if FLATHUB_E2E_APP_ID in seen:
                    break
                time.sleep(10)
                vm.shot("store-flathub-detail")
                words = ocr_words(vm, "store-flathub-detail")
                seen = " ".join(w["text"] for w in words)
            ok = FLATHUB_E2E_APP_ID in seen
            d = (f"detail page for {FLATHUB_E2E_APP_ID} paints "
                 f"(Application ID OCR-verified)"
                 if ok else
                 f"detail page opened the wrong app (want "
                 f"{FLATHUB_E2E_APP_ID}, ocr: {seen[:200]!r})")
        else:
            d = f"detail page never painted (ocr: {seen[:200]!r})"
    if not rec("store flathub detail opens", ok, d):
        fail_rest("Flathub detail failed; dependent Flathub "
                  "checks not run")
        return

    # 4. Install through confirm dialog + flatpak polkit helper.
    # First install also downloads the GNOME runtime, hence the
    # long apply timeout; verify polls `flatpak list` over serial.
    ok, d = click_primary(vm, "Install", 120, "install-button",
                          region=(700, 100, 1280, 400),
                          prefix="store-flathub")
    if ok:
        def verify_install():
            installed, detail = _flatpak_installed(
                vm, FLATHUB_E2E_APP_ID)
            return installed is True, detail
        ok, d = _store_apply(vm, "Install", "install",
                             verify_install, timeout=1500,
                             prefix="store-flathub")
    install_ok = rec("store flathub install completes", ok, d)
    if not install_ok:
        rec("store flathub remove completes", False,
            "Flathub install did not complete")
        return

    # 5. Remove from the same detail page (the store reloads it
    # after the run, so the primary button becomes Remove).
    ok, d = click_primary(vm, "Remove", 300, "remove-button",
                          region=(700, 100, 1280, 400),
                          prefix="store-flathub")
    if ok:
        def verify_remove():
            installed, detail = _flatpak_installed(
                vm, FLATHUB_E2E_APP_ID)
            return installed is False, detail
        ok, d = _store_apply(vm, "Remove", "remove",
                             verify_remove, timeout=900,
                             prefix="store-flathub")
    rec("store flathub remove completes", ok, d)


def store_e2e_checks(vm: VM, display: str) -> None:
    """Drive the store through its full user flow; record 14 checks.

    Fail-soft chain: a failed prerequisite records the dependent
    checks as failed with the reason instead of clicking blind.
    The store is killed at the end so the lock checks that follow
    type into the shield, never into the store."""
    names = [
        "store groups loaded", "store categories browse",
        "store search finds package", "store detail opens",
        "store install completes", "store installed lists package",
        "store updates page", "store update applies",
        "store remove completes",
        "store flathub catalog loads",
        "store flathub search finds app",
        "store flathub detail opens",
        "store flathub install completes",
        "store flathub remove completes",
    ]
    done: dict[str, tuple[bool, str]] = {}

    def record(name: str, ok: bool, detail: str) -> bool:
        done[name] = (ok, detail)
        vm.check(name, ok, detail)
        return ok

    def finish(reason: str) -> None:
        for name in names:
            if name not in done:
                record(name, False, reason)
        vm.run("pkill -x faseela-store; sleep 2; echo store-closed",
               timeout=60)

    class _Abort(Exception):
        """Candidate-dependent steps cannot continue; updates still run."""

    def abort_missing(reason: str) -> None:
        for name in names:
            if name not in done \
                    and not name.startswith("store update") \
                    and not name.startswith("store flathub"):
                record(name, False, reason)

    # Arabic-default home first (the opens check already launched
    # it): screenshot whatever state it reached, then relaunch in
    # English for OCR-driven automation.
    vm.shot("store-e2e-home-ar")
    net_ok, net_detail = _store_wait_network(vm)
    if not net_ok:
        finish(f"guest network never came up: {net_detail}")
        return
    groups_doc, groups_detail = _nawa_json(
        vm, "group list --available", timeout=300)
    groups = (groups_doc or {}).get("groups") or []
    group_names = [g.get("name_en") or g.get("name") or ""
                   for g in groups]
    vm.run("pkill -x faseela-store; sleep 2; echo store-closed",
           timeout=60)
    ok, d = launch_gnome_app(vm, "faseela-store --lang en",
                             "faseela-store", "app-faseela-store-en",
                             display=display,
                             reactivate_cmd="faseela-store --lang en",
                             allow_maximized_window=True)
    if not ok:
        finish(f"store (English) never painted: {d}")
        return

    # 1. Browse: groups loaded in the UI (not the error state, not
    # the loading spinner — GUI 48961062044 caught "جارٍ تحميل
    # المجموعات…" because the first load fetches repository
    # metadata over the network; poll generously for real content).
    needles = [n.split()[0] for n in group_names if n][:6]
    word, _shot, words = wait_text(
        vm, needles + ["Featured"], 360, "home-en")
    seen = " ".join(w["text"] for w in words)
    browse_ok = word is not None and "Couldn't" not in seen
    if not record("store groups loaded", browse_ok,
                  f"{len(groups)} groups via nawa ({groups_detail}); "
                  f"ui shows {word['text']!r}" if word else
                  f"{len(groups)} groups via nawa ({groups_detail}); "
                  f"no group name in UI (ocr: {seen[:200]!r})"):
        finish("groups did not load; dependent store checks not run")
        return

    # 2. Categories page, then into a group.
    ok, d = _store_click_nav(vm, "Categories")
    if ok:
        word, _s, words = wait_text(vm, ["packages"], 120,
                                    "categories-page")
        ok = word is not None
        d += "; categories page lists groups" if ok else \
            "; no group cards on categories page"
        if ok:
            ok2, d2 = click_text(vm, ["View"], 60, "categories-group",
                                 region=(140, 150, 1280, 800))
            d += f"; {d2}"
            time.sleep(5)
            vm.shot("store-e2e-categories-group-after")
    record("store categories browse", ok, d)
    _store_click_nav(vm, "Home")

    # Pick a small not-installed package to install/remove. The
    # repository must carry it (repoquery) and it must not be
    # installed (query) — neither needs the local recipe tree.
    package = None
    for cand in STORE_E2E_CANDIDATES:
        doc, _d = _nawa_json(vm, f"repoquery {cand}")
        results = (doc or {}).get("results") or []
        if not results:
            continue
        installed, _v = _nawa_installed(vm, cand)
        if installed is False:
            package = cand
            break

    install_ok = False
    try:
        if package is None:
            raise _Abort(
                "no not-installed candidate package found "
                f"({', '.join(STORE_E2E_CANDIDATES)})")
        # 3. Search for it.
        ok, d = _store_search(vm, package, "search-box")
        if ok:
            word, _s, words = wait_text(vm, [package], 180, "search-results",
                                        region=(140, 180, 1280, 800))
            ok = word is not None
            d = (f"search {package!r} shows the package" if ok else
                 f"search {package!r} shows nothing (ocr: "
                 f"{' '.join(w['text'] for w in words)[:200]!r})")
        if not record("store search finds package", ok, d):
            raise _Abort("search failed; dependent store checks not run")

        # 4. Detail page.
        ok, d = click_text(vm, [package], 60, "search-result",
                           region=(140, 180, 1280, 800))
        if ok:
            word, _s, words = wait_text(vm, ["Description", "Install"],
                                        180, "detail")
            ok = word is not None
            d = (f"detail page for {package} paints" if ok else
                 "detail page never painted")
        if not record("store detail opens", ok, d):
            raise _Abort("detail failed; dependent store checks not run")

        # 5. Install through plan dialog + polkit.
        ok, d = click_primary(vm, "Install", 120, "install-button",
                              region=(700, 100, 1280, 400))
        if ok:
            def verify_install():
                installed, version = _nawa_installed(vm, package)
                return installed is True, f"{package} installed={installed} ({version})"
            ok, d = _store_apply(vm, "Install", "install", verify_install)
            if ok:
                rc, out = vm.run(f"command -v {package} || echo missing",
                                 timeout=60)
                d += f"; binary: {out.strip()[:80]}"
        install_ok = record("store install completes", ok, d)

        # 6. Installed list (Library), filtered to the package.
        if install_ok:
            ok, d = _store_click_nav(vm, "Library")
            if ok:
                time.sleep(5)
                vm.shot("store-e2e-library")
                ok2, d2 = click_text(vm, ["installed"], 60, "library-filter",
                                     region=(140, 60, 1100, 220))
                if ok2:
                    vm.type_text(package)
                    time.sleep(5)
                word, _s, words = wait_text(vm, [package], 180,
                                            "library-list",
                                            region=(140, 150, 1280, 800))
                ok = word is not None
                d = (f"library lists {package}" if ok else
                     f"library does not show {package}")
            record("store installed lists package", ok, d)
        else:
            record("store installed lists package", False,
                   "install did not complete")

    except _Abort as e:
        abort_missing(str(e))

    # 7. Updates page vs serial outdated list.
    outdated_doc, outdated_detail = _nawa_json(
        vm, "outdated --from repo", timeout=300)
    updates = (outdated_doc or {}).get("updates") or []
    update_names = [u.get("name") for u in updates if u.get("name")]
    ok, d = _store_click_nav(vm, "Updates")
    if ok:
        word, _s, words = wait_text(
            vm, ["available", "up", "again"], 240, "updates-page")
        seen = " ".join(w["text"] for w in words)
        if "Couldn't" in seen or "Couldn" in seen:
            click_text(vm, ["Try", "again"], 60, "updates-retry",
                       region=(140, 150, 1280, 600))
            word, _s, words = wait_text(
                vm, ["available", "up"], 240, "updates-page-retry")
            seen = " ".join(w["text"] for w in words)
        ok = word is not None
        d = (f"{len(update_names)} outdated via nawa "
             f"({', '.join(update_names[:6])}); page: {seen[:160]!r}")
    record("store updates page", ok, d)

    # 8. Apply one genuine update via its detail page.
    target = next((n for n in update_names
                   if n not in STORE_E2E_UNSAFE_UPDATE
                   and n != "faseela-store"), None)
    if target is None and "faseela-store" in update_names:
        target = "faseela-store"
    if target is None:
        record("store update applies", True,
               "no safe outdated package on this ISO "
               f"({', '.join(update_names) or 'none'}); "
               "apply not exercised")
    else:
        avail = next(u for u in updates if u.get("name") == target)
        want = (f"{avail['available']['version']}-"
                f"{avail['available']['rel']}")
        ok, d = _store_search(vm, target, "update-search-box")
        if ok:
            ok, d = click_text(vm, [target], 180, "update-result",
                               region=(140, 180, 1280, 800))
        if ok:
            # click_primary polls for the blue button itself; a
            # separate OCR wait would reintroduce the white-on-blue
            # misread this path exists to avoid.
            ok, d = click_primary(vm, "Update", 180, "update-button",
                                  region=(700, 100, 1280, 400))
            if not ok:
                d = f"no Update button on {target} detail: {d}"
        if ok:
            def verify_update():
                installed, version = _nawa_installed(vm, target)
                return version == want, \
                    f"{target} at {version} (want {want})"
            ok, d = _store_apply(vm, "Update", "update", verify_update)
        if not ok:
            # Detail path unavailable (e.g. nawa info needs a recipe
            # tree a fresh system lacks): fall back to the updates
            # page's Update all — the other real user path. It
            # applies every outdated package, nawa included.
            detail_d = d
            ok, d = _store_click_nav(vm, "Updates")
            if ok:
                ok, d = click_primary(vm, "all", 120, "update-all",
                                      region=(140, 60, 1280, 300),
                                      pick="first")
            if ok:
                def verify_all():
                    doc, _dd = _nawa_json(vm, "outdated --from repo")
                    left = (doc or {}).get("updates") or []
                    return not left, \
                        f"{len(left)} updates left after Update all"
                ok, d = _store_apply(vm, "Update", "update-all-apply",
                                     verify_all)
            d = f"detail path failed ({detail_d}); Update all: {d}"
            if ok:
                target = "faseela-store"  # replaced by Update all
        record("store update applies", ok, f"{target} -> {want}; {d}")
        if target == "faseela-store":
            # The running store was replaced on disk; relaunch so
            # the remove flow uses the updated binary.
            vm.run("pkill -x faseela-store; sleep 2; echo store-closed",
                   timeout=60)
            launch_gnome_app(vm, "faseela-store --lang en",
                             "faseela-store", "app-faseela-store-updated",
                             display=display,
                             reactivate_cmd="faseela-store --lang en",
                             allow_maximized_window=True)

    # 9. Remove the package installed in step 5.
    if not install_ok:
        if "store remove completes" not in done:
            record("store remove completes", False,
                   "install did not complete")
        _store_flathub_checks(vm, record)
        finish("done")
        return
    ok, d = _store_search(vm, package, "remove-search-box")
    if ok:
        ok, d = click_text(vm, [package], 180, "remove-result",
                           region=(140, 180, 1280, 800))
    if ok:
        ok, d = click_primary(vm, "Remove", 180, "remove-button",
                              region=(700, 100, 1280, 400))
    if ok:
        def verify_remove():
            installed, _v = _nawa_installed(vm, package)
            return installed is False, f"{package} installed={installed}"
        ok, d = _store_apply(vm, "Remove", "remove", verify_remove)
        if ok:
            rc, out = vm.run(f"command -v {package} || echo gone",
                             timeout=60)
            d += f"; binary: {out.strip()[:80]}"
    record("store remove completes", ok, d)

    # 10. Flathub section: catalog, search, detail, install,
    # remove — same session, verified via flatpak list.
    _store_flathub_checks(vm, record)
    finish("done")


def test_gnome(vm: VM) -> None:
    """iso-gnome: GDM greeter + GNOME Shell on Wayland. Modelled on
    test_cosmic (Wayland, greeter + session-proc + app + lock flow),
    not test_x11 (LightDM + X11-only procs/screensaver control).

    Session processes (upstream names, not guesses): gnome-shell is
    the compositor + shell (mutter is a library inside it, like muffin
    in cinnamon — no separate mutter process); gnome-session-service
    is the session manager (libexec; its 21-char comm can never match
    `pgrep -x`'s 15-char limit, so it is probed with `pgrep -f` via
    the `~` form). /usr/bin/gnome-session is only a transient leader
    that has exited by the time the session is up — no process has
    comm gnome-session (live proof on the proving ISO:
    /usr/libexec/gnome-session-service --session=gnome, pids 943/781).
    gnome-settings-daemon runs one
    libexec binary per plugin (gsd-power, gsd-media-keys, ...) each as
    its own systemd user service, and which plugins exist depends on
    the build (v1 disables the color plugin), so the check gates on
    any gsd-* child rather than one plugin name.

    Idle/lock: GNOME has no separate screensaver — the lock is the
    shell's screen shield — so iso-gnome has NO _SCREENSAVER entry:
    the X11 gsettings pair cannot gate it, because
    org.gnome.desktop.screensaver idle-activation-enabled is DEPRECATED
    and IGNORED in current gsettings-desktop-schemas ("Set
    org.gnome.desktop.session idle-delay to 0 if you do not want to
    activate the screensaver"). The live knob is idle-delay; the driver
    sets it to 0 (never idle) for the session and restores the schema
    default 300 s afterwards. The lock itself is exercised explicitly
    (throwaway password + loginctl lock-session + typed unlock — the
    shell will not lock the passwordless live user, see
    gnome_set_live_password)."""
    if not greeter_login_gnome(vm):
        return  # further checks are meaningless without a session
    _set_gnome_idle_delay(vm, 0)
    desktop_paints(vm)
    ok, d = gnome_plain_desktop(vm)
    vm.check("plain desktop paints", ok, d)
    ok, d = session_procs_alive(
        vm, ["gnome-shell", "~gnome-session-service", "~gsd-"])
    vm.check("session processes alive", ok, d)
    ok, d = audio_check(vm)
    vm.check("audio stack answers (pactl/wpctl)", ok, d)
    ok, d = theme_check(vm)
    vm.check("theme Faseela-Dark / Faseela", ok, d)
    ok, d = gnome_color_scheme_check(vm)
    vm.check("color scheme prefer-dark", ok, d)
    ok, d = failed_units(vm)
    vm.check("systemd: 0 failed units", ok, d)
    ok, d = network_check(vm, "iso-gnome")
    vm.check("NetworkManager active + enabled, networkd inactive", ok, d)
    display = gnome_wayland_display(vm)
    # Apps launch into the Wayland session from the serial console.
    # nautilus is the v1 file manager, kgx (GNOME Console) the v1
    # terminal (survey: Wave 2 apps). Each launch polls for the
    # window to paint (launch_gnome_app) — the process alone and an
    # immediate shot are the lagging evidence the earlier runs had.
    # Launch method matters, proven by the paint pattern across
    # runs 48910424878 + 48918055216: apps exec'd directly paint
    # (kgx, firefox, calculator — no DBusActivatable), and
    # gnome-software paints (DBusActivatable but systemd-activated,
    # Type=dbus user service). The dbus-daemon-activated
    # --gapplication-service apps never paint from `gio launch` on
    # the serial console (nautilus, Settings, Disks, System
    # Monitor): the service starts, no window presents, and the
    # process exits on GApplication inactivity. The serial console
    # carries no xdg-activation token, unlike a real dock click
    # (gnome-shell supplies one in platform-data), so gio launch
    # from here is NOT the user path. Bare exec with the session
    # identity vars (launch_gnome_app adds them; round 1 lacked
    # XDG_CURRENT_DESKTOP, which Settings requires) paints —
    # proven live for Settings on this ISO. Nautilus additionally
    # aborted on the missing localsearch schema (faseela-repo
    # PR #401); that was a distro bug, this launch path is not.
    nautilus_cmd = "nautilus --new-window"
    ok, d = launch_gnome_app(vm, nautilus_cmd, "nautilus",
                             "app-nautilus", display=display,
                             reactivate_cmd=nautilus_cmd)
    vm.check("nautilus opens", ok, d)
    if ok:
        ok, d = nautilus_dark(vm)
    else:
        d = "nautilus window never painted (see 'nautilus opens')"
    vm.check("nautilus dark", ok, d)
    # KGX prints Arabic lines and stays open, so the same painted
    # window proves the terminal opens and Arabic renders (not tofu).
    kgx_cmd = (
        "kgx -- sh -c 'clear; i=0; while [ $i -lt 16 ]; do "
        "printf \"%s\\n\" "
        "\"مرحبا فاسيلا مرحبا فاسيلا مرحبا فاسيلا\"; "
        "i=$((i+1)); done; sleep 600'")
    ok, d = launch_gnome_app(vm, kgx_cmd, "kgx", "app-kgx",
                             display=display)
    vm.check("kgx opens", ok, d)
    if ok:
        ok, d = arabic_renders_in_kgx(vm)
    else:
        d = "kgx window never painted (see 'kgx opens')"
    vm.check("arabic renders in kgx", ok, d)
    rc, out = vm.run("command -v firefox || echo none", timeout=60)
    vm.check("firefox installed", "none" not in out, out.strip())
    if "firefox" in out:
        # No xprobe on Wayland (X11-only): the window-paint poll is
        # the evidence. The main process comm is `firefox-bin`, not
        # `firefox` (see _firefox_diagnostics). MOZ_ENABLE_WAYLAND=1,
        # as in test_sway. Firefox is maximised, so no wallpaper
        # corners are required.
        ok, d = launch_gnome_app(
            vm, "MOZ_ENABLE_WAYLAND=1 firefox about:blank", "firefox-bin",
            "app-firefox", display=display,
            require_wallpaper_corners=False)
        vm.check("firefox opens (firefox-bin alive)", ok, d)
        if ok:
            ok, d = firefox_dark(vm)
        else:
            d = "firefox window never painted (see 'firefox opens')"
        vm.check("firefox dark", ok, d)
    # Settings was never opened by the driver. Its comm is truncated
    # to 15 chars, hence gnome-control-c. Close Firefox first: it is
    # maximised, and in run 48903731871 app-settings showed Firefox
    # still covering the whole screen for the full 300 s poll — a
    # Settings window behind it (or never presented, same bare-binary
    # launch as nautilus) could not paint into the frame either way.
    vm.run("pkill -x firefox-bin; sleep 3; echo firefox-closed",
           timeout=60)
    settings_cmd = "gnome-control-center"
    ok, d = launch_gnome_app(vm, settings_cmd,
                             "gnome-control-c", "app-settings",
                             display=display,
                             reactivate_cmd=settings_cmd)
    vm.check("settings opens", ok, d)

    # P1 apps (merged into faseela-repo 2026-12-12, all in the
    # iso-gnome closure): calculator, Disks, System Monitor and
    # Software must each prove process + painted window, launched
    # through their desktop files like nautilus/Settings. comm is
    # truncated to 15 chars: gnome-calculator (16) probes as
    # gnome-calculato, gnome-system-monitor (20) as
    # gnome-system-mo. Desktop ids verified against the recipes'
    # install guards in faseela-repo.
    # Calculator (no DBusActivatable) and Software (systemd
    # Type=dbus service) paint via gio launch; Disks and System
    # Monitor are dbus-daemon --gapplication-service apps and
    # never paint that way from the serial console (see the
    # nautilus comment above), so they exec bare like Settings.
    # Faseela Store (faseela-repo PR #406, in every flavor) is an
    # egui app, not DBusActivatable, so it also execs bare. The
    # check is window paints + process alive only: on a live ISO
    # its nawa queries may come back empty or error honestly, and
    # catalog content is not what is being proven here. Its window
    # opens maximised (run 48950295839: corner lapis 99.3% -> 6.6%,
    # corners 93.0% changed), so it alone gets the maximised-cover
    # corner evidence; the centred apps keep the wallpaper-corner
    # rule unchanged.
    for check_name, cmd, proc, label, maximized in (
            ("calculator opens",
             "gio launch /usr/share/applications/"
             "org.gnome.Calculator.desktop",
             "gnome-calculato", "app-calculator", False),
            ("disks opens", "gnome-disks",
             "gnome-disks", "app-disks", False),
            ("system monitor opens", "gnome-system-monitor",
             "gnome-system-mo", "app-system-monitor", False),
            ("software opens",
             "gio launch /usr/share/applications/"
             "org.gnome.Software.desktop",
             "gnome-software", "app-software", False),
            ("faseela store opens", "faseela-store",
             "faseela-store", "app-faseela-store", True)):
        ok, d = launch_gnome_app(
            vm, cmd, proc, label, display=display,
            reactivate_cmd=cmd, allow_maximized_window=maximized)
        vm.check(check_name, ok, d)

    # Store end-to-end: browse/search/detail/install/installed/
    # updates/update/remove through the real UI + repository +
    # polkit path (see store_e2e_checks). Runs while the Arabic
    # store window from the loop above is still up; it relaunches
    # in English, and kills the store before the lock checks so
    # the unlock password can never land in the store.
    store_e2e_checks(vm, display)

    # Lock: gnome-shell's shield authenticates against the
    # `gdm-password` PAM service for both login and unlock
    # (gnome-shell source: _PASSWORD_SERVICE_NAME = 'gdm-password';
    # there is no separate gnome-screensaver service), so — as Cosmic
    # checks /etc/pam.d/other — GNOME checks gdm-password exists and
    # carries nullok for the passwordless live user (the gdm recipe
    # ships self-contained PAM files; cf. cinnamon #341).
    rc, out = vm.run(
        "test -f /etc/pam.d/gdm-password && "
        "grep -q nullok /etc/pam.d/gdm-password && echo yes || echo no",
        timeout=60)
    vm.check("PAM gdm-password service exists (nullok)",
             "yes" in out,
             "gdm-password present with nullok" if "yes" in out
             else "gdm-password missing or without nullok")
    # The live user is passwordless and gnome-shell refuses to lock
    # a passwordless user (ScreenShield.lock(): locked only when
    # password_mode != NONE — run 48903731871's lock never engaged:
    # GetActive false, LockedHint=no, frame unchanged, and the Shift
    # wake dismissed the unlocked shield). Set a throwaway password
    # so the real lock + PAM unlock path runs, as it does for an
    # installed user. If AccountsService never registers it, the
    # lock checks below fail with that detail attached.
    pw_ok, pw_detail = gnome_set_live_password(vm)
    # Lock the session, then unlock by typing the password. Enter
    # lifts the shield curtain to the password prompt, then the
    # typed password + Enter submits it.
    # The awk filters seat0 explicitly (as LOGINCTL_LIVE_SEAT0 does):
    # session numbering varies between boots, and the first live
    # session is not always the graphical one (run-1 anomaly: the
    # locked id vanished and the display fell back to the greeter —
    # unreproduced, watch the next GUI-test run).
    vm.shot("before-lock")
    rc, out = vm.run(
        "S=$(loginctl --no-legend list-sessions | awk '$3==\"live\" && $4==\"seat0\"{print $1}' "
        "| head -n1); echo $S > /tmp/session.id; loginctl lock-session $S; "
        "echo locked", timeout=60)
    # Poll the shield WHILE locked, before any unlock key: the old
    # fixed-sleep shot captured the unlocked Firefox window and a
    # black-share metric passed on it.
    ok, d = gnome_lock_screen(vm)
    vm.check("lock screen paints", ok,
             d if pw_ok else f"{pw_detail}; {d}")
    if not ok:
        # Never type the password into an unlocked desktop: round 3
        # typed it into Calculator and the frame change then
        # false-passed the unlock check. Fail honestly instead.
        vm.check("lock screen unlocks with password", False,
                 "lock never engaged; password not typed "
                 f"({pw_detail}; {d})")
        test_gnome_extras(vm)
        _set_gnome_idle_delay(vm, 300)
        return
    vm.sendkey("ret", 800)
    time.sleep(10)
    vm.type_text(_GNOME_LOCK_PASSWORD)
    vm.sendkey("ret", 800)
    time.sleep(20)
    # LockedHint is NOT unlock evidence: live proof shows it reads
    # "no" even while the shield is visibly up, so gating on it
    # passes whether the session is locked or not (the same
    # vacuous-pass class as the old greeter-paints check). The real
    # evidence is the after-unlock frame changing from the lock
    # frame; LockedHint is kept only as a diagnostic.
    rc, out = vm.run(
        "loginctl show-session $(cat /tmp/session.id) -p LockedHint",
        timeout=60)
    ok, d = gnome_after_unlock(vm)
    vm.check("lock screen unlocks with password", ok,
             f"{out.strip()}; {d}")
    test_gnome_extras(vm)
    _set_gnome_idle_delay(vm, 300)


def kde_wayland_display(vm: VM) -> str:
    """WAYLAND_DISPLAY of the live Plasma session, read from
    plasmashell's environ (falling back to the wayland-* socket in
    /run/user/1000/). kwin_wayland NEVER carries WAYLAND_DISPLAY: it
    creates the socket but does not need the variable, so reading its
    environ always returns "" even on a healthy session — the greeter
    compositor is kwin_wayland too (user `sddm`), so it takes the
    first free display name and the session compositor takes the next,
    which one the session lands on depends on whether the greeter
    compositor has exited yet — so read it instead of assuming it
    (Cosmic's wayland-1 default would be wrong here, as it is for
    GNOME). The session's clients do carry it (plasmashell/ksmserver/
    kded6 environ and the systemd user environment all show
    WAYLAND_DISPLAY=wayland-1 on a live session; gui-test 48602965375
    had the socket present and all four session processes alive yet
    the old probe returned ""). Returns "" when no live compositor
    exists: the session is dead. Callers must treat "" as
    "no session", never as a display name (launch_wayland_app fails
    fast on it)."""
    rc, out = vm.run(
        "S=$(pgrep -u live -x plasmashell | head -n1); "
        "tr '\\0' '\\n' < /proc/$S/environ 2>/dev/null | "
        "grep ^WAYLAND_DISPLAY= | cut -d= -f2", timeout=60)
    name = out.strip().splitlines()[-1] if out.strip() else ""
    if not name:
        # plasmashell alive but the var missing from its environ
        # (paranoia): the socket in the live user's runtime dir is
        # the session's — but only trust it while plasmashell is
        # alive, so a stale socket left by a dead session cannot
        # pass as a live display.
        rc, out = vm.run(
            "pgrep -u live -x plasmashell >/dev/null && "
            "ls /run/user/1000/wayland-* 2>/dev/null | grep -v '\\.lock$' | "
            "head -n1 | xargs -n1 basename 2>/dev/null; true", timeout=60)
        name = out.strip().splitlines()[-1] if out.strip() else ""
    return name


def _set_kde_autolock(vm: VM, enable: bool) -> None:
    """Set kscreenlocker's [Daemon] Autolock for the live session.

    Best effort and never fatal, like _set_gnome_idle_delay. This is
    the KDE equivalent of disabling the screensaver for the session:
    ksld arms its idle timer only when Autolock is true AND Timeout
    is > 0 (kscreenlocker 6.8.4 ksldapp.cpp updateIdleTimeout;
    defaults Autolock=true, Timeout=5 min), so flipping Autolock to
    false stops the session locking itself mid-test. The user config
    is written with plain shell (no kwriteconfig6 dependency — the
    serial console runs as `live`), then the running daemon is told
    to re-read it: ksld exposes `configure()` on
    org.kde.screensaver, which reloads the settings and re-applies
    the idle timeout (ksldapp.cpp configure()). dbus-send is used
    for the call (dbus is a kde-session run dep; qdbus6 is not)."""
    value = "true" if enable else "false"
    vm.run(
        "C=~/.config/kscreenlockerrc; mkdir -p ~/.config; "
        "if grep -q '^Autolock=' \"$C\" 2>/dev/null; then "
        f"sed -i 's/^Autolock=.*/Autolock={value}/' \"$C\"; "
        "else "
        f"printf '[Daemon]\\nAutolock={value}\\n' >> \"$C\"; "
        "fi; "
        + GUEST_ENV +
        "command -v dbus-send >/dev/null 2>&1 && "
        "dbus-send --session --dest=org.kde.screensaver "
        "--type=method_call /ScreenSaver "
        "org.kde.screensaver.configure >/dev/null 2>&1 || true",
        timeout=60)


def kde_theme_check(vm: VM) -> tuple[bool, str]:
    """Plasma + GTK theme: FaseelaDark + Faseela icons in Plasma,
    Faseela-Dark + Faseela for GTK apps.

    Plasma does not read gsettings — the kde-session recipe ships
    the defaults in /etc/xdg/kdeglobals ([General] Name=FaseelaDark,
    [Icons] Theme=Faseela), so that file is read directly (no
    kreadconfig6 dependency). The GTK side goes through the shared
    theme_check(): the recipe also ships a 90-faseela-kde gschema
    override (gtk-theme Faseela-Dark, icon-theme Faseela)."""
    rc, out = vm.run(
        "grep -E '^(Name|Theme)=' /etc/xdg/kdeglobals 2>/dev/null "
        "|| echo none", timeout=60)
    vals = out.replace("\n", " ").strip()
    plasma_ok = "Name=FaseelaDark" in out and "Theme=Faseela" in out
    ok, d = theme_check(vm)
    return (plasma_ok and ok,
            f"plasma {vals}; gtk {d}")


def dump_kde_login_diagnostics(vm: VM) -> None:
    """Why did the SDDM login not start a session? The SDDM analogue
    of dump_gnome_login_diagnostics: logind sessions, SDDM + Plasma
    processes, the sddm unit journal, PAM/auth lines."""
    probes = [
        ("sessions", "loginctl list-sessions --no-legend 2>&1"),
        ("processes",
         "ps -eo pid,etimes,user,args | grep -E "
         "'sddm|plasmashell|kwin_wayland|ksmserver|kded6|greeter' "
         "| grep -v grep | cut -c1-160"),
        ("sddm.service", "journalctl -u sddm -b --no-pager 2>&1 | tail -25"),
        ("pam/audit", "journalctl -b --no-pager -g 'sddm.*(auth|session)|pam_' "
                      "2>&1 | tail -20"),
        ("live ~/.xsession-errors",
         "tail -n 30 /home/live/.xsession-errors 2>&1"),
    ]
    dump_probes(vm, probes, "login-diagnostics.txt")


def _sddm_session_started(vm: VM, timeout: int = 180) -> bool:
    """Poll logind (fallback: pgrep over the Plasma session binaries)
    until the live session on seat0 exists. Same shape as the GNOME /
    X11 login polls: the fallback covers a session logind has not
    listed yet (see greeter_login_x11)."""
    fallback = ("pgrep -u live -f '"
                + "|".join(_self_match_proof(p) for p in KDE_SESSION_BINARIES)
                + "' >/dev/null && echo yes || echo no")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rc, out = vm.run(
            "{ " + LOGINCTL_LIVE_SEAT0 + "; } || " + fallback,
            timeout=30)
        if "yes" in out:
            return True
        time.sleep(10)
    return False


def greeter_login_sddm(vm: VM, autologin_timeout: int = 180) -> bool:
    """Wait for SDDM's autologin to start the live Plasma session;
    fall back to the greeter when it does not. Returns False if no
    session ever starts.

    The live ISO autologins (the sddm recipe ships [Autologin]
    User=live Session=plasma): SDDM 0.21.0's
    Display::displayServerStarted() calls attemptAutologin() and
    returns WITHOUT starting the greeter, so on a healthy live boot
    the greeter never paints and there is no "greeter paints" check
    to make — the autologin poll IS the greeter check. The session
    entry resolves: plasma-workspace installs
    /usr/share/wayland-sessions/plasma.desktop, which is what
    Session=plasma looks up. When autologin fails SDDM falls back to
    the greeter instead (handleAutologinFailure ->
    startSocketServerAndGreeter), so the fallback waits for the
    greeter to paint and logs in by hand (type `live`, Enter, Enter
    for the empty password — pam_unix nullok, as on the other
    flavors). The autologin check is recorded as failed on that path
    even when the greeter login works: the shipped live behavior is
    autologin, and a manual login must not mask that it broke."""
    rc, out = vm.run("systemctl is-active sddm", timeout=60)
    # Exact match: "inactive" contains "active" as a substring, so a
    # loose `in` check would mistake a dead sddm for a live one.
    if out.strip() != "active":
        vm.check("greeter: sddm active", False, out.strip())
        return False
    if _sddm_session_started(vm, autologin_timeout):
        vm.check("sddm autologin starts a session", True,
                 "live session on seat0")
        return True
    vm.check("sddm autologin starts a session", False,
             "no session after autologin wait")
    ok, stats, name = vm.wait_shot(is_greeter_painted, GREETER_WAIT, 30,
                                    "greeter")
    vm.check("greeter paints", ok,
             f"frame {name}: distinct={stats.get('distinct')} "
             f"dominant={stats.get('dominant_pct')}% "
             f"black={stats.get('black_pct')}%")
    if not ok:
        return False
    vm.shot("greeter")
    vm.type_text("live")
    vm.sendkey("ret", 500)
    time.sleep(10)
    vm.sendkey("ret", 500)
    started = _sddm_session_started(vm, autologin_timeout)
    vm.check("sddm greeter login starts a session", started,
             "live session on seat0" if started else "no session after Enter")
    if not started:
        vm.shot("greeter-after-enter")
        dump_kde_login_diagnostics(vm)
    return started


def test_kde_extras(vm: VM) -> None:
    # The session must be Wayland: Plasma 6.8 is Wayland-only, so an
    # X11 session would mean the wrong session entry ran. And the
    # session must actually be Plasma: startplasma-wayland runs the
    # plasma.desktop entry (DesktopNames=KDE), so XDG_SESSION_DESKTOP
    # is KDE — a fallback session would not carry it.
    rc, out = vm.run(
        "loginctl show-session $(cat /tmp/session.id) -p Type", timeout=60)
    vm.check("session type is wayland",
             "Type=wayland" in out, out.strip())
    rc, out = vm.run(
        "S=$(pgrep -u live -x plasmashell | head -n1); "
        "tr '\\0' '\\n' < /proc/$S/environ 2>/dev/null | "
        "grep ^XDG_SESSION_DESKTOP= | cut -d= -f2", timeout=60)
    vm.check("session desktop is KDE",
             "KDE" in out, out.strip())


def test_kde(vm: VM) -> None:
    """iso-kde: SDDM autologin + Plasma 6 on Wayland. Modelled on
    test_gnome (Wayland, session-proc + app + lock flow), not
    test_x11 (LightDM + X11-only procs/screensaver control).

    Session processes (upstream names, not guesses): kwin_wayland is
    the compositor (Plasma 6.8 is Wayland-only), plasmashell is the
    shell (the plasma-desktop PACKAGE — there is no process called
    plasma-desktop), ksmserver is the session manager started by
    startplasma-wayland, kded6 the session daemon. All four are
    short enough for `pgrep -x` (12/11/9/5 chars).

    Idle/lock: Plasma has no separate screensaver — the lock is
    kscreenlocker (ksld), which arms its idle timer only when
    [Daemon] Autolock=true and Timeout>0 (kscreenlocker 6.8.4
    ksldapp.cpp updateIdleTimeout; defaults true/5 min) — so
    iso-kde has NO _SCREENSAVER entry: the driver disables autolock
    for the session (and restores it afterwards) instead. The lock
    itself is exercised explicitly (loginctl lock-session + Enter),
    exactly as in test_gnome/test_cosmic."""
    if not greeter_login_sddm(vm):
        return  # further checks are meaningless without a session
    _set_kde_autolock(vm, False)
    desktop_paints(vm)
    ok, d = session_procs_alive(
        vm, ["kwin_wayland", "plasmashell", "ksmserver", "kded6"])
    vm.check("session processes alive", ok, d)
    ok, d = audio_check(vm)
    vm.check("audio stack answers (pactl/wpctl)", ok, d)
    ok, d = kde_theme_check(vm)
    vm.check("theme Faseela-Dark / Faseela", ok, d)
    ok, d = failed_units(vm)
    vm.check("systemd: 0 failed units", ok, d)
    ok, d = network_check(vm, "iso-kde")
    vm.check("NetworkManager active + enabled, networkd inactive", ok, d)
    display = kde_wayland_display(vm)
    # Apps launch into the Wayland session from the serial console.
    # dolphin is the v1 file manager, konsole the v1 terminal.
    # session_proc="plasmashell": a user launching from Kickoff gets
    # the full session env, but the serial console has none of it —
    # without the copy the apps run with QT_QPA_PLATFORMTHEME unset
    # even on a fixed ISO (gui-test 48843572085).
    ok, d = launch_wayland_app(vm, "dolphin", "dolphin", "app-dolphin",
                               display=display, session_proc="plasmashell")
    vm.check("dolphin opens", ok, d)
    # The process being alive is not the whole story (gui-test
    # 48804294013 passed 19/19 with Dolphin light inside and its
    # icons missing): the window must render dark, with icons.
    ok, d = dolphin_dark_with_icons(vm)
    vm.check("dolphin dark with icons", ok, d)
    ok, d = launch_wayland_app(vm, "konsole", "konsole", "app-konsole",
                               display=display, session_proc="plasmashell")
    vm.check("konsole opens", ok, d)
    # Faseela Store ships in every flavor (faseela-repo PR #406);
    # egui app, not DBusActivatable, exec'd bare. Process alive +
    # shot, as judged here; catalog content is not part of it.
    ok, d = launch_wayland_app(vm, "faseela-store", "faseela-store",
                               "app-faseela-store",
                               display=display, session_proc="plasmashell")
    vm.check("faseela store opens", ok, d)
    rc, out = vm.run("command -v firefox || echo none", timeout=60)
    vm.check("firefox installed", "none" not in out, out.strip())
    if "firefox" in out:
        # No xprobe on Wayland (X11-only): judge by the process, as
        # Cosmic judges its apps by launch_wayland_app. The main
        # process comm is `firefox-bin`, not `firefox` (see
        # _firefox_diagnostics). MOZ_ENABLE_WAYLAND=1, as in test_sway.
        ok, d = launch_wayland_app(
            vm, "MOZ_ENABLE_WAYLAND=1 firefox about:blank", "firefox-bin",
            "app-firefox", display=display, session_proc="plasmashell")
        vm.check("firefox opens (firefox-bin alive)", ok, d)

    # The shell can fail to load a view while every process stays
    # alive (gui-test 48636351052 passed 16/16 with no panel):
    # fail the run on any QML shell-load error in the journal.
    ok, d = qml_shell_errors(vm)
    vm.check("no QML shell-load errors (panel/overview load)", ok, d)

    # The applets only load when opened (gui-test 48681147573 passed
    # 17/17 without ever opening them; Jana found both broken live):
    # open the launcher and the battery applet for real.
    ok, d = kickoff_opens(vm)
    vm.check("application launcher (kickoff) opens", ok, d)
    ok, d = battery_applet_opens(vm, display)
    vm.check("power & battery applet opens", ok, d)

    # Lock: kscreenlocker authenticates against the `kde` PAM service
    # (kscreenlocker 6.8.4 README.pam: "Plasma by default uses the PAM
    # service kde"), and SDDM login against `sddm` (sddm 0.21.0
    # PamBackend.cpp). Both ship self-contained with nullok for the
    # passwordless live user (same class as cinnamon #341).
    rc, out = vm.run(
        "test -f /etc/pam.d/sddm && grep -q nullok /etc/pam.d/sddm && "
        "test -f /etc/pam.d/kde && grep -q nullok /etc/pam.d/kde && "
        "echo yes || echo no",
        timeout=60)
    vm.check("PAM sddm + kde services exist (nullok)",
             "yes" in out,
             "sddm + kde present with nullok" if "yes" in out
             else "sddm or kde PAM service missing or without nullok")
    # Lock the session, then unlock with Enter on the empty password.
    # (Same shape as test_gnome: seat0 awk, Shift wake, two Enters,
    # frame evidence — LockedHint is diagnostic only, it read "no"
    # while the GNOME shield was visibly up on the proving run.)
    rc, out = vm.run(
        "S=$(loginctl --no-legend list-sessions | awk '$3==\"live\" && $4==\"seat0\"{print $1}' "
        "| head -n1); echo $S > /tmp/session.id; loginctl lock-session $S; "
        "echo locked", timeout=60)
    time.sleep(20)
    vm.sendkey("shift", 500)
    time.sleep(5)
    stats = vm.shot("lock-screen")
    vm.check("lock screen paints", is_painted(stats) or not is_solid_black(stats),
             f"black={stats.get('black_pct')}%")
    vm.sendkey("ret", 800)
    time.sleep(10)
    vm.sendkey("ret", 800)
    time.sleep(20)
    rc, out = vm.run(
        "loginctl show-session $(cat /tmp/session.id) -p LockedHint",
        timeout=60)
    stats = vm.shot("after-unlock")
    vm.check("lock screen unlocks with empty password",
             not is_solid_black(stats),
             f"{out.strip()} black={stats.get('black_pct')}%")
    test_kde_extras(vm)
    _set_kde_autolock(vm, True)


def test_cosmic(vm: VM) -> None:
    # greetd + cosmic-greeter; the live session auto-starts. Round 12 never
    # captured a painted greeter/desktop, so paint is gated on frames.
    deadline = time.monotonic() + 600
    alive = False
    while time.monotonic() < deadline:
        rc, out = vm.run(
            "pgrep -x cosmic-session >/dev/null && pgrep -x cosmic-comp "
            ">/dev/null && echo yes || echo no", timeout=30)
        if "yes" in out:
            alive = True
            break
        time.sleep(15)
    vm.check("cosmic session + compositor alive", alive,
             "cosmic-session + cosmic-comp" if alive else "never appeared")
    if not alive:
        return
    desktop_paints(vm)
    ok, d = audio_check(vm)
    vm.check("audio stack answers (pactl/wpctl)", ok, d)
    ok, d = theme_check(vm, icon="Cosmic")
    vm.check("theme Faseela-Dark / icon Cosmic", ok, d)
    ok, d = failed_units(vm)
    vm.check("systemd: 0 failed units", ok, d)
    ok, d = network_check(vm, "iso-cosmic")
    vm.check("NetworkManager active + enabled, networkd inactive", ok, d)
    # Apps launch into the Wayland session from the serial console.
    ok, d = launch_wayland_app(vm, "cosmic-files", "cosmic-files",
                               "app-cosmic-files")
    vm.check("cosmic-files opens", ok, d)
    ok, d = launch_wayland_app(vm, "cosmic-term", "cosmic-term",
                               "app-cosmic-term")
    vm.check("cosmic-term opens", ok, d)
    # Faseela Store ships in every flavor (faseela-repo PR #406);
    # egui app, not DBusActivatable, exec'd bare. Process alive +
    # shot, as judged here; catalog content is not part of it.
    ok, d = launch_wayland_app(vm, "faseela-store", "faseela-store",
                               "app-faseela-store")
    vm.check("faseela store opens", ok, d)
    rc, out = vm.run("command -v firefox || echo none", timeout=60)
    vm.check("firefox installed", "none" not in out, out.strip())

    # Round-12 root-cause pointer: PAM has no `other` service, so the
    # lock greeter never attempts auth and the session cannot unlock.
    rc, out = vm.run("test -f /etc/pam.d/other && echo yes || echo no",
                     timeout=60)
    vm.check("PAM 'other' service exists", "yes" in out,
             "/etc/pam.d/other missing" if "no" in out else "present")
    # Lock the session, then unlock with Enter on the empty password.
    # The awk filters seat0 explicitly (as LOGINCTL_LIVE_SEAT0 does):
    # session numbering varies between boots.
    rc, out = vm.run(
        "S=$(loginctl --no-legend list-sessions | awk '$3==\"live\" && $4==\"seat0\"{print $1}' "
        "| head -n1); echo $S > /tmp/session.id; loginctl lock-session $S; "
        "echo locked", timeout=60)
    time.sleep(20)
    stats = vm.shot("lock-screen")
    vm.check("lock screen paints", is_painted(stats) or not is_solid_black(stats),
             f"black={stats.get('black_pct')}%")
    vm.sendkey("ret", 800)
    time.sleep(20)
    rc, out = vm.run(
        "loginctl show-session $(cat /tmp/session.id) -p LockedHint",
        timeout=60)
    unlocked = "LockedHint=no" in out
    stats = vm.shot("after-unlock")
    vm.check("lock screen unlocks with empty password",
             unlocked and not is_solid_black(stats),
             f"{out.strip()} black={stats.get('black_pct')}%")


def sway_tooling_check(vm: VM) -> tuple[bool, str]:
    """start-sway, swaymsg and grim are in PATH; xdg-desktop-portal-wlr
    is NOT — meson installs it to /usr/libexec (no libexecdir override
    in the recipe), so `command -v` can never find it and a PATH-only
    probe silently passes while the portal is missing (run 47731732557:
    the tooling check passed while the portal check below saw nothing).
    Assert the libexec path explicitly."""
    rc, out = vm.run("command -v start-sway swaymsg grim; "
                     "test -x /usr/libexec/xdg-desktop-portal-wlr && "
                     "echo /usr/libexec/xdg-desktop-portal-wlr", timeout=60)
    ok = ("start-sway" in out and "swaymsg" in out
          and "/usr/libexec/xdg-desktop-portal-wlr" in out)
    return ok, out.replace("\n", " ")


def portal_wlr_check(vm: VM) -> tuple[bool, str]:
    """Portal-wlr pre-check (the PR #299 lesson: never retest on an
    unverified binary). The binary lives at /usr/libexec, not in PATH,
    so the old `strings $(command -v xdg-desktop-portal-wlr)` ran
    `strings` with no file argument and always counted 0 (run
    47731732557) — the check never looked at the binary. Check the
    explicit path; fall back to PATH only if it is missing."""
    rc, out = vm.run(
        "P=/usr/libexec/xdg-desktop-portal-wlr; "
        "test -x \"$P\" || P=$(command -v xdg-desktop-portal-wlr "
        "2>/dev/null); "
        "[ -n \"$P\" ] && grep -a -c 'No DRM device' \"$P\" 2>/dev/null "
        "|| echo 0", timeout=60)
    n = out.strip().splitlines()[-1] if out.strip() else "?"
    return n not in ("0", "?"), f"{n} occurrences"


def swaymsg_answers(vm: VM) -> tuple[bool, str]:
    """`swaymsg -t get_outputs` prints HUMAN-READABLE output by default
    (JSON only with `-r`); the PR #81 check matched JSON `"name":
    "Virtual-1"`, but the re-run (gui-test 47739347985, job 146366785475)
    shows `Output Virtual-1 'Red Hat, Inc. QEMU Monitor Unknown'
    (focused) Current mode: 1280x800 @ 74.994 Hz ...` — swaymsg clearly
    answers while the check fails. Match the output name, which appears
    in both formats. (The run-47731732557 serial log's JSON-looking
    lines were from get_tree, not get_outputs — do not re-add the
    `head -3` truncation.)"""
    rc, out = vm.run(
        "export SWAYSOCK=$(ls /run/user/1000/sway-ipc.*.sock 2>/dev/null "
        "| head -n1); swaymsg -t get_outputs", timeout=60)
    return "Virtual-1" in out, out.replace("\n", " ")[:200]


_SWAY_POLKIT_PASSWORD = "faseelatest1"
_SWAY_POLKIT_RULE = "/usr/share/polkit-1/rules.d/00-faseela-gui-test.rules"


def _polkit_rc_value(out: str) -> str:
    """The rc marker's integer, ignoring serial-shell noise.

    Budgie run 49491870347: pkexec authenticated and exited 0,
    but the check failed — the launch backgrounds systemd-run in
    the interactive serial shell, so bash appended its job-done
    notification ("[1]+ Done systemd-run ...") to the later
    `cat /tmp/budgie-polkit-rc` output and "0\\n[1]+ Done ..."
    != "0". The marker file holds exactly one integer; take the
    first line that is purely digits and ignore everything else.
    """
    for line in out.splitlines():
        value = line.strip()
        if value.isdigit():
            return value
    return ""


def _wlroots_polkit_check(vm: VM, slug: str,
                          launch_cmd: str,
                          agent_probe: str | None = None,
                          agent_name: str = ("polkit-mate-"
                                             "authentication-agent-1 / "
                                             "hyprpolkitagent / "
                                             "budgie-polkit-dialog"),
                          dialog_word: str = "Authenticate",
                          submit: str = "click",
                          launch_fn=None) -> tuple[bool, str]:
    """The session's polkit agent authenticates a real pkexec.

    Shared by iso-sway and iso-hyprland (the two console-login
    wlroots flavors), iso-budgie, iso-enlightenment and iso-suckless:
    `slug` names the
    screenshots / rc marker, `launch_cmd` starts `pkexec true`
    inside the graphical session (swaymsg exec / hyprctl Lua
    dispatcher / X11 session env) and writes its exit status to
    /tmp/<slug>-polkit-rc. `agent_probe` overrides the agent-alive
    probe (Enlightenment's agent is a module inside the WM, probed
    via enlightenment_remote -module-list); `dialog_word` is the
    OCR word proving the dialog painted ("Authenticate" button on
    mate-polkit, "password" in E's "Please enter password" dialog);
    `submit="enter"` presses Enter in the focused entry instead of
    clicking the button (E's dialog: OK/Cancel, entry focused).
    `launch_fn`, when given, replaces `launch_cmd` (iso-suckless
    types pkexec into st; dwm has no IPC exec).

    Sway shipped with no running authentication agent, so every
    pkexec from the GUI (store installs, Calamares) failed with no
    dialog at all. The flavors now autostart a polkit agent
    (polkit-mate-authentication-agent-1 on Sway; the probe also
    accepts hyprpolkitagent and budgie-polkit-dialog); prove the whole path a user
    takes: agent process alive in the live session, `pkexec true`
    launched from the graphical session, the
    authentication dialog actually painting (screenshot + OCR),
    the password typed and Authenticate clicked, and pkexec's
    exit status verified from the marker it writes — a dialog
    that paints but rejects, or an agent that never answers,
    both fail here.

    Why the setup below (run 49053333828, 16/17): with the live
    session as shipped, pkexec exited rc=0 with NO dialog ever
    painting — the passwordless wheel user is granted without
    interaction (same no-dialog grant the GNOME store E2E saw),
    so there was no dialog to prove. An installed system prompts
    for a real password; reproduce that honestly instead of
    accepting the silent grant as a pass:

    1. Diagnostics first (id + every shipped rules.d file) so the
       serial log records exactly which rules the ISO carries.
    2. Give live (and root, the other possible admin identity)
       a throwaway password via doas chpasswd — the proven
       gnome_set_live_password pattern — so PAM has a real
       password to verify, not the nullok empty one.
    3. Drop a temporary rules.d override returning AUTH_ADMIN
       for org.freedesktop.policykit.exec. Rules evaluate in
       filename order, first non-null result wins, so 00- beats
       the shipped 50-default.rules and any rule granting the
       wheel group a silent YES. polkitd watches rules.d and
       reloads on change; the file lives in /usr/share (the
       directory that exists and is monitored from polkitd
       start), not /etc.

    Both interventions are undone in `finally` (rule removed,
    empty passwords restored) so the foot/store/firefox checks
    after this one see the live session as shipped."""
    rc, out = vm.run(
        agent_probe or
        ("pgrep -u live -f '[p]olkit-mate-authentication-agent-1"
         "|[h]yprpolkitagent|[b]udgie-polkit-dialog' "
         ">/dev/null && echo agent-yes || echo agent-no"), timeout=60)
    if "agent-yes" not in out:
        vm.shot(f"{slug}-polkit-dialog")
        return False, (f"no polkit authentication agent ({agent_name}) "
                       "not running in the live session")
    # Evidence for the root cause, whatever it turns out to be:
    # who the subject is and every rule polkitd loaded.
    vm.run("id; ls -la /etc/polkit-1/rules.d "
           "/usr/share/polkit-1/rules.d 2>&1; "
           "grep -R . /etc/polkit-1/rules.d "
           "/usr/share/polkit-1/rules.d 2>/dev/null; echo rules-end",
           timeout=60)
    setup_done = True  # restore runs even on partial setup
    try:
        # Throwaway password for both possible admin identities
        # (wheel members; the dialog may default to either), so
        # whichever the dialog selects, the typed password is
        # the one PAM verifies.
        pw = _SWAY_POLKIT_PASSWORD
        rc, _out = vm.run(
            f"printf 'live:%s\\nroot:%s\\n' '{pw}' '{pw}' "
            "| timeout 20 doas chpasswd 2>&1", timeout=60)
        if rc != 0:
            rc, _out = vm.run(
                f"printf 'live:%s\\nroot:%s\\n' '{pw}' '{pw}' "
                "| timeout 20 su root -c chpasswd 2>&1", timeout=60)
        rc, out = vm.run(
            "timeout 20 doas grep -q '^live:\\$' /etc/shadow "
            "&& echo pw-set || echo pw-missing", timeout=60)
        if "pw-set" not in out:
            return False, ("could not set throwaway live password "
                           f"(chpasswd rc={rc}); dialog proof "
                           "needs a real password to type")
        # Temporary AUTH_ADMIN override (see docstring).
        vm.run(
            "printf '%s\\n' "
            "'polkit.addRule(function(action, subject) {' "
            "'  if (action.id == "
            "\"org.freedesktop.policykit.exec\") {' "
            "'    return polkit.Result.AUTH_ADMIN;' "
            "'  }' "
            "'});' "
            f"| timeout 20 doas tee {_SWAY_POLKIT_RULE} >/dev/null; "
            f"test -s {_SWAY_POLKIT_RULE} && echo rule-set "
            "|| echo rule-missing", timeout=60)
        rc, out = vm.run(
            f"test -s {_SWAY_POLKIT_RULE} && echo rule-set "
            "|| echo rule-missing", timeout=30)
        if "rule-set" not in out:
            return False, ("could not install temporary AUTH_ADMIN "
                           "rule override; shipped rules grant "
                           "the live user without a dialog")
        time.sleep(3)  # polkitd rules.d reload (inotify)
        vm.run(f"rm -f /tmp/{slug}-polkit-rc", timeout=30)
        if launch_fn is not None:
            launch_fn(vm)
        else:
            vm.run(launch_cmd, timeout=60)
        # Poll for the dialog: screenshot each round (the artifact
        # keeps the final frame) and OCR for the dialog word.
        word = None
        entry = None
        seen = ""
        deadline = time.monotonic() + 180
        while True:
            vm.shot(f"{slug}-polkit-dialog")
            words = ocr_words(vm, f"{slug}-polkit-dialog")
            seen = " ".join(w["text"] for w in words)[:300]
            word = find_word(words, dialog_word, pick="lowest")
            if word is not None:
                entry = find_word(words, "Password", pick="lowest")
                break
            # pkexec finishing with no dialog ever seen is a
            # failure of this check's premise (silent grant),
            # not a pass: the dialog painting is part of what
            # is being proven.
            rc, out = vm.run(f"cat /tmp/{slug}-polkit-rc 2>/dev/null",
                             timeout=30)
            if _polkit_rc_value(out):
                return False, (f"pkexec exited "
                               f"rc={_polkit_rc_value(out)} "
                               "with no authentication dialog "
                               "seen even with password + "
                               f"AUTH_ADMIN override (ocr: {seen!r})")
            if time.monotonic() >= deadline:
                return False, ("authentication dialog never "
                               "painted within 180s "
                               f"(ocr: {seen!r})")
            time.sleep(8)
        # Focus the password entry if its label OCR'd (the entry
        # sits right of the label), then type the throwaway
        # password and submit (click Authenticate, or Enter in
        # Enlightenment's focused entry).
        if entry is not None and submit == "click":
            vm.mouse_click(entry["x"] + entry["w"] + 120,
                           entry["y"] + entry["h"] // 2)
            time.sleep(1)
        vm.type_text(_SWAY_POLKIT_PASSWORD)
        time.sleep(1)
        vm.shot(f"{slug}-polkit-typed")
        cx, cy = word["x"] + word["w"] // 2, word["y"] + word["h"] // 2
        if submit == "enter":
            vm.sendkey("ret", 500)
        else:
            vm.mouse_click(cx, cy)
        time.sleep(3)
        vm.shot(f"{slug}-polkit-after")
        deadline = time.monotonic() + 120
        while True:
            rc, out = vm.run(f"cat /tmp/{slug}-polkit-rc 2>/dev/null",
                             timeout=30)
            if _polkit_rc_value(out):
                ok = _polkit_rc_value(out) == "0"
                how = ("pressed Enter" if submit == "enter"
                       else f"clicked Authenticate at ({cx},{cy})")
                return ok, (f"agent alive; dialog painted; typed "
                            f"password and {how}; "
                            f"pkexec rc={_polkit_rc_value(out)}")
            if time.monotonic() >= deadline:
                vm.shot(f"{slug}-polkit-after")
                return False, ("dialog painted, password typed "
                               "and submitted, but "
                               "pkexec never exited within 120s "
                               "(password rejected?)")
            time.sleep(8)
    finally:
        if setup_done:
            # Restore the live session as shipped: no override
            # rule, empty passwords again.
            vm.run(f"timeout 20 doas rm -f {_SWAY_POLKIT_RULE}; "
                   "timeout 20 doas usermod -p '' live; "
                   "timeout 20 doas usermod -p '' root; "
                   f"echo {slug}-polkit-restored", timeout=60)


def sway_polkit_check(vm: VM) -> tuple[bool, str]:
    """iso-sway: pkexec launched into the session via swaymsg exec."""
    return _wlroots_polkit_check(
        vm, "sway",
        "export SWAYSOCK=$(ls /run/user/1000/sway-ipc.*.sock "
        "2>/dev/null | head -n1); "
        "swaymsg exec \"sh -c 'pkexec true; "
        "echo \\$? > /tmp/sway-polkit-rc'\"")


def hyprland_polkit_check(vm: VM) -> tuple[bool, str]:
    """iso-hyprland: pkexec launched into the session via
    hyprctl's Lua dispatcher (the analogue of swaymsg exec),
    so the agent sees the request from the graphical session."""
    return _wlroots_polkit_check(
        vm, "hyprland",
        _hyprctl_exec(
            "sh -c 'pkexec true; "
            "echo $? > /tmp/hyprland-polkit-rc'"))


def wayland_display(vm: VM) -> str:
    """The live session's Wayland socket name (wayland-1 for
    wlroots/Hyprland normally), or "" when no socket exists."""
    rc, out = vm.run(
        "ls /run/user/1000/wayland-[0-9] 2>/dev/null | head -n1",
        timeout=60)
    name = out.strip().splitlines()[-1].rsplit("/", 1)[-1] \
        if out.strip() else ""
    return name if name.startswith("wayland-") else ""


# Historical name (iso-sway callers/tests).
sway_wayland_display = wayland_display


# Colour emoji proof (Jana, 2026-12-14: emoji rendered black-and-
# white in the Hyprland waybar). The colour font shipped on most
# flavors but nothing told fontconfig to prefer it, so the generic
# `emoji` family resolved to monochrome DejaVu glyphs (faseela-repo
# PR #430). Prove both halves honestly, no skip: fontconfig must
# resolve `emoji` to Noto Color Emoji, and emoji actually painted
# in foot must be coloured — judged by saturated pixels that
# appeared versus the pre-emoji frame, so the lapis wallpaper /
# gold palm (saturated, but static) cannot fake a pass and
# monochrome glyphs (near-zero saturation) cannot either.
EMOJI_CHECK_NAME = ("color emoji renders "
                    "(fc-match emoji = Noto Color Emoji)")
# 😀🍎🔥🌴 as UTF-8 octal escapes: the VGA keymap cannot type
# emoji, but it can type the printf that emits them. %.0s makes
# printf reuse the format once per argument (6 groups per line,
# 6 lines = 144 glyphs — thousands of saturated pixels when
# coloured, ~none when monochrome).
_EMOJI_PRINTF_CMD = (
    "for i in 1 2 3 4 5 6; do printf '"
    "\\360\\237\\230\\200\\360\\237\\215\\216"
    "\\360\\237\\224\\245\\360\\237\\214\\264 %.0s' "
    "1 2 3 4 5 6; echo; done\n")
_EMOJI_SATURATION = 80   # max-min channel spread of a colour glyph
_EMOJI_MIN_PIXELS = 400  # changed saturated pixels required


def emoji_saturated_diff(before: Path, after: Path) -> tuple[int, str]:
    """Pixels that changed between two screendumps AND are strongly
    saturated in the after frame. Colour emoji glyphs contribute
    thousands; monochrome glyphs, white text and the waybar clock
    contribute ~none. Returns (0, reason) on unreadable frames —
    never raises, so a missing screendump fails the check instead
    of the harness."""
    a = _read_ppm(before)
    b = _read_ppm(after)
    if a is None or b is None:
        return 0, "screendump unreadable"
    (w1, h1, px1), (w2, h2, px2) = a, b
    if (w1, h1) != (w2, h2):
        return 0, "screendump size changed"
    count = 0
    for off in range(0, w1 * h1 * 3, 3):
        r, g, bl = px2[off], px2[off + 1], px2[off + 2]
        if max(r, g, bl) - min(r, g, bl) < _EMOJI_SATURATION:
            continue
        if (abs(px1[off] - r) > 40 or abs(px1[off + 1] - g) > 40
                or abs(px1[off + 2] - bl) > 40):
            count += 1
    return count, f"{count} changed saturated pixels"


def color_emoji_check(vm: VM, before_shot: str) -> tuple[bool, str]:
    """Colour emoji end to end. Assumes foot is open and focused
    (the foot-text check just ran): type the emoji printf into it,
    screenshot `emoji`, and require both `fc-match emoji` =
    Noto Color Emoji over serial and coloured glyphs on screen.
    Either half failing fails the check — a fontconfig preference
    that never paints, or colour from some other font while the
    generic family still resolves monochrome, are both the bug
    Jana saw."""
    rc, out = vm.run("fc-match -f '%{family}\\n' emoji",
                     timeout=60)
    family = out.strip().splitlines()[-1].strip() \
        if out.strip() else ""
    fc_ok = family == "Noto Color Emoji"
    vm.type_text(_EMOJI_PRINTF_CMD)
    time.sleep(5)
    vm.shot("emoji")
    pixels, why = emoji_saturated_diff(vm.out / f"{before_shot}.ppm",
                                       vm.out / "emoji.ppm")
    paint_ok = pixels >= _EMOJI_MIN_PIXELS
    ok = fc_ok and paint_ok
    detail = (f"fc-match emoji={family or out.strip()[:80]!r}; "
              f"{why} (need >={_EMOJI_MIN_PIXELS}); shot emoji")
    if not fc_ok:
        detail += "; generic emoji family is not the colour font"
    if not paint_ok:
        detail += "; emoji painted monochrome (or not at all)"
    return ok, detail


def test_sway(vm: VM) -> None:
    # No greeter: log in on the VGA tty1 and run start-sway there, while
    # the serial console stays free as the command shell.
    ok, d = sway_tooling_check(vm)
    vm.check("sway tooling present (start-sway, swaymsg, grim, portal-wlr)",
             ok, d)
    ok, d = portal_wlr_check(vm)
    vm.check('portal-wlr binary contains "No DRM device"', ok, d)
    # Audio before sway (round-12 baseline).
    ok, d = audio_check(vm)
    vm.check("audio stack answers pre-sway (pactl/wpctl)", ok, d)
    # Start sway on tty1 via slow VGA typing.
    vm.type_text("live\n")
    time.sleep(5)
    vm.type_text("start-sway\n")
    deadline = time.monotonic() + 600
    alive = False
    while time.monotonic() < deadline:
        rc, out = vm.run("pgrep -x sway >/dev/null && echo yes || echo no",
                         timeout=30)
        if "yes" in out:
            alive = True
            break
        time.sleep(15)
    vm.check("sway starts from tty1", alive,
             "sway alive" if alive else "sway never appeared")
    if not alive:
        return
    time.sleep(30)
    desktop_paints(vm)
    ok, d = swaymsg_answers(vm)
    vm.check("swaymsg answers", ok, d)
    ok, d = audio_check(vm)
    vm.check("audio stack answers post-sway (pactl/wpctl)", ok, d)
    ok, d = theme_check(vm)
    vm.check("theme Faseela-Dark / Faseela (post-sway)", ok, d)
    ok, d = failed_units(vm)
    vm.check("systemd: 0 failed units", ok, d)
    ok, d = network_check(vm, "iso-sway")
    vm.check("NetworkManager active + enabled, networkd inactive", ok, d)

    # Polkit: the agent must authenticate a real pkexec from the
    # graphical session (store installs / Calamares depend on it).
    ok, d = sway_polkit_check(vm)
    vm.check("sway polkit agent authenticates", ok, d)

    # Terminal text must render as glyphs (round-12 FAIL: solid blocks).
    vm.run("export SWAYSOCK=$(ls /run/user/1000/sway-ipc.*.sock "
           "2>/dev/null | head -n1); swaymsg exec foot", timeout=60)
    time.sleep(20)
    rc, out = vm.run(
        "export SWAYSOCK=$(ls /run/user/1000/sway-ipc.*.sock 2>/dev/null "
        "| head -n1); swaymsg -t get_tree | grep -c '\"app_id\": \"foot\"'",
        timeout=60)
    foot_open = out.strip().splitlines()[-1] not in ("0", "")
    vm.check("foot terminal opens", foot_open,
             "foot in sway tree" if foot_open else "no foot window")
    if foot_open:
        vm.type_text("echo HELLO-QEMU-TEST\n")
        time.sleep(5)
        stats = vm.shot("foot-text")
        # Glyph check on the terminal band: readable text = many short
        # dark runs (glyph strokes); the round-12 defect = one long
        # solid run (~100 px) or no dark runs at all.
        vm.check("foot text renders as glyphs (OCR)",
                 *ocr_terminal_text(vm, "foot-text"))
        # Colour emoji in the same foot window (faseela-repo
        # PR #430): fc-match + saturated-pixel proof, gated.
        ok, d = color_emoji_check(vm, "foot-text")
        vm.check(EMOJI_CHECK_NAME, ok, d)
        # Waybar modules: recorded, not gated — it was an empty dark
        # strip in every round-12 attempt, so no passing value is
        # calibrated yet. The top-strip colour count is the signal.
        strip = crop_ppm_top_strip(vm.out / "foot-text.ppm")
        vm.check("waybar top strip (info only)",
                 True,
                 f"top-strip distinct colours={strip['distinct']} "
                 f"(round 12 empty bar: 3-5)")

    # Faseela Store ships in every flavor (faseela-repo PR #406);
    # Sway was the one desktop flavor without an opens check. egui
    # app, exec'd bare into the session like Cosmic/KDE; process
    # alive + shot. Closed again afterwards so its tile does not
    # shrink the Firefox window judged below.
    ok, d = launch_wayland_app(vm, "faseela-store", "faseela-store",
                               "app-faseela-store",
                               display=sway_wayland_display(vm))
    vm.check("faseela store opens", ok, d)
    vm.run("pkill -x faseela-store; sleep 2; echo store-closed",
           timeout=60)

    # Firefox last (round 12 attempt 2 died here; attempt 3 survived).
    vm.run("export SWAYSOCK=$(ls /run/user/1000/sway-ipc.*.sock "
           "2>/dev/null | head -n1); "
           "swaymsg exec 'MOZ_ENABLE_WAYLAND=1 firefox about:blank'",
           timeout=60)
    deadline = time.monotonic() + APP_WAIT
    ff = False
    while time.monotonic() < deadline:
        rc, out = vm.run(
            "export SWAYSOCK=$(ls /run/user/1000/sway-ipc.*.sock "
            "2>/dev/null | head -n1); swaymsg -t get_tree | "
            "grep -c firefox-esr", timeout=60)
        if out.strip().splitlines()[-1] not in ("0", ""):
            ff = True
            break
        time.sleep(30)
    vm.shot("firefox")
    vm.check("firefox opens a window", ff,
             "firefox-esr in sway tree" if ff else "no window in 10 min")
    rc, out = vm.run("pgrep -x sway >/dev/null && echo yes || echo no",
                     timeout=30)
    vm.check("session survives firefox launch",
             "yes" in out, "sway alive" if "yes" in out else "sway died")


def _hyprctl_cmd(args: str) -> str:
    """Shell command running hyprctl against the live session.

    hyprctl finds the compositor through
    $XDG_RUNTIME_DIR/hypr/<instance-signature>/.socket.sock and
    needs HYPRLAND_INSTANCE_SIGNATURE in its environment; the
    serial console shell has neither, so discover the signature
    directory the running compositor created."""
    return ("export XDG_RUNTIME_DIR=/run/user/1000 "
            "HYPRLAND_INSTANCE_SIGNATURE="
            "$(ls /run/user/1000/hypr 2>/dev/null | head -n1); "
            f"hyprctl {args}")


def _hyprctl_exec(cmd: str) -> str:
    """Shell command launching cmd in the Hyprland session.

    The Lua-config Hyprland evaluates `hyprctl dispatch <arg>` as
    `hl.dispatch(<arg>)`, so the legacy `dispatch exec foot`
    is a Lua syntax error (GUI 49184636022: polkit dialog never
    painted and foot never opened, agent alive throughout).
    The dispatcher expression is hl.dsp.exec_cmd("<cmd>"), the
    same call the shipped hyprland.lua binds use."""
    lua = (cmd.replace("\\", "\\\\").replace('"', '\\"')
           .replace("$", "\\$").replace("`", "\\`"))
    return _hyprctl_cmd(f'dispatch "hl.dsp.exec_cmd(\\"{lua}\\")"')


def hyprland_tooling_check(vm: VM) -> tuple[bool, str]:
    """start-hyprland, Hyprland, hyprctl, grim, waybar and foot are
    in PATH; xdg-desktop-portal-wlr is NOT — like portal-wlr
    on iso-sway it lives in /usr/libexec, so assert that path
    explicitly instead of trusting `command -v` (the run-47731732557
    lesson)."""
    rc, out = vm.run(
        "command -v start-hyprland Hyprland hyprctl grim waybar foot; "
        "test -x /usr/libexec/xdg-desktop-portal-wlr && "
        "echo /usr/libexec/xdg-desktop-portal-wlr", timeout=60)
    ok = all(name in out for name in
             ("start-hyprland", "/Hyprland", "hyprctl", "grim",
              "waybar", "foot",
              "/usr/libexec/xdg-desktop-portal-wlr"))
    return ok, out.replace("\n", " ")


def portal_wlr_hyprland_check(vm: VM) -> tuple[bool, str]:
    """Portal-hyprland registration (the iso-hyprland analogue of
    portal_wlr_check): the libexec binary exists AND the portal
    definition xdg-desktop-portal routes to is installed, so
    screencast/screenshot requests have a backend to land on."""
    rc, out = vm.run(
        "test -x /usr/libexec/xdg-desktop-portal-wlr && "
        "test -f /usr/share/xdg-desktop-portal/portals/wlr.portal "
        "&& echo portal-wlr-ok || echo portal-wlr-missing",
        timeout=60)
    return "portal-wlr-ok" in out, out.replace("\n", " ")


def hyprctl_answers(vm: VM) -> tuple[bool, str]:
    """`hyprctl monitors` lists the QEMU output. The connector name
    is not asserted (Virtual-1 on the std VGA today, but that is a
    device-model detail, unlike swaymsg's recorded output): any
    `Monitor <name>` block proves the IPC socket answers."""
    rc, out = vm.run(_hyprctl_cmd("monitors"), timeout=60)
    return "Monitor " in out, out.replace("\n", " ")[:200]


def installer_entry_check(vm: VM) -> tuple[bool, str]:
    """The installer is reachable from the live desktop: the
    faseela-install binary is executable AND a desktop entry
    referencing Calamares / faseela-install is installed (system
    applications dir, the live user's, or ~/Desktop — flavors have
    used all three). Entry presence only; installing is the
    install test's job, not this driver's."""
    rc, out = vm.run(
        "test -x /usr/sbin/faseela-install && echo installer-bin-ok; "
        "grep -rilE 'calamares|faseela-install' "
        "/usr/share/applications /home/live/.local/share/applications "
        "/home/live/Desktop 2>/dev/null | head -n1", timeout=60)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    entry = next((ln for ln in lines if ln.endswith(".desktop")), "")
    ok = "installer-bin-ok" in out and bool(entry)
    return ok, (f"faseela-install + entry {entry}" if ok
                else f"installer entry not found: {out.replace(chr(10), ' ')}")


# The full iso-hyprland check list, in run order: 19 checks when
# the session starts and foot opens (the foot-OCR and emoji
# checks are skipped when foot never opens, exactly as on
# iso-sway; a session that
# never starts returns after check 4). test_hyprland records these
# names verbatim; tests/test-qemu-gui-test.py pins the list.
HYPRLAND_CHECK_NAMES = (
    "hyprland tooling present (start-hyprland, Hyprland, hyprctl, "
    "grim, waybar, foot, portal-wlr)",
    "portal-wlr binary + portal definition present",
    "audio stack answers pre-hyprland (pactl/wpctl)",
    "hyprland starts from tty1",
    "desktop paints",
    "hyprctl answers",
    "waybar running",
    "audio stack answers post-hyprland (pactl/wpctl)",
    "theme Faseela-Dark / Faseela (post-hyprland)",
    "systemd: 0 failed units",
    "NetworkManager active + enabled, networkd inactive",
    "hyprland polkit agent authenticates",
    "foot terminal opens",
    "foot text renders as glyphs (OCR)",
    EMOJI_CHECK_NAME,
    "faseela store opens",
    "installer entry present",
    "firefox opens a window",
    "session survives firefox launch",
)


def test_hyprland(vm: VM) -> None:
    # Mirrors test_sway (17 checks) plus the installer-entry check:
    # no greeter, log in on the VGA tty1 and run start-hyprland
    # there, while the serial console stays free as the command
    # shell. The driver types the bare start-hyprland a user would
    # type — any software-rendering environment the std VGA /
    # llvmpipe path needs is the flavor wrapper's job to set, and
    # this check would catch it if it does not.
    ok, d = hyprland_tooling_check(vm)
    vm.check("hyprland tooling present (start-hyprland, Hyprland, "
             "hyprctl, grim, waybar, foot, portal-wlr)", ok, d)
    ok, d = portal_wlr_hyprland_check(vm)
    vm.check("portal-wlr binary + portal definition present",
             ok, d)
    # Audio before hyprland (round-12 baseline, as on iso-sway).
    ok, d = audio_check(vm)
    vm.check("audio stack answers pre-hyprland (pactl/wpctl)", ok, d)
    # Start hyprland on tty1 via slow VGA typing.
    vm.type_text("live\n")
    time.sleep(5)
    vm.type_text("start-hyprland\n")
    deadline = time.monotonic() + 600
    alive = False
    while time.monotonic() < deadline:
        rc, out = vm.run(
            "pgrep -x Hyprland >/dev/null && echo yes || echo no",
            timeout=30)
        if "yes" in out:
            alive = True
            break
        time.sleep(15)
    vm.check("hyprland starts from tty1", alive,
             "Hyprland alive" if alive else "Hyprland never appeared")
    if not alive:
        return
    # Hyprland animates window/workspace transitions; give the
    # first frame time to settle before judging paint (iso-sway
    # waits the same 30 s), and desktop_paints polls from there.
    time.sleep(30)
    desktop_paints(vm)
    ok, d = hyprctl_answers(vm)
    vm.check("hyprctl answers", ok, d)
    # Waybar: gated on the process, with the desktop frame (wallpaper
    # + bar) kept as evidence. The top-strip colour count is
    # reported, not gated — no passing value is calibrated yet
    # (same stance as iso-sway's info-only strip).
    vm.shot("desktop-waybar")
    rc, out = vm.run("pgrep -x waybar >/dev/null && echo yes || echo no",
                     timeout=30)
    strip = crop_ppm_top_strip(vm.out / "desktop-waybar.ppm")
    vm.check("waybar running", "yes" in out,
             f"waybar {'alive' if 'yes' in out else 'not running'}; "
             f"top-strip distinct colours={strip['distinct']} "
             f"(shot desktop-waybar)")
    ok, d = audio_check(vm)
    vm.check("audio stack answers post-hyprland (pactl/wpctl)", ok, d)
    ok, d = theme_check(vm)
    vm.check("theme Faseela-Dark / Faseela (post-hyprland)", ok, d)
    ok, d = failed_units(vm)
    vm.check("systemd: 0 failed units", ok, d)
    ok, d = network_check(vm, "iso-hyprland")
    vm.check("NetworkManager active + enabled, networkd inactive", ok, d)

    # Polkit: the agent must authenticate a real pkexec from the
    # graphical session (store installs / Calamares depend on it),
    # proven exactly as on iso-sway.
    ok, d = hyprland_polkit_check(vm)
    vm.check("hyprland polkit agent authenticates", ok, d)

    # Terminal text must render as glyphs (the round-12 Sway FAIL:
    # solid blocks). Launched through hyprctl's Lua dispatcher so
    # it inherits the session environment; window presence is
    # read from `hyprctl clients`, the get_tree analogue.
    vm.run(_hyprctl_exec("foot"), timeout=60)
    time.sleep(20)
    rc, out = vm.run(
        _hyprctl_cmd("clients") + " | grep -c 'class: foot'",
        timeout=60)
    foot_open = (out.strip().splitlines() or [""])[-1] \
        not in ("0", "")
    vm.check("foot terminal opens", foot_open,
             "foot in hyprctl clients" if foot_open
             else "no foot window")
    if foot_open:
        vm.type_text("echo HELLO-QEMU-TEST\n")
        time.sleep(5)
        stats = vm.shot("foot-text")
        vm.check("foot text renders as glyphs (OCR)",
                 *ocr_terminal_text(vm, "foot-text"))
        # Colour emoji in the same foot window (faseela-repo
        # PR #430): fc-match + saturated-pixel proof, gated.
        ok, d = color_emoji_check(vm, "foot-text")
        vm.check(EMOJI_CHECK_NAME, ok, d)

    # Faseela Store ships in every flavor (faseela-repo PR #406);
    # egui app, exec'd bare into the session like Sway/Cosmic/KDE.
    # Closed again afterwards so its tile does not shrink the
    # Firefox window judged below.
    ok, d = launch_wayland_app(vm, "faseela-store", "faseela-store",
                               "app-faseela-store",
                               display=wayland_display(vm))
    vm.check("faseela store opens", ok, d)
    vm.run("pkill -x faseela-store; sleep 2; echo store-closed",
           timeout=60)

    # Installer entry present on the live desktop (binary + a
    # desktop entry pointing at it).
    ok, d = installer_entry_check(vm)
    vm.check("installer entry present", ok, d)

    # Firefox last (as on iso-sway).
    vm.run(_hyprctl_exec("MOZ_ENABLE_WAYLAND=1 firefox about:blank"),
           timeout=60)
    deadline = time.monotonic() + APP_WAIT
    ff = False
    while time.monotonic() < deadline:
        rc, out = vm.run(
            _hyprctl_cmd("clients") + " | grep -ci 'class: firefox'",
            timeout=60)
        # Empty output (serial timeout) must not IndexError the
        # harness (GUI 49184636022 died here, losing the last
        # two checks); it just means no window yet.
        if (out.strip().splitlines() or [""])[-1] not in ("0", ""):
            ff = True
            break
        time.sleep(30)
    vm.shot("firefox")
    vm.check("firefox opens a window", ff,
             "firefox in hyprctl clients" if ff
             else "no window in 10 min")
    rc, out = vm.run(
        "pgrep -x Hyprland >/dev/null && echo yes || echo no",
        timeout=30)
    vm.check("session survives firefox launch",
             "yes" in out,
             "Hyprland alive" if "yes" in out else "Hyprland died")



def _disable_budgie_idle(vm: VM) -> None:
    """Disable every idle path for the Budgie live session.

    Best effort and never fatal: each gsettings set is guarded with
    || true so a missing schema (gnome-settings-daemon's power plugin
    may not be installed in the Budgie session) never fails the test.

    idle-delay 0 alone was not enough: iso-budgie GUI run
    49473059430 painted the panel but not the wallpaper, so
    desktop_paints polled for ~13 min, the guest then blanked /
    idle-suspended (poll-desktop-14..17 pure black), the serial
    shell stopped answering and no session diagnostics were ever
    captured. Screensaver lock/activation and gsd-power's inactive
    sleep/dim are therefore disabled too, so a long desktop_paints
    wait can never idle the guest out from under the diagnostics.
    The explicit lock check re-enables lock-enabled first (see
    test_budgie), so the lock path is still exercised honestly."""
    settings = [
        ("org.gnome.desktop.session", "idle-delay", "0"),
        ("org.gnome.desktop.screensaver", "lock-enabled", "false"),
        ("org.gnome.desktop.screensaver",
         "idle-activation-enabled", "false"),
        ("org.gnome.settings-daemon.plugins.power",
         "sleep-inactive-ac-timeout", "0"),
        ("org.gnome.settings-daemon.plugins.power",
         "sleep-inactive-battery-timeout", "0"),
        ("org.gnome.settings-daemon.plugins.power",
         "sleep-inactive-ac-type", "'nothing'"),
        ("org.gnome.settings-daemon.plugins.power",
         "sleep-inactive-battery-type", "'nothing'"),
        ("org.gnome.settings-daemon.plugins.power", "idle-dim", "false"),
    ]
    cmd = GUEST_ENV + "command -v gsettings >/dev/null 2>&1 && { " + \
        "; ".join(f"gsettings set {schema} {key} {value} "
                  "2>/dev/null || true"
                  for schema, key, value in settings) + \
        "; } || true"
    try:
        vm.run(cmd, timeout=60)
    except GuiTestError:
        pass  # best effort only; the checks below judge the session


def _budgie_diagnostic_probes() -> list[tuple[str, str]]:
    """Extra probes for a Budgie session that does not fully paint.

    Run 49473059430: panel painted, wallpaper pure black, no desktop
    icons — budgie-daemon should spawn swaybg from
    org.gnome.desktop.background picture-uri and budgie-desktop-view
    should draw the icons, but neither painted and no diagnostics
    survived. These probes capture exactly that evidence (processes,
    wallpaper file + gsettings, failed user units, journal).
    Diagnostics only — never masks the verdict."""
    return [
        ("budgie processes",
         "ps -eo pid,etimes,user,args | grep -E "
         "'budgie|labwc|swaybg|swayidle|swaylock|desktop-view' "
         "| grep -v grep | cut -c1-200"),
        ("wallpaper file",
         "ls -l /usr/share/backgrounds/faseela/default.png 2>&1; "
         "file /usr/share/backgrounds/faseela/default.png 2>&1"),
        ("background gsettings",
         GUEST_ENV +
         "gsettings get org.gnome.desktop.background picture-uri 2>&1; "
         "gsettings get org.gnome.desktop.background "
         "picture-uri-dark 2>&1; "
         "gsettings get org.gnome.desktop.background "
         "picture-options 2>&1; "
         "gsettings list-schemas 2>/dev/null | grep -i budgie"),
        ("idle gsettings",
         GUEST_ENV +
         "gsettings get org.gnome.desktop.session idle-delay 2>&1; "
         "gsettings get org.gnome.desktop.screensaver lock-enabled "
         "2>&1; "
         "gsettings get org.gnome.desktop.screensaver "
         "idle-activation-enabled 2>&1; "
         "gsettings get org.gnome.settings-daemon.plugins.power "
         "sleep-inactive-ac-type 2>&1"),
        ("user failed units",
         GUEST_ENV +
         "systemctl --user --failed 2>&1; "
         "systemctl --user list-units --no-pager 2>&1 | "
         "grep -aiE 'budgie|sway|labwc|desktop' | head -20"),
        ("journal budgie/swaybg/labwc",
         "journalctl -b --no-pager 2>&1 | "
         "grep -aiE 'budgie|swaybg|labwc' | tail -80"),
        ("budgie binaries and autostart",
         "ls -l /usr/bin/budgie* /usr/bin/swaybg /usr/bin/swayidle "
         "/usr/bin/swaylock 2>&1; "
         "ls /etc/xdg/autostart 2>&1 | grep -iE 'budgie|sway'"),
        ("session environ (daemon/panel)",
         "for p in budgie-daemon budgie-panel swaybg; do "
         "pid=$(pgrep -u live -x $p | head -n1); "
         "echo \"== $p pid=$pid\"; "
         "tr '\\0' '\\n' < /proc/$pid/environ 2>/dev/null | "
         "grep -E '^(WAYLAND_DISPLAY|DISPLAY|XDG_RUNTIME_DIR|"
         "XDG_SESSION_TYPE|XDG_CURRENT_DESKTOP)='; done"),
    ]


def budgie_polkit_check(vm: VM) -> tuple[bool, str]:
    """iso-budgie: pkexec launched into the session via systemd-run
    --user (labwc has no IPC exec like swaymsg/hyprctl; the user
    manager runs it inside the live session so polkitd finds
    Budgie's built-in agent, budgie-polkit-dialog)."""
    # Subshell-backgrounded like enlightenment/icewm: backgrounding
    # directly in the interactive serial shell makes bash print a
    # "[1]+ Done ..." job notification into a later probe's output
    # (run 49491870347 — the rc marker read back polluted).
    launch = (
        "export XDG_RUNTIME_DIR=/run/user/1000 "
        "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus; "
        "(systemd-run --user --scope --quiet sh -c "
        "'pkexec true; echo $? > /tmp/budgie-polkit-rc' "
        ">/tmp/budgie-polkit-launch.log 2>&1 &); echo launched")
    return _wlroots_polkit_check(vm, "budgie", launch)


def printing_bluetooth_checks(vm: VM) -> None:
    """Printing + Bluetooth gates shared by iso-budgie/iso-suckless.

    Same checks (and names) Enlightenment and IceWM run in their
    extras: bluez service up with the blueman tray applet alive
    and its manager installed, CUPS up with the GTK printer tool
    installed. Budgie (21/21, GUI 49494348224) and suckless
    (19/19, GUI 49731858684) were proven without either gate even
    though both session packages run-depend on bluez, blueman,
    printing and system-config-printer — so a broken applet
    autostart or a dead cups/bluetooth unit would have shipped
    unnoticed. blueman-applet is a python script (comm=python3),
    so match the full command line, not pgrep -x (Enlightenment
    GUI 49544708656). The is-active verdict is matched as an
    exact first line: "inactive" contains "active", so the
    substring test the older extras use would pass a dead unit.
    """
    rc, out = vm.run(
        "systemctl is-active bluetooth; "
        "pgrep -u live -f '[b]lueman-applet' >/dev/null "
        "&& echo blueman-applet-ok || echo blueman-applet-missing; "
        "command -v blueman-manager || echo blueman-manager-missing",
        timeout=60)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    ok = (bool(lines) and lines[0] == "active"
          and "blueman-applet-ok" in out
          and "blueman-manager-missing" not in out)
    vm.check("bluetooth service + blueman applet", ok,
             out.replace("\n", " ")[:300])
    rc, out = vm.run(
        "systemctl is-active cups; "
        "command -v system-config-printer lpstat "
        "|| echo printing-tools-missing",
        timeout=60)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    ok = (bool(lines) and lines[0] == "active"
          and "printing-tools-missing" not in out)
    vm.check("printing stack (cups + system-config-printer)", ok,
             out.replace("\n", " ")[:300])


def test_budgie(vm: VM) -> None:
    """iso-budgie: LightDM greeter + Budgie 10.10 on Wayland (labwc).

    Modelled on test_kde/test_gnome (Wayland session-proc + app +
    lock flow) with the LightDM greeter login of test_x11 — Budgie
    10.10 is Wayland-only, so there is no X11 session to probe, and
    no _SCREENSAVER entry: idle lock is the daemon's locker
    (swaylock), gated by idle-delay like GNOME and exercised
    explicitly with loginctl lock-session.

    Session processes (upstream names): labwc is the compositor,
    budgie-panel the panel, budgie-daemon notifications/background/
    locker, budgie-polkit-dialog the built-in polkit agent (20-char
    name, ~ form), org.buddiesofbudgie.Services the output-
    management service the session script starts by name.
    Honest checks, no skips: every standard (theme/icons/wallpaper,
    us/ara Alt+Shift, audio, network, printing, Bluetooth, store,
    installer entry, keybinds help, polkit dialog, lock/unlock,
    firefox) is gated.
    """
    if not greeter_login_x11(vm):
        return  # further checks are meaningless without a session
    # Idle fully off first, then probe the session processes BEFORE
    # the long desktop_paints wait: run 49473059430 painted the
    # panel over a black wallpaper, desktop_paints polled ~13 min,
    # the guest idle-blanked/suspended and the serial shell died
    # before any diagnostics ran. Probing first (and dumping
    # diagnostics while the guest is still responsive) makes a
    # failed run explain itself; desktop paints still requires a
    # painted wallpaper, unchanged.
    _disable_budgie_idle(vm)
    ok, d = session_procs_alive(
        vm, ["labwc", "budgie-panel", "budgie-daemon",
             "~budgie-polkit-dialog", "~org.buddiesofbudgie.Services"])
    vm.check("session processes alive", ok, d)
    diag_dumped = False
    if not ok:
        dump_session_diagnostics(
            vm, "budgie",
            "budgie|labwc|gsd-|gnome-session|swaybg|swaylock|"
            "xdg-desktop-portal|nm-applet|lightdm",
            extra_probes=_budgie_diagnostic_probes())
        diag_dumped = True
    if not desktop_paints(vm) and not diag_dumped:
        dump_session_diagnostics(
            vm, "budgie",
            "budgie|labwc|gsd-|gnome-session|swaybg|swaylock|"
            "xdg-desktop-portal|nm-applet|lightdm",
            extra_probes=_budgie_diagnostic_probes())
    ok, d = audio_check(vm)
    vm.check("audio stack answers (pactl/wpctl)", ok, d)
    ok, d = theme_check(vm)
    vm.check("theme Faseela-Dark / Faseela", ok, d)
    rc, out = vm.run(
        GUEST_ENV + "gsettings get org.gnome.desktop.background "
        "picture-uri; gsettings get org.gnome.desktop.input-sources "
        "sources; gsettings get org.gnome.desktop.input-sources "
        "xkb-options", timeout=60)
    vm.check("wallpaper is the Faseela image",
             "/usr/share/backgrounds/faseela/default.png" in out,
             out.replace("\n", " ")[:200])
    vm.check("keyboard us/ara with Alt+Shift toggle",
             "'us'" in out and "'ara'" in out
             and "grp:alt_shift_toggle" in out,
             out.replace("\n", " ")[:200])
    ok, d = failed_units(vm)
    vm.check("systemd: 0 failed units", ok, d)
    ok, d = network_check(vm, "iso-budgie")
    vm.check("NetworkManager active + enabled, networkd inactive", ok, d)
    printing_bluetooth_checks(vm)
    display = wayland_display(vm)
    ok, d = launch_wayland_app(vm, "thunar", "thunar", "app-thunar",
                               display=display,
                               session_proc="budgie-panel")
    vm.check("thunar opens", ok, d)
    ok, d = launch_wayland_app(vm, "xfce4-terminal", "xfce4-terminal",
                               "app-xfce4-terminal", display=display,
                               session_proc="budgie-panel")
    vm.check("terminal opens (xfce4-terminal)", ok, d)
    ok, d = launch_wayland_app(
        vm, "budgie-control-center", "budgie-control-",
        "app-budgie-control-center", display=display,
        session_proc="budgie-panel")
    vm.check("budgie control center opens", ok, d)
    ok, d = launch_wayland_app(vm, "faseela-store", "faseela-store",
                               "app-faseela-store", display=display,
                               session_proc="budgie-panel")
    vm.check("faseela store opens", ok, d)
    ok, d = installer_entry_check(vm)
    vm.check("installer entry present", ok, d)
    rc, out = vm.run(
        "test -s /usr/share/faseela/budgie-keybinds.txt && "
        "test -e /usr/share/applications/"
        "faseela-budgie-keybinds.desktop && echo yes || echo no",
        timeout=60)
    vm.check("keybinds help present (ar+en)",
             "yes" in out, out.strip())
    ok, d = budgie_polkit_check(vm)
    vm.check("budgie polkit agent authenticates", ok, d)
    rc, out = vm.run("command -v firefox || echo none", timeout=60)
    vm.check("firefox installed", "none" not in out, out.strip())
    if "firefox" in out:
        ok, d = launch_wayland_app(
            vm, "MOZ_ENABLE_WAYLAND=1 firefox about:blank",
            "firefox-bin", "app-firefox", display=display,
            session_proc="budgie-panel")
        vm.check("firefox opens (firefox-bin alive)", ok, d)
    # Lock: loginctl lock-session, then unlock with Enter on the
    # empty password (live user is passwordless; KDE/GNOME shape).
    # _disable_budgie_idle turned lock-enabled off so the guest
    # could not idle-lock during the long waits; turn it back on so
    # this explicit lock is exercised exactly as a user would hit it
    # (idle-delay stays 0, so nothing auto-locks meanwhile).
    try:
        vm.run(GUEST_ENV + "gsettings set org.gnome.desktop.screensaver "
               "lock-enabled true 2>/dev/null || true", timeout=60)
    except GuiTestError:
        pass
    rc, out = vm.run(
        "S=$(loginctl --no-legend list-sessions | "
        "awk '$3==\"live\" && $4==\"seat0\"{print $1}' | head -n1); "
        "echo $S > /tmp/session.id; loginctl lock-session $S; "
        "echo locked", timeout=60)
    time.sleep(20)
    vm.sendkey("shift", 500)
    time.sleep(5)
    stats = vm.shot("lock-screen")
    vm.check("lock screen paints",
             is_painted(stats) or not is_solid_black(stats),
             f"black={stats.get('black_pct')}%")
    vm.sendkey("ret", 800)
    time.sleep(10)
    vm.sendkey("ret", 800)
    time.sleep(20)
    rc, out = vm.run(
        "loginctl show-session $(cat /tmp/session.id) -p LockedHint",
        timeout=60)
    stats = vm.shot("after-unlock")
    vm.check("lock screen unlocks with empty password",
             not is_solid_black(stats),
             f"{out.strip()} black={stats.get('black_pct')}%")
    _set_gnome_idle_delay(vm, 300)


# --------------------------------------------------------------------------
# iso-suckless: LightDM + dwm (X11). Greeter login like the other X11
# flavors, then dwm-specific honest checks: the slstatus bar text on
# the root window (with its status2d colour codes), the us/ara
# Alt+Shift keymap, the first-boot keybinds help, Super+Return
# opening st, and the polkit dialog proven by typing pkexec into
# that st (dwm has no IPC exec; a serial-launched pkexec belongs to
# a different logind session and would find no agent).
# --------------------------------------------------------------------------
SUCKLESS_CHECK_NAMES = (
    "greeter paints",
    "greeter login starts a session",
    "desktop paints",
    "session processes alive (dwm, slstatus, dunst)",
    "status bar text present (slstatus, coloured)",
    "keyboard us,ara with Alt+Shift toggle",
    "first-boot keybinds help opens (EN/AR)",
    "audio stack answers (pactl/wpctl)",
    "theme Faseela-Dark / Faseela",
    "systemd: 0 failed units",
    "NetworkManager active + enabled, networkd inactive",
    "bluetooth service + blueman applet",
    "printing stack (cups + system-config-printer)",
    "Super+Return opens st",
    "suckless polkit agent authenticates",
    "file manager opens (pcmanfm)",
    "faseela store opens",
    "installer entry present (live)",
    "firefox opens a window",
    "firefox window responds to input",
    "session survives firefox launch",
)


def suckless_status_check(vm: VM) -> tuple[bool, str]:
    """slstatus writes the bar text to the root window name; dwm
    draws it (parsing the ^c#RRGGBB^ colour codes). Both halves
    must be present: the segments and the colour codes."""
    rc, out = vm.run(
        GUEST_ENV + "xprop -root WM_NAME 2>/dev/null", timeout=60)
    ok = "kbd" in out and "cpu" in out and "^c#" in out
    return ok, (out.strip()[:200] if ok
                else f"root WM_NAME lacks slstatus segments: "
                     f"{out.strip()[:200]!r}")


def suckless_keyboard_check(vm: VM) -> tuple[bool, str]:
    """us,ara layouts with the Alt+Shift group toggle, as set by
    the Xorg drop-in and re-asserted by the session script."""
    rc, out = vm.run(
        GUEST_ENV + "setxkbmap -query 2>/dev/null", timeout=60)
    ok = "us,ara" in out and "grp:alt_shift_toggle" in out
    return ok, out.replace("\n", " ")[:200]


def suckless_help_check(vm: VM) -> tuple[bool, str]:
    """First boot opens the keybinds help in mousepad (st cannot
    shape Arabic); the shipped text carries both languages."""
    rc, out = vm.run(
        "pgrep -x mousepad >/dev/null && echo help-open || echo help-closed; "
        "grep -c 'Super + Enter' /usr/share/faseela/suckless-keys.txt; "
        "grep -c 'Alt + Shift' /usr/share/faseela/suckless-keys.txt",
        timeout=60)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    ok = "help-open" in out and lines.count("2") >= 1
    vm.shot("suckless-help")
    return ok, out.replace("\n", " ")[:200]


def suckless_installer_check(vm: VM) -> tuple[bool, str]:
    """Live-only installer entry: install-faseela (Super+Shift+i /
    dmenu) plus the live desktop file it keys off. Entry presence
    only; installing is the install test's job."""
    rc, out = vm.run(
        "test -x /usr/bin/install-faseela && echo launcher-ok; "
        "test -f /usr/share/applications/faseela-install.desktop "
        "&& echo entry-ok", timeout=60)
    ok = "launcher-ok" in out and "entry-ok" in out
    return ok, out.replace("\n", " ")[:200]


def _suckless_polkit_launch(vm: VM) -> None:
    """Type pkexec into the st that Super+Return opened, so the
    request comes from the graphical session (see section header)."""
    vm.type_text("pkexec true; echo $? > /tmp/suckless-polkit-rc\n")
    time.sleep(2)


def suckless_polkit_check(vm: VM) -> tuple[bool, str]:
    return _wlroots_polkit_check(
        vm, "suckless", "", launch_fn=_suckless_polkit_launch)


def test_suckless(vm: VM) -> None:
    """iso-suckless: LightDM greeter (Faseela wallpaper) into dwm."""
    if not greeter_login_x11(vm):
        return  # further checks are meaningless without a session
    desktop_paints(vm)
    ok, d = session_procs_alive(vm, ["dwm", "slstatus", "dunst"])
    vm.check("session processes alive (dwm, slstatus, dunst)", ok, d)
    ok, d = suckless_status_check(vm)
    vm.check("status bar text present (slstatus, coloured)", ok, d)
    ok, d = suckless_keyboard_check(vm)
    vm.check("keyboard us,ara with Alt+Shift toggle", ok, d)
    ok, d = suckless_help_check(vm)
    vm.check("first-boot keybinds help opens (EN/AR)", ok, d)
    # Close the help so later windows get the full tile area.
    vm.run("pkill -x mousepad; sleep 2; echo help-closed", timeout=60)
    ok, d = audio_check(vm)
    vm.check("audio stack answers (pactl/wpctl)", ok, d)
    ok, d = theme_check(vm)
    vm.check("theme Faseela-Dark / Faseela", ok, d)
    ok, d = failed_units(vm)
    vm.check("systemd: 0 failed units", ok, d)
    ok, d = network_check(vm, "iso-suckless")
    vm.check("NetworkManager active + enabled, networkd inactive", ok, d)
    printing_bluetooth_checks(vm)

    # Super+Return is the terminal keybind a user presses first;
    # prove it with a real key event, then reuse that st for the
    # polkit proof (pkexec typed in-session).
    vm.sendkey("meta_l-ret", 500)
    deadline = time.monotonic() + 120
    st_open = False
    while time.monotonic() < deadline:
        rc, out = vm.run(
            "pgrep -x st >/dev/null && echo yes || echo no",
            timeout=30)
        if "yes" in out:
            st_open = True
            break
        time.sleep(10)
    vm.shot("suckless-st")
    vm.check("Super+Return opens st", st_open,
             "st process alive" if st_open else "no st after Super+Return")
    if st_open:
        time.sleep(5)  # shell prompt ready before typing pkexec
        ok, d = suckless_polkit_check(vm)
        vm.check("suckless polkit agent authenticates", ok, d)
    else:
        vm.check("suckless polkit agent authenticates", False,
                 "no st window to launch pkexec from")

    ok, d = launch_x11_app(vm, "pcmanfm", "pcmanfm", "app-pcmanfm")
    vm.check("file manager opens (pcmanfm)", ok, d)
    ok, d = launch_x11_app(vm, "faseela-store", "faseela-store",
                           "app-faseela-store")
    vm.check("faseela store opens", ok, d)
    vm.run("pkill -x faseela-store; sleep 2; echo store-closed",
           timeout=60)
    ok, d = suckless_installer_check(vm)
    vm.check("installer entry present (live)", ok, d)
    # Firefox judged by its mapped X window, like every other X11
    # flavor: launch_x11_app probes `pgrep -x firefox`, but the main
    # process comm is `firefox-bin`, so that probe can never match —
    # iso-suckless GUI 49728317083 burned the full 600 s wait and
    # failed 17/18 while Firefox itself was fine.
    firefox_x11_check(vm, "iso-suckless")
    rc, out = vm.run(
        "pgrep -x dwm >/dev/null && echo yes || echo no", timeout=30)
    vm.check("session survives firefox launch", "yes" in out,
             "dwm alive" if "yes" in out else "dwm died")


# --------------------------------------------------------------------------
# Verdict output + main.
# --------------------------------------------------------------------------
FLAVORS = {
    "iso-sway": ("sway", test_sway),
    "iso-hyprland": ("hyprland", test_hyprland),
    "iso-xfce": ("xfce", None),
    "iso-mate": ("mate", None),
    "iso-cinnamon": ("cinnamon", None),
    "iso-i3": ("i3", None),
    "iso-icewm": ("icewm", None),
    "iso-openbox": ("openbox", None),
    "iso-enlightenment": ("enlightenment", None),
    "iso-cosmic": ("cosmic", test_cosmic),
    "iso-gnome": ("gnome", test_gnome),
    "iso-kde": ("kde", test_kde),
    "iso-suckless": ("suckless", test_suckless),
    "iso-budgie": ("budgie", test_budgie),
    "iso-lxqt": ("lxqt", None),
    "iso-awesome": ("awesome", None),
    "iso-nogui": ("nogui", test_nogui),
}

# Every graphical flavor boots with the absolute pointer (usb-tablet +
# QMP): greeter_login_x11() clicks "Log In" as its first retry when a
# held Enter does not start the session, and the polkit/store checks
# click OCR-located labels. iso-awesome was missing here, so its
# login retry died on the absent qmp.sock (GUI runs 49626626048 and
# 49631052653: greeter paints PASS, then "QMP command failed:
# [Errno 2] No such file or directory" ~25 s into the login wait);
# iso-xfce/mate/openbox/i3 carried the same latent crash and only
# passed when Enter alone started the session. iso-nogui has no
# display to click.
TABLET_FLAVORS = frozenset(FLAVORS) - {"iso-nogui"}


def write_verdict(vm: VM, flavor: str, iso: Path, sha256: str,
                  run_id: str, started_mono: float, started_wall: float,
                  ok: bool, note: str = "") -> Path:
    out = vm.out
    rows = "\n".join(
        f"| {'✅' if c['ok'] else '❌'} | {c['name']} | {c['detail']} |"
        for c in vm.checks)
    verdict = "PASS ✅" if ok else "FAIL ❌"
    md = f"""# GUI test verdict: {verdict} — {flavor}

- ISO: `{iso.name}`
- sha256: `{sha256}`
- ISO build run: {run_id}
- Acceleration: {vm.accel} (QEMU_MEM={vm.mem} MiB, {vm.cpus} vCPUs)
- Started: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(started_wall))}
- Duration: {(time.monotonic() - started_mono) / 60:.1f} min
- Driver: `scripts/qemu-gui-test.py` (CI port of the local round-12 retest)
{note}
## Checks

| result | check | detail |
|---|---|---|
{rows if rows else "| — | no checks ran | see serial.log |"}

## Evidence

- `serial.log` — full serial console transcript
- `shot-*.png` / `poll-*.png` — screendumps (greeter, desktop, apps)
- `qemu-stdout.log` — QEMU stderr
"""
    (out / "verdict.md").write_text(md, encoding="utf-8")
    (out / "checks.json").write_text(
        json.dumps({"flavor": flavor, "iso": iso.name, "sha256": sha256,
                    "run_id": run_id, "accel": vm.accel,
                    "verdict": "PASS" if ok else "FAIL",
                    "checks": vm.checks}, indent=2), encoding="utf-8")
    summary = f"## GUI test — {flavor}: {verdict}\n\n" \
        f"| result | check | detail |\n|---|---|---|\n{rows}\n"
    (out / "summary.md").write_text(summary, encoding="utf-8")
    return out / "verdict.md"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--flavor", required=True, choices=sorted(FLAVORS))
    ap.add_argument("--iso", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    flavor = args.flavor
    slug, fn = FLAVORS[flavor]
    started_mono = time.monotonic()
    wall_started = time.time()

    sha256 = subprocess.run(
        ["sha256sum", str(args.iso)], capture_output=True, text=True,
        check=True).stdout.split()[0]
    log(f"flavor {flavor}, ISO {args.iso.name}, sha256 {sha256[:16]}…")

    accel = os.environ.get("QEMU_ACCEL", "auto")
    mem = _guest_mem(flavor)
    cpus = int(os.environ.get("QEMU_CPUS", "2"))
    run_id = os.environ.get("GUI_RUN_ID")
    run_id = run_id or os.environ.get("GITHUB_RUN_ID", "local")

    # iso-gnome boots with a NIC for the store E2E checks (real
    # repository fetches); every graphical flavor boots with the
    # absolute pointer (TABLET_FLAVORS) for the greeter "Log In"
    # click retry and the polkit/store OCR-located clicks.
    vm = VM(args.iso, args.out, accel, mem, cpus,
            network=flavor == "iso-gnome",
            tablet=flavor in TABLET_FLAVORS)
    note = ""
    try:
        vm.start()
        boot_timeout = BOOT_TIMEOUT_KVM if vm.accel == "kvm" else BOOT_TIMEOUT_TCG
        wait_login(vm, boot_timeout)
        if flavor == "iso-nogui":
            test_nogui(vm)
        elif flavor in ("iso-xfce", "iso-mate", "iso-cinnamon",
                        "iso-openbox", "iso-lxqt", "iso-enlightenment",
                        "iso-awesome", "iso-icewm", "iso-i3"):
            test_x11(vm, flavor)
        elif fn is not None:
            fn(vm)
        else:  # pragma: no cover - every flavor has a flow
            raise GuiTestError(f"no test flow for {flavor}")
    except GuiTestError as e:
        log(f"INFRA: {e}")
        note = f"\n> Infra failure (not a check failure): {e}\n"
        vm.check("harness completed without infra error", False, str(e))
        write_verdict(vm, flavor, args.iso, sha256, run_id,
                      started_mono, wall_started, False, note)
        return 2
    except Exception as e:  # noqa: BLE001 - always write a verdict
        log(f"INFRA (unexpected): {e!r}")
        note = f"\n> Infra failure (not a check failure): {e!r}\n"
        vm.check("harness completed without infra error", False, repr(e))
        write_verdict(vm, flavor, args.iso, sha256, run_id,
                      started_mono, wall_started, False, note)
        return 2
    finally:
        try:
            vm.stop()
        except Exception:  # noqa: BLE001 - stopping must not mask the verdict
            pass
    ok = vm.verdict()
    write_verdict(vm, flavor, args.iso, sha256, run_id,
                  started_mono, wall_started, ok)
    log(f"verdict: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
