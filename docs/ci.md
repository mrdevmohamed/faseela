# CI / CD workflows

| workflow | when | what |
|---|---|---|
| `ci.yml` | push, PR, weekly | script checks against the fetched recipes (nawa's own tests run in the nawa repository, recipe validation in faseela-repo); ends with a pass/fail report |
| `release.yml` | tag `v*`, manual | whole distribution -> ISOs + rootfs tarballs (+ container image, GitHub Release); always ends with the run report |
| `gui-test.yml` | after every successful ISO build, manual | boots each ISO in QEMU and checks the graphical session (see below) |
| `install-test.yml` | after every successful ISO build, manual | installs the live MATE ISO onto a virtual disk with Calamares, reboots from the disk, verifies the installed desktop (see below) |

`packages.yml` (build packages, publish them) lives in
[faseela-repo](https://github.com/mrdevmohamed/faseela-repo), see the end of this file.

## The run report

Both workflows end with a report, on the run's summary page and as an artifact:

* **verdict** — ✅ succeeded / ❌ failed / 🚫 cancelled (from the results of every job; skipped jobs are fine);
* **jobs** — each one with result and time, matrix jobs included;
* **where it failed** — the failing step of each failed job, linked to its log;
* **failure details** — for the long jobs, the stage that died, the `ERROR`/`FAILED` lines just before it and the
  last 30 log lines, so the cause is on the page instead of in a 60 MB log;
* **artifacts** — name and size; **facts** — recipes commit, seed, isolation, outputs.

How it is made: `core`, the matrix `build` jobs and `boot-test` write a small excerpt (`scripts/ci-report.py excerpt`)
into their own summary and upload it as `report-*` on failure; the last job `run report` (`needs` everything,
`if: always()`) downloads those and builds the page with `scripts/ci-report.py report` from the GitHub API
(`actions: read`) and `toJSON(needs)`. It is uploaded as the `run-report` artifact (30 days). `ci.yml` does the same
in its `CI passed` job when it runs on its own; inside `release.yml` the release's report covers it.
Tested by `tests/test-ci-report.sh`.

## release.yml

```
recipes ─ ci ─ plan (read flavors.toml) ─ core ─┬─ build[each selected flavor] ─┐
                                               └─ ISO-only boot-test (QEMU) ────┴─ release (tags)
                                                         rootfs-min ─ image → ghcr.io
```

* `recipes` fixes the faseela-repo commit once for the whole run (`recipes_ref`
  input, default: its default branch); every job fetches exactly that commit with
  `bootstrap/fetch-recipes.sh`, and the release notes name it. To rebuild a
  release from the same recipes, run the workflow with that commit as
  `recipes_ref`.
* `core` is the only long job and builds only the **bootstrap flavor**
  (`flavors.toml`: base-devel, nawa, curl, ca-certificates and what builds them).
  Its result (`core-target`, a three-day workflow artifact) is what the matrix
  jobs start from; they never compile anything.
* Every matrix leg runs `bootstrap/mkflavor.sh`: the flavor's packages are
  **installed from the package repository** (faseela-repo, `packages.yml`) into an
  empty root `sysroot-<flavor>`, which `mkiso.sh` / `mkrootfs.sh` then pack.
  `iso-sway` is `iso-nogui` plus `@gui`; `rootfs-min` is base-devel + nawa + git, curl,
  ca-certificates (no kernel, no rust, no GUI). A package the repository lacks stops
  the leg with the list; `plan` warns about it up front
  (`scripts/check-flavor-packages.py`). Fix: run faseela-repo's *Build packages*
  with `flavor:<name>`. Inputs: `pkg_repo`, `flavor_from` (`auto` compiles what is missing).
* **Releases without a tag.** A `v*` tag releases as before. A manual run with `release`
  ticked publishes a GitHub Release too, named `release_tag` (or `build-<date>-r<run>`;
  an existing name is refused). A failed `build` or `boot-test` blocks it, a skipped one
  (`outputs=core`) does not. The release notes list only what the run produced.
* **First setup (no release, no packages yet):** run *Build ISO (CD)* with `outputs=core`
  and `release` → a release holding the seed rootfs; run faseela-repo's *Build packages*
  with `rootfs=seed` and the desired `flavor:<name>` targets (for example
  `flavor:iso-nogui flavor:iso-sway flavor:iso-xfce flavor:rootfs-min`); then run
  *Build ISO (CD)* with `outputs=all` and `release`.
* `verify_reproducible` (dispatch only) rebuilds the core once more and compares
  stage 3 with stage 4 (`bootstrap/verify-reproducible.sh`), report only.
* `boot-test` boots each ISO in QEMU through grub (KVM when the runner has it)
  and waits for `login:` on the serial console (`scripts/qemu-boot-test.sh`).
  The live grub entries pass `console=ttyS0,115200 console=tty0` and systemd's
  getty generator starts a getty on ttyS0 only when that argument is present, so real
  hardware behaves as before. On failure the serial log and a VGA screenshot
  are uploaded as `qemu-boot-<variant>`. Remove `boot-test` from the `needs`
  of the `release` job if you do not want it to gate releases.
* `GUI test (QEMU)` (`.github/workflows/gui-test.yml`) is the GUI half of
  `boot-test`: it boots each ISO in QEMU and checks the graphical session
  the way the local round-12 retest did — greeter paints, login works,
  desktop paints, Faseela-Dark/Papirus-Dark theme, audio stack answers,
  file manager / terminal / browser open — plus the known per-flavor
  issues (Cinnamon shell symbol error, XFCE missing browser and
  screensaver blank, MATE Marco theme, Cosmic lock trap, Sway
  portal-wlr and terminal text rendering). One job per flavor, all six
  in parallel (`scripts/qemu-gui-test.py`, pure stdlib + tesseract for
  the terminal-text OCR check). It runs automatically when Build ISO
  (CD) finishes successfully on master, or on dispatch with an ISO
  build run id (`iso_run_id`, empty = latest successful run) and an
  optional flavor subset (`flavors`). The `plan` job tests only the
  flavors whose `out-<variant>` artifact exists in that ISO build run (a
  partial or `outputs=iso-xfce` run is fine: the rest are listed as
  skipped); a flavor you name in `flavors` that the run does not hold
  fails the plan with that name instead of testing less. The login check
  asks logind for a `live` session on seat0 (a `pgrep -f` fallback covers
  a session logind lacks); both `pgrep -f` probes bracket their first
  character (`[c]innamon-session-binary`) so they can never match the
  probe's own command line. The `firefox opens a window` check judges
  by the live X server, not screendumps: a guest probe (`xprobe.py`,
  python3 + ctypes + libX11) walks the whole X tree recursively and
  samples the Firefox window's pixels — the walk must be recursive
  because xfwm4/marco/muffin reparent a mapped window into a frame,
  so a root-children-only probe reported "no mapped Firefox toplevel"
  on all three X11 flavors of run 47751828821 while the windows were
  mapped, painted and frozen (retest-13 live runs). A second check
  reports whether the pixels change after Ctrl+T — a mapped window
  whose pixels do not change is frozen, not open (a frozen Firefox
  paints once and never responds; screendumps go stale/black, so
  pixels alone cannot tell). Two input blockers sit between "mapped"
  and "responds", both proven live in the Firefox deep-dive
  (retest-13-firefox, ISO 47746164748): the desktop screensaver
  grabs the keyboard after minutes idle, so the driver disables it
  at session start (idle-activation-enabled AND lock-enabled, MATE
  and Cinnamon; XFCE is untouched — its saver is off by default per
  PR #307 and its idle test exercises it) and deactivates any
  already-running saver before launching Firefox; and Firefox's
  first-run "Welcome to Firefox" modal eats all input until
  dismissed, so the check sends Enter (the modal's default Continue
  button) once the window maps, before Ctrl+T. Guest RAM is floored
  at 1280 MiB (at 768 MiB Firefox thrashes on squashfs page faults
  and its startup never completes; at 1280 MiB it maps in ~4.5 min
  and startup completes). The session-process check polls until
  every process is alive (xfdesktop spawns ~64 s after session start
  under TCG, so a single sample 1 s after "desktop paints" called it
  missing on a healthy session). A failed check prints the profile
  listing, a MOZ_LOG headless run, a strace trace when strace exists,
  and the sandbox/userns state into `firefox-diagnostics.txt`; its
  processes section uses `ps -C firefox-bin` (the main process comm
  is `firefox-bin`, so `ps -C firefox` never matched). The Sway portal-wlr check reads the
  binary at its real path `/usr/libexec/xdg-desktop-portal-wlr`
  (meson installs it there, not in PATH) and the swaymsg check matches
  the output name `Virtual-1` in `swaymsg -t get_outputs` — which
  prints human-readable output by default, not JSON, so the PR #81
  JSON match was a false negative on run 47739347985 (the portal-wlr
  check was a false negative on run 47731732557 for the PATH reason).
  Whenever a flavor has failed systemd units, the
  driver also captures each unit's `systemctl status` and journal
  into `systemd-diagnostics.txt` (run 47731732557's Cosmic failure on
  `systemd-vconsole-setup.service` had no reason recorded anywhere).
  A `network_check` asserts the intended network stack per flavor: on
  desktop flavors NetworkManager must be active and enabled and
  systemd-networkd inactive *and disabled* (its `is-enabled` state is
  read too, so the next failure says enabled-vs-active instead of only
  active-vs-inactive), on nogui systemd-networkd must be active
  (its DHCP path) — a dead NetworkManager used to pass silently
  because `systemctl --failed` only lists units in a *failed* state
  (Jana, live QEMU 2026-12-07: NetworkManager down while the
  internet worked; the round-14 retest went 13/14 with NM broken).
  Root cause of that failure, live-proved on the pr327 MATE ISO: the
  preset disabled only the networkd service, never its four socket
  units, so resolved's varlink-hook query socket-activated networkd at
  boot and NM + networkd killed each other through NM's Conflicts=
  (fixed in the recipe by preset-disabling the sockets, faseela-repo
  PR #328).
  It does NOT gate releases — each
  flavor writes `verdict.md` + screendumps as `gui-test-<variant>`,
  and the report job aggregates them into one table.
* `install-test.yml` automates the manual Calamares install test
  (`~/iso-test-calamares-install/FINDINGS.md`, 2026-12-07): the driver
  `scripts/qemu-install-test.py` (pure stdlib + tesseract, reusing
  `scripts/qemu-gui-test.py`'s `VM`) boots the live MATE ISO with a
  thin 12G qcow2 attached, logs into the live desktop, launches
  Calamares from the live session (`doas env ... calamares -d` — the
  desktop icon's `pkexec` path is covered by a setuid check instead,
  since driving polkit interactively is not automatable), walks the
  wizard (Alt+N / Alt+I mnemonics; the "Erase disk" radio is the one
  XTEST click), creates user `test` / password `test`, waits for the
  install to finish, then stops the live VM, boots the disk alone
  (virtio-blk, BIOS) and verifies the installed system: LightDM
  greeter paints, login as `test`, MATE desktop paints, session
  processes, audio, theme, 0 failed units, NetworkManager,
  mate-power-manager alive past 2 min, live user removed,
  `/boot` holds kernel + initramfs + grub.cfg. The wizard page is
  read from the sidebar's gold highlight (#EBC156 on lapis #0F196C),
  trusted only when two screendumps 5 s apart agree: the driver
  scans the sidebar band for the gold bar and reads the row grid
  off the frame's own white label rows (measured fractions only as
  a fallback), with the window rect in root coordinates — xwin.py
  translates via XTranslateCoordinates, because XGetWindowAttributes
  reports the reparented client at its offset inside the marco
  frame, which put the old single-column sample on the desktop and
  made the first automated run report "sidebar never showed
  Welcome" while the screenshot proved Welcome was reached (run
  47960479838). The click targets are read off the live frame the
  same way: the driver locates the "Erase disk" radio ring and the
  Users name field in the Partitions / Users screenshots (measured
  fractions only as fallbacks), because the wizard pages reflow
  with the window height — fractions calibrated on the manual
  test's 1024x570 window clicked empty space on the CI window and
  run 47971447884 registered no partitioning choice. The "After:"
  plan is read off the live frame the same way — a long red bar in
  the lower content area, not an OCR substring: tesseract never
  returned the rendered "After:" on run 47985126246 although the
  bar was visible, the radio was clicked, and the log recorded the
  Erase choice. The Summary check keeps its OCR read of the page
  but falls back to the Calamares log (InstallChoice Config::Erase)
  when OCR does not show it. Alt+I on the Summary page opens a
  "Continue with Installation?" confirmation dialog and the sidebar
  stays on Summary while it is up, so the driver confirms the
  dialog first (Install Now is the focused default, so Enter
  confirms it) and only then waits for the Install page — the old
  order waited for the Install highlight first and timed out after
  180 s on run 47996620026, never reaching the confirm. The dialog
  is detected off the live frame (its dark title bar in the upper
  content area), not by OCR, and a Calamares without the dialog
  falls through to the Install wait directly. Install failures
  fail fast on Calamares' own log lines (F6 unpackfs `do_count`,
  P1 "no kernel in /boot", F7 rsync). v1 scope is MATE only, BIOS
  only, report-only (never gates a release); the installed keyboard
  layout is recorded, not gated (F8: US-only until faseela-repo
  PR #326 lands — merged 2026-12-08, so gating can follow). Expected runtime 60-75 min
  (driver deadline ~150 min, job timeout 240 min); disk usage ≈
  6.5 GB (ISO ~1.1 GB + thin disk ~5 GB + screendumps ~0.1 GB) on a
  runner with ~14 GB free, after a free-disk step. Each flavor
  writes `verdict.md` + `checks.json` + screendumps as
  `install-test-<variant>` (14 days), and the report job aggregates
  them into one table. Tested by
  `tests/test-qemu-install-test.py` (wizard sidebar sampling, failure
  regexes against recorded log lines, wizard walk, plan matrix).
* The core job always publishes `faseela-x86_64-rootfs.tar.zst`, the **seed**
  of the next self-hosting build; its name is fixed because
  `scripts/fetch-rootfs-seed.sh` looks for it. Selected `rootfs-*` flavors create
  additional rootfs archives. The `rootfs-min` flavor keeps the established
  `faseela-x86_64-rootfs-min.tar.zst` name and is also pushed as
  `ghcr.io/<owner>/faseela-build`.
* Manual runs: `outputs` is a text input, not a fixed dropdown:
  * `all` discovers every `iso-*` and `rootfs-*` flavor in the pinned `flavors.toml`.
  * `core` builds only the bootstrap seed.
  * One or more exact names (space- or comma-separated), such as `iso-xfce` or
    `iso-xfce iso-sway`, build only those flavors. Any selected `iso-*` flavor is
    automatically packaged as an ISO and added to the QEMU boot-test matrix;
    other explicitly selected flavors are packed as rootfs archives.
  Adding an `iso-*` or `rootfs-*` entry to `flavors.toml` automatically includes
  it in `outputs=all`; no edit to this workflow is needed. GitHub Actions does not
  support choice inputs populated dynamically from a repository file, so the
  input accepts names as text.
  Dispatch runs save the build target to the Actions cache and `resume`
  continues from it after a timeout.

## packages.yml (in faseela-repo)

It lives next to the recipes it builds and publishes to that repository's own
releases (`stable`), with the workflow's `GITHUB_TOKEN`: no token or
`PKG_REPO` variable. Its one secret is `NAWA_SIGN_KEY_B64`
(`base64 -w0 nawa.sec` from `nawa keygen`); `PKG_TAG`, `DISTRO_REPO` and
`DISTRO_REF` are optional variables.

It still depends on THIS repository for

* the build environment: the newest release's rootfs
  (`faseela-x86_64-rootfs[-min].tar.zst`);
* the shared tooling, checked out from `DISTRO_REF` (default `master`):
  `bootstrap/` (`enter-root.sh`, `sync-repo.sh`, `build-packages-inner.sh`, ...),
  `profiles/` and `scripts/fetch-rootfs-seed.sh`. A change to those files takes
  effect there on its next run.

Clients: `nawa upgrade --repo https://github.com/mrdevmohamed/faseela-repo/releases/download/stable`
(after `nawa trust nawa.pub`).

Limits to know: a release asset is at most 2 GiB (ISOs: xz, and `profiles/skip-packages.txt` keeps the full firmware out of the system; the seed rootfs drops kernel/firmware/docs) and a release holds at most
1000 assets; reverse dependencies of a changed package are not rebuilt
automatically; packages that need rust must be built with `rootfs=seed`.
