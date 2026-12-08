# Changelog

## Unreleased — installing faseela, real hardware, a GUI that moves

- **Fixed** the automated install test's Install-confirmation step timing out before the install ever started (run 47996620026, ISO build 47991700059, head 1ed1529 — the #94 After:-plan fix itself worked: the walk reached Summary with the full plan rendered, "Erase disk selected (After: plan appears)" passed, and "Summary shows Erase disk plan" passed; the run failed at exactly one walk step, "wizard reaches Install — stuck before Install after alt-i"). Alt+I opens the "Continue with Installation?" dialog ("The Faseela installer is about to make changes to your disk in order to install Faseela. You will not be able to undo these changes.", Install Now focused, Go Back beside it) and the sidebar stays on Summary while it is up, so the driver waited 180 s for the Install highlight and never reached the confirm lines below it — the screenshot shows the dialog open over the Summary page with the plan ("Faseela 12.00 GiB ext4", the job list) behind it. The driver now confirms the dialog before waiting for Install: after Alt+I it polls for the dialog (six polls at 5 s), presses Enter on the focused Install Now button when it appears, and only then waits for the Install page (the 180 s timeout is unchanged); a Calamares without the dialog falls through to the Install wait directly (the poll also stops early if the page is already on Install), and the walk only fails when neither the dialog nor the Install page appears. The dialog is detected off the live frame — its dark (46,46,46) title bar at 0.375..0.421 of the window height, 25 rows tall, holding 250..507 near-black pixels per content row (the white title text dips the count mid-bar but never below 250), against at most 64 on the dialog-free Summary frame, so the 15%-of-width threshold (153) has margin on both sides — following the same live-frame approach as #91/#92/#94 (window root rect from xwin.py, no hardcoded manual-window coordinates, no OCR label matching). The scan band 0.30..0.55 stops above the "Current:" bar (0.59), which is equally dark and would otherwise read as a title bar. The rest of the walk was checked for the same pattern and left alone: Alt+N advances directly with no modal on any page, the install-progress page has no confirmation (the "Installation Failed" dialog there is a failure path the install poll already fails fast on), and the driver never interacts with the Finish page. Covered by `tests/test-qemu-install-test.py` (58/58 pass, was 52/52): real-frame regression tests (`tests/fixtures/install-confirm-dialog.ppm.gz`, `install-confirm-no-dialog.ppm.gz` — 4.5/6.0 KB cropped strips of the failing frame and the same run's pre-Alt+I Summary frame) asserting the title bar is found on the former ((380, 890, 362, 386)) and absent on the latter, the dark-count margin is pinned, and walk tests proving the walk confirms the dialog and reaches the install (with a sidebar mock that stays on Summary until Enter is pressed — the old code fails this test in 0.3 s), reaches the install without pressing Enter when no dialog appears, and the full walk takes the dialog path. Not claimed fixed until the next ISO build's auto install-test passes after merge (the workflow runs the driver from master, so no live re-run is possible before then).

- **Fixed** the automated install test's "After:" plan detection reporting "no 'After:' plan" on a run where the plan had rendered (run 47985126246, ISO build 47978024636, head 21749c4 — the #92 Erase-click fix itself worked: the radio was detected at (334,237) and clicked there, the screenshot shows the "Erase disk" radio selected with the red "After:" bar ("Faseela, 12.00 GiB ext4"), the bootloader line, and Next enabled, and the Calamares log records `InstallChoice Config::Erase "erase"` plus the partition jobs at 06:24:08). The driver gated on tesseract OCR returning the literal string "After:" and never got it in 6 tries over ~60 s. The detector now reads the plan bar off the live frame — a red run of at least half the window width on >= 10 consecutive rows in the lower content area (the bar spans 0.247..0.987 of the window width, 0.737..0.792 of its height, solid (192,57,43) with a highlight to ~(207,105,95), 30 rows tall; before a mode is chosen the page holds no red run at all, and the small red texts never exceed a 19 px run, so the threshold has an order of magnitude of margin on both sides) — following the same live-frame approach as #91/#92 (window root rect from xwin.py, no hardcoded manual-window coordinates). The "Current:" bar is not read: it exists both before and after a choice (it only moves up when the plan appears), so it cannot tell plan from no-plan. The Summary check shares the OCR weakness, so it keeps its OCR read of the page but falls back to the Calamares log (InstallChoice Config::Erase) when OCR does not show it; OCR reading nothing stays inconclusive, as before, and only positive evidence of absence fails the walk. The remaining OCR uses were checked and left alone: the Welcome "does not satisfy" and install-poll "Installation Failed" checks only fail when the text IS found (and the log check runs first in the install poll), so a misread cannot fail a good run there. Covered by `tests/test-qemu-install-test.py` (52/52 pass, was 45/45): real-frame regression tests (`tests/fixtures/partitions-after-plan.ppm.gz`, `partitions-no-plan.ppm.gz` — 9.0/2.3 KB cropped strips of the failing frame and the same run's pre-click frame) asserting the bar is found on the former ((381, 1143, 550, 579)) and absent on the latter, the red-run margin is pinned, and a walk test proving the walk reaches the install with the real plan frame even when OCR returns nothing for it, plus walk tests for the Summary log fallback (passes when the log has the choice, fails the walk when neither OCR nor the log has it). Not claimed fixed until the next ISO build's auto install-test passes after merge (the workflow runs the driver from master, so no live re-run is possible before then).

- **Fixed** the automated install test's "Erase disk" click target missing the radio (run 47971447884, ISO build 47965838664, head 911e6d2 — the #91 Welcome-detection fix itself worked: Welcome, Location, Keyboard and Partitions were all reached and detected, and the run failed at exactly one check, "Erase disk selected (After: plan appears) — no 'After:' plan after the click"). The driver clicked (335,367) while the radio sits at (334,237) on the 1024x520 CI window: the click fractions (0.202, 0.386) were calibrated on the manual test's 1024x570 window, and the wizard pages reflow with the window height, so the same fraction lands ~130 px off on the CI window — the screenshot shows both radios unselected and Next disabled, and the Calamares log repeats "No partitioning choice has been made yet". The driver now reads both click targets off the live frame — a ring detector finds the radio circles in the Partitions screenshot (hollow 10–18 px circles; the "Encrypt system" checkbox is rejected because its top edge is a 14 px straight run, not a circle arc; the sidebar lapis is excluded so its edge never reads as a ring) and a field detector finds the pure-white Users name field in the Users screenshot — with the measured CI fractions (Erase (0.201, 0.137), Users (0.296, 0.096)) only as fallbacks when a frame cannot be read, and the log says which path was taken. The Erase target is the topmost ring: the CI disk is always a fresh unpartitioned 12G qcow2, so the page shows exactly two choices with Erase on top; no OCR label matching was added (the 3-choice page never occurs in CI, and the existing Summary check — "Erase disk" in the summary — would catch a wrong choice loudly). The Users name field was checked the same way and was wrong too: the old fraction clicked (431,249), 28 px below the field (box y 211–232), on the login label. Covered by `tests/test-qemu-install-test.py` (45/45 pass, was 34/34): real-frame regression tests (`tests/fixtures/partitions-radios.ppm.gz`, `partitions-checkbox.ppm.gz`, `users-name-field.ppm.gz` — 2.7/5.0/3.0 KB cropped strips of the failing frame and the manual screenshots) asserting the fixed target lands on the Erase radio / inside the name field, the old target does not, no rings/field are found on the Welcome frame, the checkbox is rejected, the fallbacks land on the detected targets, and a walk test asserting the two clicks land on the detected (334,237) and (432,221). Not claimed fixed until the next ISO build's auto install-test passes after merge (the workflow runs the driver from master, so no live re-run is possible before then).

- **Fixed** the automated install test's wizard-page detection reporting "sidebar never showed Welcome" on a run where the installer had reached Welcome (run 47960479838, ISO build 47954809093, head f34014a — the #90 dbus-helper fix itself worked: the Calamares log shows "All requirements have been checked." with zero "Permission denied" and zero "0 devices", and the screenshot proves Welcome was reached). Two bugs, both in the driver, not the product. (1) `xwin.py` used `XGetWindowAttributes` x/y, which are relative to the window's parent — marco reparents the client into a frame, so the client reported (11,35), its offset inside the frame, while its true root rect is (128,167,1024,520). The driver sampled column x=113, left of the window, and saw lapis throughout. `xwin.py` now translates via `XTranslateCoordinates` and prints root coordinates. (2) The row fractions (first 0.175, step 0.105) were calibrated on the manual test's 1024x570 window; the CI window's rows sit at 0.19 + 0.075*i, so the same fractions misidentified pages 4–7. The detector now scans the sidebar band for the gold bar (gold fraction > 0.5 — the bar holds >= 0.75, the palm logo peaks at ~0.30) and reads the eight-row grid off the frame's own white label rows, falling back to the measured fractions (first 0.19, step 0.075) only when the labels cannot be read. All eight pages were checked the same way (the mapping is one grid for all of them — no per-page code) and the new grid is verified against the real frame's measured rows plus the manual test's frames. Covered by `tests/test-qemu-install-test.py` (34/34 pass, was 29/29): a real-frame regression test (`tests/fixtures/welcome-sidebar.ppm.gz`, a 13.7 KB cropped sidebar strip of the failing `step-welcome-a.ppm`) asserting the fixed detector reports Welcome on that frame, reports Users when the bar is moved to the Users row, and that the old column x=113 sees no gold; plus a fallback-fractions test mapping all eight steps without labels and a source-level test that xwin.py translates coordinates. Not claimed fixed until the next ISO build's auto install-test passes after merge (the workflow runs the driver from master, so no live re-run is possible before then). The click targets (the "Erase disk" radio, the Users name field) are still calibrated on the manual test's window and are re-proven by that same run.

- **Fixed** the Calamares installer never reaching Welcome: the partition module saw 0 devices because the KPMCore D-Bus helper `org.kde.kpmcore.helperinterface` failed to start with `Spawn.ExecFailed "Permission denied"` (33 times in the first automated install test, run 47947938205, ISO 88bacbb4). Root cause is the PR #83 fix for `dbus-daemon-launch-helper` being half-applied: its `chown root:messagebus` fails at final-root time with `chown: invalid group: 'root:messagebus'` (in the ISO build log) because the messagebus group does not exist in the final root's `/etc/group` at build time — it is created at first boot by systemd-sysusers from the dbus package's sysusers.d fragment. The shipped helper stayed root:root 4750, and the system bus (which runs as messagebus) could not execute it, so every User=root D-Bus activation failed. `finalize_final_root()` now creates the user/group first with the final root's own `systemd-sysusers`, limited to the dbus fragment, so the chown resolves and the shipped image carries the same messagebus uid/gid the first boot would have created (sysusers is a no-op at boot once the user exists). Proven on the actual shipped rootfs: before the fix the helper is root:root 4750 and the chown fails; after it, root:messagebus 4750. Covered by two new checks in `tests/test-final-root.sh` (sysusers runs before the chown; skipped without the binary). Not claimed fixed until the automated install test passes on a fresh ISO after merge. Follow-up, not this PR: the `/usr/bin/os-prober` binary is absent from the image (only `/etc/grub.d/30_os-prober` ships), so Calamares logs "os-prober cannot start" — harmless for the partitions requirement, but dual-boot detection needs the os-prober package.

- **Added** the Calamares install test is now automated on GitHub Actions (`.github/workflows/install-test.yml`, driver `scripts/qemu-install-test.py`, documented in `docs/ci.md`): after every successful ISO build (and on manual dispatch) CI boots the live MATE ISO in QEMU with a thin 12G qcow2 attached, runs the Calamares installer through its GUI to install onto the disk, reboots from the disk alone, and verifies the installed system reaches the MATE desktop — with a `verdict.md` + `checks.json` + screendumps artifact (`install-test-iso-mate`, 14 days), like the GUI test. The driver reuses `scripts/qemu-gui-test.py`'s `VM` (which gains an optional `disk`/`boot` and a unit-testable `_qemu_cmd()`; with no disk the command is byte-identical to the old one). The wizard is walked the way the manual test proved: Alt+N / Alt+I mnemonics, one XTEST click for the "Erase disk" radio, Tab navigation for the Users form (user `test` / password `test`, hostname left at its `faseela` default), the current page read from the sidebar's gold highlight (#EBC156 on lapis #0F196C) and trusted only when two screendumps 5 s apart agree, install failures failed fast on Calamares' own log lines (F6 unpackfs `do_count`, P1 "no kernel in /boot", F7 rsync). The installed-system checks cover greeter paint + login as `test`, desktop paint, session processes, audio, theme, 0 failed units, NetworkManager, mate-power-manager alive past 2 min, live user removed, and `/boot` holding kernel + initramfs + grub.cfg. v1 scope is MATE only, BIOS only, report-only (never gates a release); the installed keyboard layout is recorded, not gated (F8: US-only until faseela-repo PR #326 lands); EFI GRUB install is still untested (the CLI installed-boot test already covers EFI for `faseela-install`). Expected runtime 60-75 min (driver deadline ~150 min, job timeout 240 min); disk usage ≈ 6.5 GB (ISO ~1.1 GB + thin disk ~5 GB + screendumps ~0.1 GB) on a runner with ~14 GB free, after a free-disk step. Covered by new `tests/test-qemu-install-test.py` (29/29 pass: sidebar sampling for all eight steps, failure regexes against recorded log lines, wizard walk, greeter login, plan matrix) and new `QemuCmdTests` in `tests/test-qemu-gui-test.py` (58/58 pass).

- **Added** the GUI-test driver now checks the network stack per flavor (`network_check`): on desktop flavors NetworkManager must be active and enabled while systemd-networkd is inactive *and disabled* (its `is-enabled` state is read too, so the next failure says enabled-vs-active instead of only active-vs-inactive); on nogui systemd-networkd must be active (its DHCP path — nogui has no NetworkManager). A dead NetworkManager used to pass silently — `systemctl --failed` only lists units in a *failed* state — which is how the round-14 retest went 13/14 while NM was broken (Jana, live QEMU 2026-12-07: NetworkManager down, internet working). The presets are verified correct (70-network-manager.preset wins over 80-faseela.preset), so this only adds the check; the NM startup fault itself is a separate investigation. Root cause, live-proved on the pr327 MATE ISO: the preset disabled only the networkd service, never its four socket units, so resolved's varlink-hook query socket-activated networkd at boot and NM + networkd killed each other through NM's Conflicts= (fixed in the recipe by preset-disabling the sockets, faseela-repo PR #328). Covered by new `NetworkCheckTests` in `tests/test-qemu-gui-test.py` (54/54 pass).

- **Fixed** the GUI-test driver's Firefox check for the two input blockers the deep-dive proved (retest-13-firefox, ISO 47746164748 — Firefox does NOT freeze). (1) The desktop screensaver grabs the keyboard after minutes idle (XGrabKeyboard -> AlreadyGrabbed, GetActive true, zero events delivered in 30 s with focus confirmed; deactivating restores input instantly). Disabling it only around the Firefox check was too late — the session idles for minutes before the check and a saver that already activated is not cleared by flipping the idle key — so the driver now disables it at session start (both idle-activation-enabled AND lock-enabled, MATE and Cinnamon; XFCE untouched — its saver is off by default per PR #307 and its idle test exercises it) and explicitly deactivates any already-running saver before launching Firefox. (2) Firefox's first-run "Welcome to Firefox" modal eats all input until dismissed (Ctrl+T, Ctrl+L, menu clicks all ignored while it is up; Enter dismisses it and Ctrl+T then opens a tab in ~15 s) — the check now sends Enter once the window maps, before Ctrl+T. (3) Guest RAM is floored at 1280 MiB: at 768 MiB Firefox thrashes on squashfs page faults (main thread alone 1.53 GB re-faulted in ~9 min), maps after ~7 min and its startup never completes in 27 min; at 1280 MiB the thrash collapses (62 MB read), it maps in ~4.5 min and startup completes. CI already runs at 2048 MiB (run 47751828821 verdict line), so the floor only guards manual runs. Covered by new `GuestMemFloorTests` and the Enter/deactivate assertions in `FirefoxCheckTests` in `tests/test-qemu-gui-test.py` (46/46 pass, was 40/40). No ISO change is needed for these check fixes — whether Firefox now passes is decided by the next fresh-ISO gui-test run, not by this PR.

- **Fixed** the GUI-test driver's Firefox X-tree probe, session-process check, and Firefox diagnostics (run 47751828821: all three X11 flavors failed "no mapped Firefox toplevel" while the windows were mapped, painted and frozen — retest-13 live runs on ISO 47746164748). (1) The probe listed ROOT children only, but xfwm4/marco/muffin reparent a mapped window into a frame (depth 2), so it could never see one — `xprobe.py` now walks the whole X tree recursively (the same walk `xtree.py` proved live), prints each window's depth, and focuses the largest mapped Firefox window at any depth; on Cinnamon the window also maps later than the 600 s check under TCG (~18.5 min), which no probe fix can shorten. (2) The session-process check sampled once, 1 s after "desktop paints", but xfdesktop spawns ~64 s after session start under TCG (last component) — it now polls until every process is alive or the timeout (180 s) expires. (3) The diagnostics' `ps -C firefox` never matched anything (the main process comm is `firefox-bin`) — they now use `ps -C firefox-bin` plus `pgrep -f firefox`. (4) The Ctrl+T input-response step (PR #82) already existed but could never run on a reparenting WM — the probe found no window to focus; the recursive probe unblocks it, and the tests now cover a depth-2 framed window end to end. Screendumps stay untrusted evidence under TCG/std-VGA (stale/black frames) — X-tree + XGetImage hashes decide. Covered by new `XprobeRecursiveWalkTests` (fake-X-server exec of the probe source + framed-window driver test), `SessionProcsRetryTests`, and `FirefoxDiagnosticsTests` in `tests/test-qemu-gui-test.py` (40/40 pass, was 30/30); the new probe was also exercised live on an Xvfb server (the old root-children-only enumeration finds nothing on a framed tree, the new probe finds the window at depth=2 with a real pixel hash).

- **Fixed** the GUI-test driver's Firefox check and swaymsg check. The Firefox check judged by screendump pixels and by the process alone — both wrong, proven by the live MATE investigation on ISO 47727019520: the Firefox window EXISTS, mapped and painted (1280x720, IsViewable, XGetImage shows painted dark chrome), yet the check reported "never appeared" because QEMU screendumps go stale/black (byte-identical frames ~20 min apart); and the process stays alive while the window is FROZEN — it paints once and never processes input or presents another frame (Ctrl+L / Ctrl+T: zero pixel change). The check now judges by the live X server: a guest probe (`xprobe.py`, python3 + ctypes + libX11 — xdotool/xwininfo/xprop/xset are absent from the guest) lists the mapped toplevels and samples the Firefox window's pixels, and a second check, "firefox window responds to input", reports whether the pixels change after Ctrl+T. The screensaver is disabled around the check (MATE/Cinnamon gsettings key; xset is absent) and restored afterwards; XFCE is skipped so its idle test can still exercise the saver. The swaymsg check matched JSON `"name": "Virtual-1"`, but `swaymsg -t get_outputs` prints human-readable output by default (JSON only with `-r`) — the re-run (gui-test 47739347985, job 146366785475) shows `Output Virtual-1 'Red Hat, Inc. QEMU Monitor Unknown' (focused) ...` while the check failed; it now matches the output name, which appears in both formats. The probe was exercised live: on an Xvfb server it finds the mapped window, its hash is stable for unchanged content and changes after a redraw, and it reports NODISPLAY / no-window correctly; the guest install path (base64 chunks — a one-shot echo over the 4 KB tty buffer truncated the script) and the ctypes argtypes (a missing XGetWindowAttributes declaration segfaulted) were both proven live. No ISO change is needed for these check fixes (the Firefox freeze itself and the Marco theme are separate recipe issues). Covered by new `FirefoxCheckTests` + swaymsg human-readable tests in `tests/test-qemu-gui-test.py` (30/30 pass).

- **Fixed** the GUI-test driver's two Sway false negatives (run 47731732557): the portal-wlr check ran `strings` on the output of `command -v xdg-desktop-portal-wlr`, but meson installs the binary to `/usr/libexec/xdg-desktop-portal-wlr`, not PATH — `command -v` printed nothing, `strings` got no file, and the count was always 0. The check now reads the libexec path (PATH only as a fallback), and the tooling check asserts the libexec path too, so it can no longer pass while the portal is missing. The swaymsg check piped `swaymsg -t get_outputs` through `head -3`, but the output is pretty-printed JSON and `"name": "Virtual-1"` sits on line 4 — the check could never pass; it now reads the full output and matches the output name. **Added** failed-unit diagnostics: whenever `systemctl --failed` is non-empty, the driver captures each failed unit's `systemctl status` and journal into `systemd-diagnostics.txt` (and the job log) — run 47731732557's Cosmic failure on `systemd-vconsole-setup.service` had no reason recorded anywhere. Verdict logic is unchanged. The Sway ISO itself needs no change: the pixman fix (PR #311) is verified working on the same ISO — foot text renders as glyphs and Firefox opens on Wayland. Covered by new `SwayCheckTests` + `FailedUnitsDiagnosticsTests` in `tests/test-qemu-gui-test.py`, using the run's recorded guest outputs as fixtures.

- **Fixed** the GUI-test driver's two remaining `pgrep -f` probes could self-match: the pattern sits in the probe's own command line, and a `sh -c` wrapper's argv carries it — proven by running the exact probes in an interactive shell (clean) and under `bash -c` (self-matches with no such process). Both probes now bracket their first character (`[c]innamon-session-binary`, `[l]ightdm-session|…`), which still matches the real process but never the probe itself, in either shell. The session-process lists were audited against real healthy sessions (round-12 serial logs and the post-#305 Cinnamon retest): `cinnamon-session-binary` (comm `cinnamon-sessio`), `cinnamon`, `nemo-desktop`; `xfwm4`/`xfce4-panel`/`xfdesktop`; `mate-session`/`marco`/`mate-panel`/`caja`; `cosmic-session`/`cosmic-comp`; `sway` — and `muffin` is confirmed to be a library, never a process. The logind check (`live` on seat0) was proven to distinguish greeter-only sessions from a logged-in session. A failed `firefox opens a window` check now also prints the profile listing, a `MOZ_LOG` headless run, a strace trace when strace exists, and the sandbox/userns state — the Cinnamon run 47724973792 failure (firefox never starts, no process, silent manual launch) gave no clue where it stops. New `tests/test-qemu-gui-test.py` (wired into CI) covers the bracket trick, the logind awk, the greeter-login flow with a fake VM, and the plan matrix. **Verified, not changed:** Bug 1 (the plan matrix, PR #78) was re-proven with a dry run of the workflow's own Python against the real artifact lists — run 47686379418 (only `out-iso-cinnamon`) yields a cinnamon-only matrix, run 47629395738 (all six) yields all six, and an explicitly requested missing flavor fails naming it. That run's root cause is confirmed: 47690253940 was auto-triggered by 47686379418, whose single `out-iso-cinnamon` artifact meant the old plan's six-flavor matrix failed five jobs at download-artifact (`Artifact not found: out-iso-nogui` / `out-iso-sway`) while cinnamon ran and hit the old `lightdm-session` false negative.

- **Added** the GUI test explains a failed greeter login itself: when `greeter login starts a session` fails, `qemu-gui-test.py` prints `loginctl`, the session processes, `journalctl -u lightdm`, `lightdm.log`, the greeter log and `~/.xsession-errors` from the guest into the job log, saves them as `login-diagnostics.txt`, and takes a `greeter-after-enter` screendump. Found while running the Cinnamon ISO of Build ISO run 47686379418, where the check failed but the diagnostics showed the session *was* running (`cinnamon-session-binary`, `cinnamon`, a `live` session on seat0): `lightdm-session` execs into the session binary, so `pgrep -f lightdm-session` never matched. **Fixed** the check itself: it now asks logind for a `live` session on seat0 (falling back to the session binaries), so a working login no longer reports FAIL. The diagnostics read the root-only LightDM logs through `doas`. Also **fixed** the Cinnamon `session processes alive` check, which asked for `cinnamon-session` (the process is `cinnamon-session-binary`; `pgrep -x` only sees 15 characters) and `muffin` (a library inside `cinnamon --replace`, never a process), and made a failing `firefox opens a window` or `cinnamon-settings themes` check print its own evidence (`firefox-diagnostics.txt`, `cinnamon-settings-diagnostics.txt`).

- **Fixed** the parallel GUI test (`gui-test.yml`) failed every flavor with `Artifact not found: out-iso-nogui` when the Build ISO (CD) run it was pointed at had built only some flavors (a dispatch with a flavor subset, or a flavor job that failed): the `plan` job checked that the run held *any* `out-iso-*` artifact and then always planned all six flavors. It now builds the matrix from the non-expired `out-iso-*` artifacts the run really holds, lists the others as skipped in the job summary, and fails with the missing names only when you asked for them in `flavors`.

- **Fixed** the live ISO could boot a squashfs from a *different* build than its own kernel: the media scan (Ventoy / ISO-as-a-file) took the first ISO holding `/live/rootfs.squashfs` on any disk, so an older faseela ISO in someone's `/home` was mounted under the kernel and initramfs of the ISO that had booted. Their modules did not match and the boot stalled right after `initramfs: switch_root -> systemd` (seen on real hardware, photographed: `boot media at /dev/sdc1:/home/.../faseela-gui-x86_64.iso`). `mkiso.sh` now writes one build id into the initramfs (`/build-id`, new `initramfs.sh --build-id`) and the image (`/live/build-id`, also checked by the ISO structure validation); `/init` accepts only media with the same id and prints `initramfs: skipping ... another build` for the others. `FASEELA_BUILD_ID` pins the id, `SOURCE_DATE_EPOCH` makes it reproducible. Tests: `tests/test-mkiso.sh` (C4a–d, C8c–f, D6a) and `tests/test-live-session.sh` (A11–A13, E1–E8). An initramfs built without `--build-id` keeps the old behaviour.

- **Changed** images are built from, and upgrade from, the signed **schema-v5** package repository (`stable-v5` of faseela-repo) instead of nawa's built-in legacy `stable` endpoint. `bootstrap/package-repo.sh` names it once; `mkflavor.sh` installs from it unless `--repo`/`FASEELA_PKG_REPO` say otherwise, `final-root.sh` writes it to the image's `/etc/nawa/nawa.toml`, and `release.yml` checks the flavors' packages and downloads the closure-check archives through the schema-v5 index (`scripts/index-assets.py`) rather than a release asset list. **Nothing is published to `stable-v5` yet**: until the complete signed set is released (faseela-repo, *Publish schema-v5 packages*) the flavor jobs cannot install; the pre-build checks only warn. Covered by `tests/test-index-assets.sh` and `tests/test-final-root.sh`.
- **Changed** the installed-disk QEMU acceptance test (`scripts/qemu-installed-boot-test.py`) now says *why* a disk that dies right after power-on (run 44726434304: BIOS, all four ISOs, serial log empty, QEMU exit 0 within 2 s) fails. KVM hides a guest triple fault, so on such an early death the disk is booted again under TCG and the fault's registers (`EIP`, `CS`, `Code=`) are printed in the job log; the installer's own `grub-install` lines are printed too, BIOS and UEFI are both run even when the first fails, and in QEMU-test mode `faseela-install` logs the GRUB version, the size of `core.img`/`boot.img`, the MBR boot code and the root filesystem features. **Not a fix for the reset itself**: the installed disk uses the `grub` package faseela builds (2.14), while the live ISO is made by the runner's own `grub-mkrescue`, so the next run decides whether faseela's i386-pc build is the culprit.

- **Changed** stage 5 now applies all vendor systemd presets to the completed offline root once before creating the SquashFS image. Package hooks no longer control service enablement, preserving administrator state after installation. Installed-disk GRUB entries pass `init=/usr/lib/systemd/systemd` so SAQ explicitly selects systemd as PID 1.


- **Changed** the init system is now **systemd** instead of runit (phases 1 and 2: core system, GUI services and PAM). `initramfs.sh` switch_roots into `/usr/lib/systemd/systemd`; `mkiso.sh` checks for systemd and the `systemd-units` presets instead of runit's stage scripts; `faseela-install` no longer writes a `/run` row into fstab (systemd mounts it), skips the live journal and empties `/etc/machine-id` so each installation generates its own; the QEMU boot test relies on systemd's getty generator for the serial login. The recipes (systemd, systemd-units, removal of runit/eudev/elogind/sysklogd/dhcpcd/chrony/cronie) are in faseela-repo. The GUI services (seatd-systemd, polkit, NetworkManager, LightDM, greetd/cosmic-greeter) and `pam_systemd` landed in faseela-repo #198. **Not yet booted**: needs a CI run and a QEMU boot test. `nawa service` still speaks runit and needs a systemd backend in the `nawa` repository.
- **Added** Ventoy support: the initramfs finds the live image when the ISO is a *file* — it scans partitions (exFAT/NTFS/FAT/ext4, `exfat` and `ntfs3` are now in the initramfs) for an ISO holding `/live/rootfs.squashfs` and loop-mounts it (`iso-scan/filename=` / `findiso=` name it explicitly), and also looks at device-mapper devices (the ISO as Ventoy exposes it). The ISO ships `/boot/grub/loopback.cfg` and `grub.cfg` passes Ventoy's `iso_path`. Documented in `docs/boot-and-install.md`. **Not yet booted on real Ventoy** — logic covered by `tests/test-live-session.sh` and `tests/test-mkiso.sh`.
- **Added** a `live` user (no password, `wheel`+desktop groups, passwordless `doas`) in the live session, made by the initramfs in the overlay, with a login banner. `faseela-install` removes it from the installed system and locks root until its password is set (previously the copied live root carried root's empty password until `passwd root` finished). New `tests/test-live-session.sh`, run in CI.
- **Fixed** package builds filled the runner's disk: `nawa build` only wipes a package's work tree (`<builddir>/<id>/{src,pkg}`) when it builds *that* package again, so a run of ~20 Rust packages (COSMIC) left several GB of cargo `target/` each and died with `No space left on device` after 2 h. `bootstrap/build-packages-inner.sh` now deletes the work trees as soon as a build succeeds (also the ones of dependencies built with it), keeps the trees of failed builds because the workflow collects their `*.log` files, prints the free disk next to each `BUILT` line, and honours `KEEP_WORK=1` to keep everything. Covered by `tests/test-build-packages-inner.sh`.
- **Added** a Faseela GRUB theme (`branding/grub/`, exported by `branding/build.sh`): logo, night background, centred menu with a highlight bar. `mkiso.sh` and `faseela-install` use it only when both the theme and `unicode.pf2` are present, and fall back to the plain menu otherwise. Tests cover both cases (`tests/test-mkiso.sh`, `tests/validate-install.sh`); checked by booting the ISO in QEMU (BIOS and UEFI). Ships in faseela-repo's `faseela-branding` rel 2.
- **Simplified Bootstrap's Nawa source flow**: removed `bootstrap/nawa-source.toml` and `sync-nawa-recipe.py`; `fetch-nawa.sh` now reads the named `nawa` source and SHA-256 directly from the fetched package recipe, so the early seed build and the normal package build share one pin.

- **Fixed** normal users created by `faseela-install` now join the `render` group when it exists. This grants access to `/dev/dri/renderD*` for hardware Vulkan; the GUI session creates the group and documents it alongside `video`.
- **Fixed** the live ISO had **no installer**: `docs/boot-and-install.md` said `install.sh /dev/vda`, but nothing put the
  script in the image. `mkiso.sh` now installs it as `/usr/sbin/faseela-install` (the build fails without it).
- **Added** an interactive installer: `faseela-install` with no arguments asks for the disk (whole, unmounted disks only),
  hostname, time zone, an optional user (wheel for doas, plus seat/video/input/audio when they exist) and an optional swap
  file, prints the plan and asks for the typed disk name before writing. New flags `--user`, `--timezone`, `--swap`,
  `-i/--interactive` for the scripted form; bad values are refused before anything is touched. With no disk and no
  terminal it prints the usage before the root check (CI runs the tests as a normal user). `tests/validate-install.sh`
  covers the flags, the wizard (stub `lsblk`) and the refusals.
- **Fixed** (faseela-repo, `grub` rel 3) UEFI installs could not work from the live system: only the `i386-pc` platform
  was built, so `grub-install --target=x86_64-efi` failed. Both platforms are built now, each in its own build
  directory (rel 2 configured i386-pc in the source tree, whose `include/grub/cpu` link made the EFI build use 32-bit headers).
- **Changed** (faseela-repo, `linux` rel 9) the kernel config is made for real hardware: NVMe/AHCI/eMMC built in, wifi
  (iwlwifi, ath*, rtw88/89, mt7921, brcmfmac), bluetooth, GPUs (i915, amdgpu, nouveau, radeon), i2c-hid touchpads, HDA
  audio, webcams, laptop platform drivers, schedutil cpufreq, virtio-input. Not covered yet: Intel SOF audio, Thunderbolt.
- **Fixed** (faseela-repo, `mesa` rel 2, new `llvm` recipe) the slow GUI in QEMU: wlroots is `renderers=gles2` only, so
  everything went through mesa's `softpipe`. mesa now builds `llvmpipe` with a shared `libLLVM` (X86 target only; `llvm` rel 2 rewrites build paths its cmake config recorded, which the post-build lint rejects).
- **Added** `scripts/qemu-run.sh`: runs an ISO and an install disk with KVM, `-cpu host`, several CPUs, virtio-vga and a USB
  tablet; warns when there is no KVM. `--uefi`, `--boot-disk`, `--create-disk`, `--gl`. Tested by `tests/test-qemu-run.sh`.

## Unreleased — fail fast, say why

- **Added** `scripts/check-closure.py` and a `plan` step: the bootstrap packages already published in faseela-repo
  `stable` are unpacked and every ELF's `DT_NEEDED` must be provided by the closure — the stage3 self-host proof, in
  minutes instead of after the core (the perl -> libcrypt.so.1 failure of run 41256559078 is caught here).
- **Changed** `scripts/ci-report.py`: a known failure gets a "Likely cause / Fix" line above the raw error lines.

## Unreleased — releases without a tag

- **Added** to `release.yml` (manual run): `release` publishes a GitHub Release from the run, named `release_tag` or
  `build-<date>-r<run number>` (refuses an existing name); no `v*` tag needed. A `v*` tag still releases as before.
- **Added** `outputs=core`: builds the bootstrap only and skips the flavor legs — the first release of a fresh setup is
  `outputs=core` + `release`, it carries the seed rootfs that faseela-repo's package workflow builds in.
  The release notes list only the files the run produced; a failed build or boot test still blocks the release.

## Unreleased — flavors: build the core once, install the rest

- **Changed** stages 2 and 3 build only the **bootstrap flavor** of `flavors.toml` (faseela-repo): `base-devel`, `nawa`,
  `curl`, `ca-certificates` and what builds them (47 packages instead of the whole graph, ~150). `bootstrap/stage-set.sh`
  resolves the flavor into `<target>/faseela/bootstrap.set`; `filter_stage_set` (`final-root.sh`) applies it in both
  stages. `STAGE_SET=all` / `build-all.sh --stage-set all` restores the old behavior, and so does a faseela-repo
  commit that predates `flavors.toml` (`fetch-recipes.sh` now fetches `flavors.toml` + `scripts/flavor.py`).
- **Added** `bootstrap/mkflavor.sh`: installs a flavor (`iso-nogui`, `iso-gui`, `rootfs-min`, ...) from the package
  repository into an empty root, nothing compiled; a package the repository lacks is an error that points at faseela-repo's
  package workflow. `release.yml`'s matrix uses it: no more `WITH_GUI=1 stage2.sh`, no `mkrootfs-min.sh`.
- **Changed** `build-all.sh` refuses the iso stage with a partial stage set (`--no-iso`, then `mkflavor.sh`).
- **Added** `plan` job check (`scripts/check-flavor-packages.py`): warns, in a minute, when the package repository
  lacks packages of a flavor. New dispatch inputs `pkg_repo`, `flavor_from`, `verify_reproducible`.
- **Added** `bootstrap/verify-reproducible.sh`: stage 3 against stage 4 (stage 2 vs 3 differ by design: seed compiler vs
  ours). Report only unless `--strict`; known differences go in `profiles/reproducible-exceptions.txt`.
- **Kept** `mkrootfs-min.sh` and `profiles/skip-packages.txt` for now (used by `--stage-set all`); remove them once no
  flow needs the full graph.

## Unreleased — naming and housekeeping

- **Changed** the placeholder name `mydistro` is now `faseela` everywhere: default target `/mnt/faseela`, the
  in-chroot checkout `/faseela`, release assets (`faseela-x86_64.iso`, `faseela-gui-x86_64.iso`,
  `faseela-x86_64-rootfs.tar.zst` + `.sha256` + `.packages`, `faseela-x86_64-rootfs-min.tar.zst`), the ISO volume labels
  (`FASEELA`, `FASEELA_GUI`), the test variable `FASEELA_REPO` (was `MYDISTRO_REPO`) and the stage-1 target triple.
  Older entries below keep the old name on purpose.
- **Changed** the container image is now `ghcr.io/<owner>/faseela-build` (was `mydistro-build`). Anything that
  pulls the old name (e.g. faseela-repo's package workflow) must switch to the new one; old tags stay on ghcr.io.
- **Added** compatibility for the old names: `sync-repo.sh` leaves a `/mydistro -> faseela` symlink in the chroot
  (for faseela-repo's package workflow; `mkrootfs.sh` never ships it), and `fetch-rootfs-seed.sh` falls back to
  `mydistro-x86_64-rootfs.tar.zst` for releases made before the rename (`ROOTFS_LEGACY_ASSET`, empty = off).
  Tests F12/F13 cover it.
- **Moved** `docs/plan.md` to `docs/history/bootstrap-audit.md` (it is an audit record, not a plan).
- **Added** `CONTRIBUTING.md` and `.editorconfig`.

## Unreleased — releases that fit in 2 GiB

- **Changed** `mkiso.sh`: the squashfs is compressed with **xz** by default (was gzip; `-b 1M`, whole-image dictionary,
  x86 BCJ filter). `SQUASH_COMP=zstd|gzip` still works.
- **Added** `profiles/skip-packages.txt` + `filter_skipped` (`final-root.sh`, used by stage 2 and 3): the packages
  listed there are not installed into the shipped system. Default: `linux-firmware` (meta) and `linux-firmware-extra`,
  so only `linux-firmware-lite` (its `KEEP` list in faseela-repo is the single source of truth) reaches the ISO. They
  are still built and published by the package workflow: `nawa install linux-firmware` adds them. `STAGE_SKIP="a b"`
  overrides the list, `STAGE_SKIP=none` installs everything.
- **Changed** `mkrootfs.sh`: the big rootfs is a pure **build seed** — no kernel image, modules, firmware, `/usr/src`,
  docs or man pages (`ROOTFS_STRIP=0` keeps them); the kernel API headers (`linux-headers`) stay: glibc/gcc are
  built against them. zstd level 19 with `--long=27` (was 12). The small container rootfs is still `rootfs-min`.
- **Added** to the ISO job: a size report (firmware, modules, rust, gcc, biggest dirs and files) in the run summary,
  and a warning when an image is >= 2 GiB, before the release step finds out.

## Unreleased — structure and run reports

- **Organised**: tests moved to `tests/` (+ `tests/run-all.sh`, one summary table), `plan.md` to `docs/`,
  the README cut to the project overview; the NAWA reference, roadmap and boot/install notes moved to
  `docs/nawa-usage.md`, `docs/roadmap.md`, `docs/boot-and-install.md`; new `docs/architecture.md` and a `Makefile`
  (`make`, `make check`, `make build`, ...). `bootstrap/` and `scripts/fetch-rootfs-seed.sh` keep their paths:
  faseela-repo's package workflow calls them.
- **Added** the end-of-run report to `ci.yml` and `release.yml` (`scripts/ci-report.py`, job `run report`): verdict,
  jobs with times, failed step, error excerpt of the failing build log, artifacts. Tested by `tests/test-ci-report.sh`.
- **Fixed** stage 3 failing on Qualcomm firmware (`*.mbn` is Hexagon ELF, `NEEDED CORE_USER.so`): the two final-root
  ELF scans skip `usr/lib/firmware`.

## Unreleased — the recipes move to faseela-repo

- **Moved** `recipes/`, `.github/workflows/packages.yml` and the recipe tooling
  (`check-recipes.py`, `recipe-ids.py`, `fill-sha256.py`, `gen-recipes-extra.py`,
  `recipe_data_extra.py`, `pin-nawa-source.py`) to
  [faseela-repo](https://github.com/mrdevmohamed/faseela-repo), with their git
  history. `check-sources.py` and `rootfs-closure.py` stay: the ISO build uses them.
- **Added** `bootstrap/fetch-recipes.sh`: no pin file. A build fetches faseela-repo
  `main` once and records the commit in `.recipes-rev`; a sibling
  `../faseela-repo` checkout, `RECIPES_DIR` and `RECIPES_REF` override it.
  `build-all.sh`, `sync-repo.sh` and `mkrootfs-min.sh` call it; `recipes/` is
  git-ignored.
- `release.yml` has a `recipes` job that fixes the faseela-repo commit for the
  whole run (`recipes_ref` input), and the release notes name it. `ci.yml`
  fetches the recipes and tests `fetch-recipes.sh` (`test-fetch-recipes.sh`).
- The final root also gets `/usr/share/nawa/recipes-source` (which faseela-repo
  commit the snapshot is).
- `packages.yml` now runs in faseela-repo, publishes to that repository's
  releases with its own `GITHUB_TOKEN` (no `PKG_REPO` / `PKG_REPO_TOKEN`), and
  takes `bootstrap/`, `profiles/` and the rootfs from this repository.

## Unreleased — the recipe tree comes from `nawa sync`, not from a pinned package

- **Removed** the `nawa-recipes` and `nawa-repo` recipes and
  `scripts/pin-recipes-source.py`. The pinned tarball always lagged the code
  it was cut from (stage 2 died at `nawa-recipes` because the pin still held a
  literal `/build/src`), and `nawa-repo` needed a `dist/nawa.pub` that was
  never committed.
- `nawa` re-pinned to the commit that adds `nawa sync` (signed recipe tree in
  the repository index).
- The final root ships a **snapshot of this checkout's `recipes/`** in
  `/usr/share/nawa/recipes` (`snapshot-<hash>` in `/var/lib/nawa/recipes.rev`),
  so `nawa install` works offline; `nawa sync` replaces it with the newest
  signed tree. `dist/nawa.pub`, when committed, is installed into
  `/etc/nawa/trusted-keys/`; without it the build warns and trusts no key.
- `packages.yml` publishes the tree with `nawa repo-create --recipes
  /mydistro/recipes --recipes-rev $GITHUB_SHA` (skipped with a warning while
  the build root's nawa predates the flag) and prunes older recipe archives.

## Unreleased — the package manager moves to its own repository (dpm → nawa)

`pkgmgr/` (DPM) is gone from this repository. The package manager is now
**nawa**, developed in github.com/mrdevmohamed/nawa; everything here was
renamed accordingly. This is a clean break, not a drop-in upgrade:

- recipes `dpm`, `dpm-recipes`, `dpm-repo` → `nawa`, `nawa-recipes`, `nawa-repo`;
  `nawa` builds from the nawa tarball pinned in its recipe
  (`scripts/pin-nawa-source.py`), no longer from a local directory.
- `bootstrap/fetch-nawa.sh` unpacks that same pin into `nawa/` for stage 2;
  `sync-repo.sh` calls it.
- binary/crate `dpm` → `nawa`, `DPM_*` → `NAWA_*`, `dpm.toml` → `nawa.toml`,
  `/etc/dpm`, `/var/lib/dpm`, `/var/cache/dpm` → `/etc/nawa`, … ,
  archives `*.dpm.tar.zst` → `*.nawa.tar.zst`.
- the CI secret `DPM_SIGN_KEY_B64` is now `NAWA_SIGN_KEY_B64`; the repository
  signature format changed (`dpm-v1` → `nawa-v1`), so the package repository
  must be republished by the packages workflow before nawa will trust it.
- the public key committed for `nawa-repo` lives in `dist/nawa.pub`.
- nawa's own cargo tests, isolation matrix and smoke scripts moved to the nawa
  repository; `ci.yml` here keeps the script and recipe checks.

## Unreleased — feat: system config `/etc/dpm/dpm.toml`, default repository, install from repo or build

- New config layer `/etc/dpm/dpm.toml` (dir overridable with
  `DPM_SYSCONFDIR`) below the project `dpm.toml`: precedence is now
  flag > env > dpm.toml > /etc/dpm/dpm.toml > default. `dpm init --system`
  writes it; the `dpm` package ships it (`pkgmgr/dist/dpm.toml`, kept in sync
  with `config::system_template()` by a unit test; recipe rel 2).
- Built-in default repository
  `https://raw.githubusercontent.com/mrdevmohamed/faseela-repo/main`
  (`repo = ""` / `none` switches it off). `dpm upgrade` uses it too.
- New key `install_mode` (`DPM_INSTALL_MODE`): `auto` (default) | `repo` |
  `build` | `ask`. `dpm install <name>` takes each package from the
  repository when it has it (at least as new as the recipe, right
  architecture), otherwise builds it. Flags: `--build/-b`, `--from-repo/-r`,
  `--from <mode>`, `--repo <dir-or-url>`. The plan lists `[repo ]`/`[build]` per
  package; `repo` mode fails before touching anything; `auto` falls back to a
  build when the repository is unusable or a download/verification fails.
  Repository-only packages (no recipe) install as binary packages.
- `upgrade::open_repo` / `fetch_entry` extracted from `upgrade` (same
  trust, signature, freshness and archive checks) and shared with `install`.
- `dpm update` and `bootstrap/build-packages-inner.sh` always build
  (`--build`), so stage builds stay reproducible source builds.
- Tests: config layering/defaults (config.rs), `choose` prompt (confirm.rs),
  `tests/repo_install.rs` (auto / --build / --from-repo / binary-only /
  fallback / system-config precedence). Existing integration test helpers pin
  `DPM_SYSCONFDIR` and `DPM_INSTALL_MODE=build`.

## Unreleased — feat: per-recipe download mirrors (`package.mirrors`)

- A release build died in stage2 at `rsync` (102/118): `download.samba.org`
  answered 503 / timed out on all 4 attempts. `candidate_urls` only knew
  mirrors for GNU hosts, so any other host (github, samba, gitlab,
  freedesktop, ...) was a single point of failure.
- Recipes may now list `mirrors = [...]` under `[package]`. After `source`
  (and the built-in GNU mirrors) fails, dpm tries them in order.
  `%{version}` & co. are expanded. Mirrors need no trust: every candidate is
  verified against the recipe's `sha256`, and a mirror serving other bytes is
  rejected (nothing is cached) and the next one is tried.
- `fetch::download_cached` keeps its signature (used by `upgrade`); the new
  `download_cached_with_mirrors` / `candidate_urls_with` carry the extra URLs.
- `rsync` declares `rsync.samba.org/ftp/rsync/src/` as a fallback.
- Note: `mirrors` is part of recipe.toml, so adding it changes that recipe's
  deterministic build id (docs/design/build-isolation.md §7).
- Tests: parsing/validation of `mirrors` (recipe.rs); fallback, dedupe and
  wrong-bytes rejection (fetch.rs).

## Unreleased — fix: stage3 closure rebuild died at bc ("readline works only with flex")

- First real `--isolation closure` run (after the pre-flight fix the build now
  gets past stages 0-2 and the sandbox world build): the hermetic pass rebuilt
  m4, perl, autoconf, automake, bash, ncurses, readline cleanly, then
  `bc-1.08.2` failed at configure —
  `configure: error: readline works only with flex.`
- Root cause is a missing declaration, and closure isolation is designed to
  surface exactly those (docs/design/build-isolation.md §5.1: "a missing
  declaration fails the build ... instead of silently linking against
  whatever happens to be installed"). bc 1.08.2's configure hard-errors when
  readline is on but the lexer generator is flex-less; the sandbox pass had
  passed only because the Debian seed's flex leaked in (stage1-inner verifies
  `flex` among the seed tools).
- `bc` now declares `flex` in `depends.build` (flex is not part of
  base-devel), which also pins the build order (flex is closure-rebuilt
  before its dependent instead of whenever the world list happens to reach
  it).
- Latent bug fixed in the same class: `flex` execs `m4` at runtime to expand
  its skeleton (Debian/Arch/Fedora all mark flex as depending on m4), but
  `flex` declared `run = []`. Every flex-using build relied on the seed's
  m4; under closure, linux/grub/mesa/bc would have invoked a flex whose m4
  is absent. `flex` now declares `run = ["m4"]`, which `closure_of` pulls
  transitively into every build root that contains flex.
- Validated by the repo's own gates: `scripts/check-recipes.py` (parse,
  unique names, existing deps, no cycles) and TOML parsing.

## Unreleased — fix: --no-iso builds died in pre-flight ("iso stage misses host tool(s): xorriso")

- The release workflow's `core` job builds `build-all.sh --no-iso` on hosts
  that install no ISO tools ("No ISO host tools here: the ISOs are made by
  the matrix jobs"), but the pre-flight host-tool check still ran for the
  (switched-off) ISO stage, so the job died with exit 2 before stage 0 —
  `tar: mydistro: Cannot stat` in the later "pack" step was only the cascade.
- `preflight()` now skips stages disabled with `--no-iso` / `--no-rootfs`
  (`stage_skipped`) exactly like the start-point computation and the
  pipeline loop already did; the tool check still fires for every stage
  that will actually run, so a plain `build-all.sh` still fails fast when
  xorriso is missing.
- Regression tests (`scripts/test-build-all-mock.sh`, section G2): a
  `--no-iso` build must succeed with the ISO tools removed from PATH
  (mirrors the CI core job), while a full build on that PATH must still
  fail with `iso stage misses host tool` (negative control, vacuously
  skipped on hosts that happen to have all five ISO tools).

## Unreleased — fix: stage2 died at xz ("./configure: No such file or directory")

- `xz-5.8.1.tar.xz` is compressed with `--check=sha256`, which `lzma-rs` 0.3.0
  refused to decode. `detect_source_format` swallowed that error and answered
  "not a tarball", so build.rs staged the `.xz` as a single-file source and
  `./configure` was never extracted. Fixed twice over:
  - `lzma-rs` is replaced by `lzma-rust2` 0.15.8 (all xz check types incl.
    SHA-256; streaming `Read` adapter, so the socketpair + worker-thread
    shim is gone; still on `sha2` 0.10). `vendor/` was regenerated with
    `cargo vendor`: only `lzma-rs`, `byteorder`, `crc`, `crc-catalog` left
    and `lzma-rust2` came in. MSRV 1.77 -> 1.82 (lzma-rust2's requirement);
  - `detect_source_format` claims `TarXz` when the xz decoder fails before
    producing a tar header, so extraction surfaces the real error.
  Regression tests: `tar_xz_with_sha256_check_extracts`,
  `corrupt_xz_is_an_extraction_error_not_a_single_file`.

## Unreleased — dpm fetches and extracts without external commands

- dpm no longer shells out to `curl`, `tar`, `cp` or `chroot`; all of these
  run in-process now, so a build only needs bash and the recipes' own
  toolchain — not a host with GNU coreutils/tar and network tools installed:
  - `fetch.rs`: downloads go through `ureq` (rustls, bundled webpki roots,
    proxy from the environment). Behaviour parity with the old curl flags:
    http(s) only, redirects must stay on https (`--proto-redir =https`),
    retries on transient failures (`--retry 3`/`2`), 20s connect timeout,
    `download` still fails on 4xx (`-f`) while `download_opt` still treats
    404-class answers as "file absent" — with one deliberate tightening:
    5xx answers are retried and then reported as errors instead of looking
    like an unpublished `.sig`, so a broken mirror can no longer make an
    optional signature silently disappear. A per-read timeout (60s) keeps a
    stalled mirror from hanging a build forever, and interactive terminals
    get a MiB counter like curl's meter.
  - `fetch.rs`: source tarballs (tar / tar.gz / tar.bz2 / tar.xz / tar.zst)
    are detected by content (magic bytes + tar header check, incl. the v7
    checksum fallback) and extracted with the tar crate plus in-process
    flate2/lzma-rs/bzip2/zstd decoders. GNU tar `--no-same-owner` semantics
    are preserved by construction (ownership never restored, suid bits
    dropped, mtimes kept), `..` entries are skipped with a warning like
    bsdtar, and hard links are materialised even when their target appears
    later in the archive. This also removes the silent dependency on the
    host's gzip/xz/bzip2 binaries that the external `tar` call had.
  - `fetch.rs`: `local:` sources are copied by a pure-Rust `cp -a`
    equivalent (symlinks stay symlinks, modes/timestamps preserved, hard
    links kept, ownership preserved as root).
  - `install.rs`: hook chroots use `chroot(2)`+`chdir(2)` in the child's
    pre-exec hook — the external coreutils `chroot` binary is gone (which
    matters because those hooks are exactly what install/upgrade it).
  - `service.rs` still calls runit's `sv` for live service status: that is
    feature-detected, optional, and `sv` is part of the supervised system
    itself, not a host tool dpm depends on.
- New dependencies are vendored like everything else (`scripts/vendor-dpm.sh`);
  the bootstrap stays fully offline (`--offline --locked`).

## Unreleased — the layer cache survives `sudo` runs (§4.3 reachability)

- `recipes/base/base-files` rel 3: create `/usr/bin/sh -> bash`. Nothing in
  the package base ever created a `sh` (`dash`/`busybox` are not in the
  world either), so every `./configure` died with `bad interpreter: No such
  file or directory` the moment a build really used the assembled root
  (closure), and `bootstrap/seed-from-rootfs.sh` — which requires
  `/usr/bin/sh` — could never have accepted this rootfs as a seed. Stage
  builds never noticed: the Debian seed chroots always had a `/bin/sh`.
  bash is the `sh` on purpose: the stage2 scripts use bash constructs, so
  dash would break them.
- `recipes/base/ncurses` rel 2: with this configure set the term library is
  merged into `libncursesw` and upstream never installs a separate
  `libtinfo.so.6`, but binaries built elsewhere (or against seed hosts)
  load with `NEEDED libtinfo.so.6` — bash's package bash could not load
  inside a closure build root (`bash: error while loading shared
  libraries: libtinfo.so.6`, configure exit 127) and the finished rootfs'
  own `/usr/bin/bash` was equally dead. The recipe now installs
  `libtinfo.so.6` / `.so` as symlinks to the merged `libncursesw`
  (every tinfo entry point is exported by it). After this, rebuild ncurses
  (`dpm build ncurses --isolation sandbox`), then bash — the closure build
  root finds the symlink and the old bash layer loads again.
- Fixed the closure build failure
  `sandbox: overlay layer <rootfs>/var/cache/dpm/layers/layers/<sha> is
  missing` (exit 125) for `sudo dpm build` with `--root` under `$HOME`: the
  layer cache is reachable for dpm but the overlayfs lowerdirs are resolved
  *inside* the sandbox, whose §4.3 map covers only the caller's id — a home
  directory with mode 700 owned by that unmapped uid blocks every stat of
  the layers. `dpm build` now checks the cache's reachability up front
  (`sandbox::first_untraversable_ancestor`) and, when it cannot work,
  says so and falls back to extract-per-build instead of failing
  mid-configure; `mount_layers` reports `PermissionDenied` as "not
  reachable by the sandbox's mapped identity" instead of "is missing".
  The cache default was also fixed so the layers stop doubling:
  `<root>/var/cache/dpm` is the cache *root* (`DPM_LAYER_CACHE` overrides
  it) and the per-archive layers land at `<root>/var/cache/dpm/layers/<sha>`
  — previously the default passed the `layers` dir as the root, producing
  `.../dpm/layers/layers/<sha>` on disk. Existing doubled caches are simply
  stale (delete `layers/layers`); new layers are written to the documented
  layout.
  To keep the layer cache for root runs, keep the rootfs/builddir outside
  such trees (`DPM_LAYER_CACHE=/var/tmp/dpm/cache` is one way), or build
  as a normal user (rootless runs map their own identity).

## Unreleased — the rootfs is a build artifact and the next build's seed

- New stage 4 `rootfs` (`bootstrap/mkrootfs.sh`): the finished final root is
  packed into `mydistro-x86_64-rootfs.tar.zst` with a `.sha256` and a
  `.packages` inventory, validated after writing, and refused when it is not
  a clean finished root. The ISO stage is now stage 5 (`--from-stage iso` is
  unchanged; `--from-stage 4` now means the rootfs stage).
- `build-all.sh --seed-rootfs FILE [--seed-rootfs-sha256 HASH]`: build with a
  previous build's rootfs instead of the Debian seed (stage 0 is not needed).
  Stage 1 verifies and unpacks it and `bootstrap/seed-from-rootfs.sh` turns it
  into a seed (toolchain check, dpm db parked so stage 2 rebuilds everything,
  `/opt/seed/{env.sh,manifest.txt}`). The seed's checksum is part of stage 1's
  input fingerprint. New options `--no-rootfs`, `--rootfs-out`.
- `release.yml`: uploads the rootfs next to the ISO (workflow artifact and
  release asset) and builds each release from the previous release's rootfs
  (`scripts/fetch-rootfs-seed.sh`, checksum-verified; new input `seed:
  auto|rootfs|debian`). The first release still bootstraps from the Debian seed.
- Tests: `scripts/test-rootfs.sh` (new, run by CI) and an extended
  `scripts/test-build-all-mock.sh` (six stages, rootfs seed scenarios).

## Unreleased — dpm builds with the distro's own Rust

- Fixed the stage 2 failure `cargo: command not found` (exit 127) while
  building the `dpm` recipe: the sandbox PATH is `/usr/bin:/usr/sbin` and the
  seed's cargo lives in the hidden `/opt/cargo`.
- New recipe `rust` (official binary release, sha256-pinned; rustc, cargo and
  rust-std only). `dpm` now declares `build = ["rust"]`, so cargo is part of
  the dependency graph instead of an implicit seed tool.
- dpm's crates are vendored in `pkgmgr/vendor` (`scripts/vendor-dpm.sh`);
  stage 2 step 1 and the `dpm` recipe build with `--offline --locked`.
- `recipes/base/dpm` version corrected to 0.8.0 (it still said 0.7.0).
- `boot/busybox` (rel 2) installs only `/usr/bin/busybox`, no applet symlink
  farm. The symlinks (`/bin/tar -> busybox`, ...) shadowed GNU tar in the build
  root, and busybox's xz decoder rejected the large rust tarball.

## 0.8.0 — dependency-aware commands (pkgmgr)

The one thing 0.7 still made you do by hand was walk the dependency list:
`dpm deps X`, then build and install every entry yourself, in order.

- **`dpm install <name>...`** builds and installs the packages *and every
  missing dependency* (build + run, transitive) from the recipes. It prints
  the plan, asks (`--yes` for scripts), shows `[n/total]` progress and a total
  time, locks the db around each install only, and after a mid-plan failure
  says how many packages were installed and that re-running continues where it
  stopped. Named packages are recorded `explicit`, pulled-in ones `dependency`.
  `-n/--dry-run` shows the plan only; `--no-deps` skips dependencies.
  `dpm install <archive>` keeps working unchanged (any argument ending in
  `.dpm.tar.zst` or containing `/` is an archive; several may be given).
- **`dpm outdated`** / **`dpm update [name...]`** — compare installed versions
  with the recipes; update rebuilds the outdated ones in dependency order and
  keeps each package's install reason.
- **`dpm autoremove`** (`-n`, `-y`, `--build-deps`) — removes dependency
  packages nothing needs, dependents first. Build tools of kept packages stay
  unless `--build-deps` is given.
- **`dpm list -e` / `-d`** — only explicitly installed packages / only
  dependencies.
- Shell completions know the new commands; `install` completes package names
  as well as files.
- Internals: the planning logic lives in `src/plan.rs` as pure functions with
  unit tests; `prepare_build` is shared by `build`, `install <name>` and
  `update`.

## 0.7.0 — DPM UX overhaul (pkgmgr)

### Stop repeating yourself
- **`dpm.toml` config file**: dpm reads the nearest `dpm.toml` at or above the
  current directory (like git; `DPM_CONFIG` names one directly). Keys: `root`,
  `recipes`, `builddir`, `profiles`, `jobs`, `repo`. Per-key precedence:
  flag > env var > file > default; relative paths in the file anchor at the
  file's own directory; unknown keys fail loudly. `dpm init` writes a
  commented template; `dpm config show` prints the effective values with each
  one's source.
- **Environment variables**: `DPM_ROOT`, `DPM_RECIPES`, `DPM_BUILDDIR`,
  `DPM_PROFILES`, `DPM_JOBS`, `DPM_REPO`.
- **Global flags anywhere**: `--root --recipes --builddir --profiles --jobs`
  are accepted before or after the subcommand (`dpm install --root /x a.zst`
  works exactly like the old `dpm --root /x install a.zst`).
- `dpm upgrade` picks its repository from the config's `repo` key /
  `DPM_REPO` when `--repo` is absent.

### Explore before you act
- **`dpm search <term>`** — case-insensitive search over recipe names and
  summaries, with an installed-marker per hit and `--glob` for `*`/`?`
  patterns against the name.
- **`dpm info <name>`** — version, arch, summary, license, source (pinned or
  not), depends (build/run/check), sandbox policy, recipe path, and the
  installed state (reason, date, size, file count).
- **`dpm why <name>`** — reverse dependencies: which installed packages need
  it (so you know what breaks before removing), `--tree` scans the whole
  recipes tree too.
- **`dpm list [pattern]`** — `query` keeps its exact old output when piped,
  gains an optional name filter and a colored header on a terminal; `list`
  is an alias.

### One-step builds
- **`dpm build --install <name>`** — builds the recipe and installs the fresh
  archive into `--root` in a single command (`--force` passes through to the
  install). The db lock wraps only the install step, never the build itself.

### Safety and presentation
- **Confirmations**: `remove` shows version, file count and reverse
  dependencies before asking `y/N`; `upgrade` shows the plan and asks.
  Non-interactive runs REQUIRE `--yes` — a piped stdin without it is refused,
  never silently guessed (install never asks; the bootstrap is unaffected).
- **Smart colors**: names bold, versions cyan, installed green, warnings
  yellow — only on a real terminal. Pipes and scripts receive byte-identical
  plain text. Honors `NO_COLOR` and `DPM_COLOR=always|never|auto`.
- **Did-you-mean**: unknown package/recipe names get suggestions from the
  recipe graph (`dpm build gzp` → *did you mean `gmp` or `gzip` or `gcc`?*),
  both for `deps`/`build` targets and for missing dependency declarations.
  A missing archive path suggests the closest files that do exist.
- **Shell completions**: `dpm completions bash|zsh|fish` prints hand-written
  scripts (no new crates — the offline vendored self-hosting build stays
  dependency-free); package names complete dynamically via the hidden
  `dpm __complete_pkgs`.

### Compatibility notes (deliberate breaks, scripts updated in-tree)
- `dpm remove` and `dpm upgrade` in non-interactive scripts now need `--yes`.
  `scripts/smoke-v05.sh`, `scripts/smoke-v06.sh` and the bootstrap docs were
  updated; both smoke suites pass against the release build.
- 139 tests (was 113): new units cover config precedence/discovery, the
  suggestion ranking, the color policy, glob matching, date/size formatting
  and the confirmation contract; new e2e tests cover flags-after-subcommand,
  search/info/why/list, `build --install`, completions output and the
  non-interactive refusal.

## Unreleased

### Bootstrap audit: input-tracked resume, verified self-hosting, hardened gates
- **Resume is now input-tracked** (`build-all.sh`): every finished stage
  records a fingerprint of its inputs (stage scripts, recipe/profile trees,
  effective options, seed identity) in `<stage>.inputs`; a stamp whose inputs
  changed — or that predates input tracking — is invalidated together with
  everything downstream, with a notice naming the changed keys. This fixes
  the silent-skip class of bugs: `--with-gui` after a default build, a later
  `--stage3-world`, `--vol-id`/`--squash-comp` changes, recipe edits and
  stage-script edits used to be quietly ignored on re-run and report success.
- A stage that runs invalidates all later stamps (upstream-continuity
  invariant); `--from-stage S` re-runs S itself — including the seed when it
  would otherwise be adopted.
- **Concurrency**: the state dir is `flock`ed; a second concurrent
  `build-all` against the same target exits immediately. `--list-stages`
  reports `done` / `stale (inputs changed|not recorded)` / `FAILED` /
  `pending` / `done (adopted)`; failed stages leave a marker that is cleared
  on their later success.
- **`--wipe` safety**: refuses FHS top-level paths and their interiors, the
  repo and every ancestor of it, `$HOME`, mountpoints, and targets with
  `dev/proc/sys/run` still mounted; prints the size before deleting; a
  refused invocation creates nothing. All refusals now run BEFORE any state
  is created.
- **Seed provenance**: `build-seed.sh` gates on root + x86_64 up front,
  warns loudly on `ldconfig -r` failure, records `opt/seed/manifest.txt`
  (exact .deb names, rustc version, host, date) inside the tarball and
  writes a `seed.tar.zst.sha256` sidecar. Adoption and stage 1 verify the
  sidecar (a corrupt seed is rebuilt, not adopted) and stage 1 runs
  `zstd -t` before unpacking anything over the target.
- **Stage 3 proves self-hosting** instead of trusting exit codes: gcc and dpm
  must be db-owned (ours, not the seed's), a pthread C program must compile
  AND run after the seed is deleted, and no ELF in the final root may
  reference `/opt/{seed,cargo,rustup,cross-tools}` (interpreter, DT_NEEDED
  or RPATH — `verify_final_root_no_seed_refs` in `final-root.sh`). The
  toolchain set is derived from `recipes/toolchain/` instead of a hardcoded
  list.
- **ISO structural validation** (`mkiso.sh`): xorriso is required up front;
  after `grub-mkrescue` the image must actually contain
  `/boot/<kernel>`, `/boot/initramfs.img`, `/boot/grub/grub.cfg` and
  `/live/rootfs.squashfs` (verified via `xorriso -indev -ls`) or the stage
  fails — still not a boot test, and documented as such.
- **Fixed dead precondition checks** (found by the new mkiso test):
  `$(ls glob | sort | tail)` under `set -euo pipefail` killed the script
  silently (exit 2) on exactly the paths the friendly errors were written
  for — the kernel check in `mkiso.sh`, the per-package archive checks in
  `stage2-inner.sh`/`stage3-inner.sh`, the modules-dir warning in
  `initramfs.sh`, and `find_archive` in `final-root.sh` (which only survived
  by accident of its `||`-list call context). All now fail with their
  intended message and exit code; mkiso's fatal messages go to stderr.
- **Stage 2 can re-run after stage 3** (`--from-stage 2` world rebuild):
  `/opt/seed/env.sh` is sourced only when present and the installed
  `/usr/bin/dpm` is reused when the seed's cargo is gone (fail loudly if
  neither). The leftover one-time `REBUILD_AFTER_CHANGE="readline"` hack is
  gone; the documented procedures are `--from-stage 2` (everything) or
  `dpm --root / remove <pkg>` + re-run (one package).
- **Repo sync into the chroot** (`sync-repo.sh`, new): stages 1-3 copy the
  repo without the ~1 GB seed tarball, the multi-GB `seed-root` scratch and
  the host's `pkgmgr/target` cargo output (merge semantics preserved).
- **initramfs.sh**: scratch in `mktemp -d` (not the repo dir), option values
  are validated; **ensure-chroot-mounts.sh**: a failed resolv.conf copy now
  falls back to public resolvers instead of a silently dead DNS; every
  build log starts with an audit header (args, host, tool versions, seed
  identity, commit).
- **Pre-flight**: zstd/unshare/pivot_root/mount are checked for stages 1-3
  alongside the ISO tools (xorriso added).
- **Tests**: `scripts/test-build-all-mock.sh` extended to 131 checks
  (input invalidation, cascade, legacy stamps, failure markers, lock, seed
  sidecar adoption, `--from-stage seed` force, `--wipe` refusals, dry-run
  purity); new `scripts/test-mkiso.sh` (27 checks: gates, structural
  validation, failure propagation); `scripts/test-final-root.sh` extended
  with the seed-reference ELF scan against gcc-built poisoned binaries (22
  checks). All three are now actually wired into CI, plus
  `validate-install.sh` which had never been run in CI either.
- **Docs**: `bootstrap/README.md` gains the stage contracts, the seed trust
  boundary (the bootstrap is NOT source-only), the verified-vs-intended
  boundary, a test inventory and known limitations; the main README's
  "every recipe carries a sha256" claim is corrected (32 GUI placeholders
  by design) and the pipeline description matches the new resume semantics.

### Fix stage-2 ninja failure: `c++: not found`
- The Debian/Ubuntu seed lacked the `c++` symlink (an `update-alternatives` link
  that `dpkg -x` never creates), so ninja's bootstrap (`configure.py` runs plain
  `c++`) failed at stage2 [3/89]. `build-seed.sh` now links `c++ -> g++`;
  `stage1-inner.sh` checks for it; `stage2-inner.sh` repairs existing seeds on
  every run, so a resumed build needs no stage-1 rerun.

### Two-root build: clean final root separate from the build root
- Packages are now installed into the build root `/` (needed for later builds)
  **and** into a clean final root `TARGET/sysroot` (`/sysroot` in the chroot).
  The ISO is built from the final root only, so no Ubuntu seed files, `/opt/seed`
  or build directories can leak into the image.
- New `bootstrap/final-root.sh` (install/sync/seal helpers) used by stage2/stage3;
  `final root` sync makes resumed builds and `--from-stage 3` safe, and
  `ldconfig -r` is run once at the end (dpm skips glibc's hook in a shell-less root).
- `build-all.sh`: `--single-root` (legacy layout); a layout switch invalidates
  stage 2/3/iso stamps; the ISO stage refuses a missing final root.
- `mkiso.sh`: takes the final root; squashfs excludes are passed only if present.
- Tests: `scripts/test-final-root.sh` (new, in CI) and extended
  `scripts/test-build-all-mock.sh` (layout cases A11-A13, L, M, N, O).

### Fix stage-2 glibc build failure on Ubuntu seed compiler
- `recipes/toolchain/glibc`: configure with `CC="gcc -U_FORTIFY_SOURCE"`.
  The seed gcc (Ubuntu 24.04, gcc 13) defines `_FORTIFY_SOURCE=3` by default and
  glibc's `-Wp,-U_FORTIFY_SOURCE` does not cancel it, so `misc/syslog.c` failed
  with `inlining failed in call to 'always_inline' 'syslog'` (stage2, 12/115).

### Stage scripts enter the target with pivot_root instead of chroot
- New `bootstrap/enter-root.sh TARGET CMD...`: private mount namespace +
  `pivot_root`, then a lazy unmount of the host root (via `umount`, else
  `python3`, else `perl` inside the target). stage1/2/3 use it in place of
  `chroot`.
- Reason: the kernel refuses `unshare(CLONE_NEWUSER)` from a chrooted process,
  so `--isolation sandbox` could never work during the bootstrap
  ("cannot create a user namespace (Operation not permitted)").
- `build-all.sh --isolation closure` uses `sandbox` for stage 2 (closure needs
  the stage-3 archive set); `stage2.sh` stops early on an empty target.
- Sandbox: root-installed uid/gid map now includes the caller's own id
  (`0 <uid> 1` + `1 100000 65535`), fixing builds reading back as uid 65534.

### One-command pipeline driver: `bootstrap/build-all.sh`
- **`sudo bootstrap/build-all.sh /mnt/mydistro`** runs the entire pipeline
  (seed → stage1 → stage2 → stage3 → ISO) with the orchestration the
  individual stage scripts lack:
  - **stamp-based resume**: each finished stage is stamped; after a failure
    the same command re-runs and skips what already succeeded. The state
    directory (`$(dirname TARGET)/.<name>.build/` — stamps, one timestamped
    log per run, per-stage timings in `meta`) lives OUTSIDE the target, so
    nothing leaks into the squashfs/ISO.
  - **failure trap**: on failure prints the failed stage, the log path, the
    exact resume command (original arguments included) and the
    `umount-chroot.sh` hint; the target is kept for resume.
  - **pre-flight checks** before any stage starts: root (unless starting at
    stage 4), ~10 GB free space on the target filesystem, host tools for the
    stages that will actually run (`curl`, `mksquashfs`, `grub-mkrescue`,
    `gcc`, `make`), plus a network reachability warning.
  - **knobs**: `--from-stage seed|1|2|3|iso` (restart point; that stage and
    everything after it re-runs), `--fresh`, `--wipe` (guarded delete of a
    previous target), `--no-iso`, `--keep-mounts`, `--isolation
    none|env|sandbox|closure`, `--stage3-world`, `--with-gui`, `--jobs`,
    `--vol-id`, `--squash-comp`, `--out`, `--dry-run` (prints the commands,
    writes nothing), `--list-stages`.
  - a hand-built `seed/seed.tar.zst` is adopted on the first run instead of
    re-downloading the toolchain; a non-empty target without build state is
    refused unless `--wipe` is passed.
  - success epilogue: per-stage elapsed times, ISO path/size, automatic
    `umount-chroot.sh`, and next-step hints (validate-install.sh, boot,
    install.sh).
- Tested by `scripts/test-build-all-mock.sh` (mock stage scripts; 48
  assertions covering the full run, resume, `--from-stage` invalidation,
  failure trap, `--no-iso`, safety refusals, `--wipe`, side-effect-free
  dry-run and seed adoption).

### Build isolation — Phases 5 & 7 complete (the plan is fully implemented)
- **Layer cache (Phase 5, §5.3 v2)**: every closure archive is extracted
  once into `<cache>/layers/<archive-sha256>/` (`DPM_LAYER_CACHE` overrides,
  default `<root>/var/cache/dpm/layers`, `DPM_NO_LAYER_CACHE=1` disables)
  and the build root is mounted as an **overlayfs** over those layers inside
  the sandbox instead of being re-extracted per build. Requires overlayfs in
  a user namespace (kernel ≥ 5.11); `dpm build` probes it
  (`dpm sandbox-probe overlay`) and falls back to extract-per-build with a
  note — same result, same trust (the archive is signature-verified on every
  assembly, cache hits included). Paths containing `,` or `:` fall back to
  v1 (overlayfs data strings cannot express them).
- **`dpm build --use-cache`** (opt-in): an archive whose recorded
  `build_id` (sidecar `<out>/<archive>.buildid`) matches the id the current
  inputs produce — recipe bytes, source sha256, closure archive set, profile
  flags — is reused without running anything (the check happens before the
  source download). Recipe edits, version bumps or dependency changes force
  a rebuild. `--rebuild-check` always ignores the cache.
- **Rootless builds (Phase 7)**: `dpm build` up to and including
  `--isolation closure` works unchanged as a normal user — the sandbox
  self-writes its `0 → <caller-uid>` map and stages under its private
  `/tmp`; the archive still records uid/gid 0. New tests/rootless.rs runs
  the full closure dance unprivileged (as `nobody` via setpriv when the
  test runner is root, directly when the runner already is a normal user).
- `dpm sandbox-probe` gained the `overlay` probe (also listed in the
  full-probe output).

### Installer / initramfs
- **The disk-installed system now keeps the package cache**: install.sh
  copies `/var/cache/dpm` (minus the re-downloadable `remote/` subcache)
  onto the target after the main rsync, so `dpm rollback <pkg>` and offline
  reinstalls work there. Opt out with `--no-pkg-cache`.
- install.sh excludes `/build3` (stage3's build dir) from the system copy,
  and mkiso.sh excludes it from the squashfs — its archives are already
  installed and cached in `/var/cache/dpm`.
- **initramfs module loading is dependency-aware**: when the target root
  has `lib/modules/<kver>/modules.dep`, the initramfs stages the storage/
  HID/filesystem modules **with their full dependency closure** plus
  `modules.dep` itself, and /init loads them with busybox `modprobe`
  (correct load order, no hand-kept list). The flat `/modules` copy +
  `insmod` loop remain as the fallback for roots without `modules.dep`.

### Build isolation (docs/design/build-isolation.md — Phases 1–4 & 6)
- New isolation levels for `dpm build`, selected by `--isolation` or the
  profile's `[build] isolation` (default stays `none` — today's behaviour —
  until the tree is proven at each level):
  - **`env`** — the build section sees *only* the §6 whitelist (PATH, HOME,
    TMPDIR, LC_ALL=C, TZ=UTC, SHELL, SOURCE_DATE_EPOCH, the profile's
    CFLAGS/CXXFLAGS/LDFLAGS, DPM_JOBS/SRCDIR/PKGDIR) with umask 022.
    `SOURCE_DATE_EPOCH` is the newest source mtime (or the recipe's
    `[package] source_date_epoch` pin). Archives are normalised (uid/gid 0,
    empty uname/gname, `mtime = min(mtime, SDE)`) and `.PKGINFO` drops the
    wall-clock `build_date` in favour of `source_date_epoch` + `build_id`
    (sha256 of recipe ‖ source ‖ closure ‖ flags), so the same recipe + inputs
    always produce the same archive hash. `dpm build --rebuild-check` builds
    twice and verifies exactly that.
  - **`sandbox`** — the section runs inside user/mount/pid/net/ipc/uts
    namespaces created by dpm itself (new `libc` usage — already in
    Cargo.lock, so the offline vendored bootstrap is unchanged): read-only
    root (an accidental `make install` without DESTDIR fails loudly instead
    of writing into the running system), private size-limited `/tmp`,
    minimal `/dev` (binds, devpts, shm), fresh `/proc` for the new pid
    namespace (host processes invisible), masked `/home`, `/root`, `/run`,
    `/mydistro`, `/opt/seed`, the build dir and the package caches, loopback
    only networking (a host listener is unreachable), fake-root identity
    (uid 0 inside, an unprivileged id outside), `RLIMIT_CORE=0`,
    `PR_SET_NO_NEW_PRIVS`, all capabilities dropped, per-section timeout that
    kills the whole pid namespace (exit 124 like timeout(1)). When PID 1
    exits, the kernel kills leftover build daemons.
  - **`closure`** — like `sandbox`, but the root is **assembled from built
    archives** (`base-devel` ∪ the declared build deps ∪ their run deps,
    plus `depends.check` with `--check`), each signature-verified first.
    Nothing else exists, so a missing declaration fails as
    `command not found` / `cannot find -lfoo` — the failure is the audit.
- New `base-devel` meta recipe defines the base toolchain set; after it,
    `depends.build` means "beyond base-devel".
- New recipe surface: `[depends] check = [...]` (test-only tools),
  `[sandbox] network = true` (needs `--allow-network`; recorded as
  `impure = network` in `.PKGINFO`), `[sandbox] sysfs = true`, and
  `[package] source_date_epoch`.
- Post-build lint (`env` level and up): a pure-Rust ELF reader maps
  `DT_NEEDED` to owning packages and warns when `depends.run` misses one
  (Phase 6a), and **errors** on leaked build paths (`/build/src`,
  `/build/pkg`, the host build dir in rpath/`.la`/`.pc`), files outside the
  allowed trees, `/usr/local`, stray `/tmp`, and world-writable files.
- `dpm sandbox-probe` (hidden) reports which kernel features this host
  allows; a build refuses to weaken isolation silently and says to pass
  `--allow-degraded` when a restricted container is detected (masked `/proc`
  instead of a fresh one, etc.). Integration tests skip with a message on
  such hosts instead of failing.
- The kernel recipe now enables `USER_NS`, `PID_NS`, `NET_NS`, `IPC_NS`,
  `UTS_NS` explicitly (USER_NS defaults to n — without it the distro's own
  kernel cannot run its own build sandbox).
- Bootstrap stages accept `STAGE2_ISOLATION` (none|env|sandbox) and
  `STAGE3_ISOLATION` (none|env|sandbox|closure); stage3 with `closure`
  builds `base-devel` first, since it is the base layer of every build root.
- Unprivileged hosts that cannot create `/build` stage under the sandbox's
  private `/tmp` instead (recipes always see the path through
  `%{srcdir}`/`%{pkgdir}`, never hardcoded) — groundwork for the rootless
  Phase 7. The sandbox spec is TOML (not JSON) to avoid a new dependency
  in the offline vendored bootstrap.

### Package manager
- Fixed `dpm upgrade` with a recipe tree present: every upgrade target is
  installed by definition, and the dependency resolver treats "installed" as
  "done" — the plan order came back **empty**, so `dpm upgrade` reported
  success while applying nothing (foreign repo packages were still upgraded,
  which masked the bug). Targets are now ordered through the recipe graph
  regardless of installed state, and only planned names can appear in the
  order (a build-only dependency of a planned package can no longer leak
  into it).
- New `dpm deps-all --include-installed`: list every recipe even when the db
  already records it (the default stays "skip installed" so a resumed stage2
  rebuilds only what is missing). Without it a `STAGE3_WORLD=1` stage3
  silently rebuilt **nothing** for the same resolver reason; stage3 now uses
  the flag and fails loudly when the installed dpm is too old to know it.
- `dpm remove` is journaled like install: files move into a hidden
  `.dpm/rm-<stamp>/` dir first and are restored when anything fails (a file
  that cannot be moved, or the db update), instead of being unlinked
  directly — a crash or error could previously leave the db claiming a
  half-removed package. Removal failures now abort the command instead of
  being silently ignored.
- Local repository indexes are validated exactly like remote ones: an index
  entry's archive path may not contain `/`, `..` or start with a dot.
- Remote `.sig` downloads (index and archives) land in a `.part` file first:
  an interrupted transfer can no longer corrupt the cached signature, which
  would have made every later upgrade fail verification until removed by
  hand.
- `recipe::load_all` reports the actual duplicate package name in its error
  (it used to name the alphabetically-last recipe in the tree).
- Package database locking: writers (`install`, `remove`, `rollback`,
  `upgrade`) hold an exclusive `flock` on `var/lib/dpm/lock` for the whole
  command, readers (`query`, `files`, `owner`, `deps`, `deps-all`,
  `upgrade --dry-run`) a shared one. Concurrent runs wait (`DPM_LOCK_TIMEOUT`
  to give up); hooks run with `DPM_LOCK_HELD=1` so nested dpm calls don't
  deadlock. No new crate dependency (declares libc's `flock` directly).
- Build profiles are now used: `profiles/<arch>.toml` `cflags`/`cxxflags`/
  `ldflags` are exported as `CFLAGS`/`CXXFLAGS`/`LDFLAGS` to every build
  section, and its `jobs` is the default job count (`--jobs` still wins).
  New `--profiles <dir>` option; stage2/stage3 pass it explicitly. Note this
  changes the flags every bootstrap build gets (`-O2 -pipe`, no `-g`).
- `dpm build` streams build output live (stdout+stderr merged, in order) to
  the console and the per-section log instead of buffering until the end.
- `dpm build --check` runs the recipe's `check` section after `compile`
  (failure aborts); `--check-nonfatal` only warns. Default stays off.
- A recipe without `build.install` is rejected before anything is downloaded
  or compiled.
- `recipes/base/dpm` tracks the crate (0.6.1, GPL-3.0) and drops any stale
  `target/` copied in with the local source.

### Bootstrap
- stage2/stage3 pick the built archive with a glob instead of `grep -E "^$pkg-…"`
  — a package name containing regex metacharacters (e.g. a future `libstdc++`)
  would never have matched the pattern, aborting the bootstrap.
- install.sh: the generated fstab mounts `/run` as tmpfs (runtime state no
  longer persists on disk across boots) and rsync excludes the actual `$MNT`
  prefix, not only `/mnt` — a custom `MNT=` inside the live tree could
  previously be copied into itself.

### Scripts
- smoke-v05/v06 locate the repo relative to the script instead of hardcoding
  `/home/z/my-project/mydistro` (they failed on any other checkout).
- validate-install.sh asserts the new `$MNT` exclusion and the `/run` fstab
  row.

### GUI (recipes/gui, opt-in)
- New Wayland desktop stack: sway 1.10 on wlroots 0.18, foot, mesa (software +
  virgl), fonts and the supporting libraries, plus a `gui-session` meta package
  (seatd runit service, `start-sway`, group-setup hook). 33 recipes, hashes are
  placeholders until `scripts/fill-sha256.py` is run; not yet test-built.
- `stage2`/`stage3` skip `recipes/gui` unless `WITH_GUI=1`.
- `linux` recipe enables DRM (virtio-gpu, bochs, simpledrm), fbdev emulation and
  evdev/HID input (rel bump).
- New scripts: `check-recipes.py` (offline graph/consistency check) and
  `fill-sha256.py` (pin placeholder hashes).

## 0.6.1

Review fixes (security and bootstrap correctness).

### Security
- `archive::extract` rejects `..`/absolute paths, hard links and writes through
  symlinks (path traversal / symlink escape).
- Remote upgrades now download each archive's `.sig`; a signed index is
  required when a trust store is configured.
- The archive's `.PKGINFO` must match the index entry (name, version, rel) and
  the host architecture — an old signed archive can no longer be replayed as an
  "upgrade".
- Index carries signed `generated`/`expires` timestamps: an index older than one
  already seen is refused (rollback), an expired remote index is refused unless
  `--force` (freeze).
- `dpm keygen` creates the secret key with mode 0600 atomically; signature
  verification is `verify_strict`.
- `curl` restricted to http(s), redirects https-only, `--` before the URL.
- Service names are validated (no path separators / `..`).

### Package manager
- Hooks work: `.HOOKS` is written into archives (TOML); `post_install`,
  `pre_remove`, `post_remove` run on the live root, or in a chroot of `--root`
  when dpm runs as root and the target has a shell; otherwise they are skipped.
- `dpm remove` refuses when another installed package depends on the target
  (`--force` overrides).
- File placement is journaled and all-or-nothing: replaced files and files
  removed because they disappeared from the package are kept in `.dpm/bak-*`
  until the db entry is written; if any step (including `db.add`) fails, the
  previous state is restored. The staging dir is always cleaned up.

### Bootstrap
- `stage1.sh` copies `bootstrap/` into the chroot and refuses `/` as target.
- `stage2`/`stage3` pick the exact archive (`linux` vs `linux-headers`, `runit`
  vs `runit-services`).
- `install.sh`: correct `/etc/hosts` with `--hostname`, NVMe/mmcblk whole disks
  and partition names, hostname validation, `udevadm settle`, unmount on
  failure; now executable.
- New `bootstrap/umount-chroot.sh`.

### Tests
- New tests: traversal/symlink extraction, hooks round-trip, index/PKGINFO
  match, index freshness/expiry, reverse-dependency removal, placement rollback.
- `e2e` locates the binary via `CARGO_BIN_EXE_dpm`.
