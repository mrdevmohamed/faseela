#!/usr/bin/env bash
# test-final-root.sh — unit test of bootstrap/final-root.sh (two-root helpers)
# against a throwaway tree and a stub `nawa`; needs no root.
set -uo pipefail
REPO="${FASEELA_REPO:-$(cd "$(dirname "$0")/.." && pwd)}"
W="$(mktemp -d /tmp/final-root-test.XXXXXX)"; trap 'rm -rf "$W"' EXIT
PASS=0 FAIL=0
check(){ if eval "$2" >/dev/null 2>&1; then echo "PASS $1"; PASS=$((PASS+1)); else echo "FAIL $1"; FAIL=$((FAIL+1)); fi; }

B="$W/build"; F="$W/final"
mkdir -p "$B/var/lib/nawa/local"/{glibc,bash,nawa} "$B/build/out" "$F"
for p in glibc bash nawa; do : > "$B/build/out/$p-1.0-1.nawa.tar.zst"; done
mkdir -p "$B/build/out"; : > "$B/build/out/glibc-1.0-1.nawa.tar.zst"   # old name, must lose to newer
# stub nawa: `--root R install [flags] ARCHIVE` records the install in R's db
# (the archive is the last argument) and notes when --allow-unsigned was given
cat > "$W/nawa" <<'STUB'
#!/usr/bin/env bash
[[ $1 == --root && $3 == install ]] || exit 9
root=$2; shift 3
unsigned=0
for a in "$@"; do [[ $a == --allow-unsigned ]] && unsigned=1; done
archive="${*: -1}"
n=$(basename "$archive" | sed 's/-[0-9].*//')
mkdir -p "$root/var/lib/nawa/local/$n"; echo "$archive" >> "$root/.installed"
echo "$unsigned" >> "$root/.unsigned"
STUB
chmod +x "$W/nawa"

export FINAL_ROOT="$F" NAWA_BIN="$W/nawa" BUILD_ROOT="$B"
# shellcheck disable=SC1091
. "$REPO/bootstrap/final-root.sh"

check "enabled when FINAL_ROOT set"     "final_root_enabled"
printf 'glibc\nbash\nnawa\nnotbuilt\n' > "$W/order"
check "sync succeeds"                   "sync_final_root $W/order"
check "all built pkgs reached final"    "[[ -d $F/var/lib/nawa/local/glibc && -d $F/var/lib/nawa/local/bash && -d $F/var/lib/nawa/local/nawa ]]"
check "unbuilt pkg skipped"             "[[ ! -d $F/var/lib/nawa/local/notbuilt ]]"
# the archives are built here, hence unsigned, and the final root trusts
# dist/nawa.pub: without --allow-unsigned nawa refuses the install
check "install_final allows unsigned"   "! grep -qx 0 $F/.unsigned"
before=$(wc -l < "$F/.installed")
sync_final_root "$W/order" >/dev/null
check "second sync is a no-op"          "[[ \$(wc -l < $F/.installed) -eq $before ]]"
rm -rf "$F/var/lib/nawa/local/bash"; rm -f "$B/build/out/bash-"*
check "missing archive is an error"     "! sync_final_root $W/order"

# finalize: leak + missing-file detection
mkdir -p "$F/usr/bin" "$F/usr/lib"; : > "$F/usr/bin/bash"; : > "$F/usr/bin/nawa"; : > "$F/usr/lib/libc.so.6"
check "finalize ok on a clean root"     "finalize_final_root"
check "skeleton dirs created"           "[[ -d $F/proc && -d $F/dev && -d $F/sys && -d $F/run ]]"
check "/tmp is 1777"                    "[[ \$(stat -c %a $F/tmp) == 1777 ]]"

# finalize rebuilds the generated caches once, after every package is
# present (round-8 retest: post_install hooks run once at THEIR install
# time, so schemas/MIME types installed later are missing from the
# compiled caches). The build root has neither tool, so finalize runs the
# final root's own binaries via chroot.
mkdir -p "$W/bin"
cat > "$W/bin/chroot" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$CHROOT_CALLS"
STUB
chmod +x "$W/bin/chroot"
export CHROOT_CALLS="$W/chroot-calls" PATH="$W/bin:$PATH"
mkdir -p "$F/usr/share/glib-2.0/schemas" "$F/usr/share/mime"
: > "$F/usr/bin/glib-compile-schemas"; : > "$F/usr/bin/update-mime-database"
chmod +x "$F/usr/bin/glib-compile-schemas" "$F/usr/bin/update-mime-database"
: > "$W/chroot-calls"
check "finalize rebuilds the GSettings cache" "finalize_final_root && grep -qx \"$F /usr/bin/glib-compile-schemas /usr/share/glib-2.0/schemas\" $W/chroot-calls"
check "finalize rebuilds the MIME database" "grep -qx \"$F /usr/bin/update-mime-database /usr/share/mime\" $W/chroot-calls"
# D-Bus activation needs the setuid launch helper at root:messagebus 4750
# (live-proven 2026-12-07: helper was 0755 root:root, UPower activation
# failed, mate-power-manager segfaulted on a NULL proxy). The dbus-system
# recipe's post_install hook does this, but it does not survive into the
# final image — so finalize sets it here, once, after every package is
# present.
mkdir -p "$F/usr/libexec"; : > "$F/usr/libexec/dbus-daemon-launch-helper"
: > "$W/chroot-calls"
check "finalize fixes the dbus launch-helper mode" "finalize_final_root && grep -qx \"$F /usr/bin/chown root:messagebus /usr/libexec/dbus-daemon-launch-helper\" $W/chroot-calls && grep -qx \"$F /usr/bin/chmod 4750 /usr/libexec/dbus-daemon-launch-helper\" $W/chroot-calls"
# The messagebus group does not exist in the final root at build time — it
# is created at first boot by systemd-sysusers from the dbus package's
# sysusers.d fragment — so the chown above fails with "chown: invalid
# group: 'root:messagebus'" unless finalize creates the user/group first
# (live-proven 2026-12-08: ISO build log showed exactly that failure, the
# shipped helper stayed root:root 4750, every User=root D-Bus activation
# failed with Spawn.ExecFailed "Permission denied", KPMCore saw 0 devices
# and Calamares never reached Welcome). The sysusers call is limited to
# the dbus fragment and must run before the chown.
mkdir -p "$F/usr/lib/sysusers.d"; : > "$F/usr/lib/sysusers.d/dbus.conf"
: > "$F/usr/bin/systemd-sysusers"; chmod +x "$F/usr/bin/systemd-sysusers"
: > "$W/chroot-calls"
check "finalize creates messagebus before the dbus chown" "finalize_final_root && s=\$(grep -n 'systemd-sysusers /usr/lib/sysusers.d/dbus.conf' $W/chroot-calls | cut -d: -f1) && c=\$(grep -n 'chown root:messagebus' $W/chroot-calls | cut -d: -f1) && [[ -n \$s && -n \$c && \$s -lt \$c ]]"
rm -f "$F/usr/bin/systemd-sysusers" "$F/usr/lib/sysusers.d/dbus.conf"
: > "$W/chroot-calls"
check "finalize skips sysusers without the binary" "finalize_final_root && ! grep -q systemd-sysusers $W/chroot-calls && grep -qx \"$F /usr/bin/chown root:messagebus /usr/libexec/dbus-daemon-launch-helper\" $W/chroot-calls"
rm -f "$F/usr/libexec/dbus-daemon-launch-helper"
: > "$W/chroot-calls"
check "finalize skips a missing launch helper" "finalize_final_root && ! grep -q dbus-daemon-launch-helper $W/chroot-calls"
# pkexec must be setuid root (4755) or it exits 127 ("pkexec must be
# setuid root") — live-proven 2026-12-07: the "Install Faseela" desktop
# icon (`pkexec calamares`) could never launch the installer because the
# bit was lost on the way into the final image. Same bug class as the
# dbus launch-helper above.
: > "$F/usr/bin/pkexec"
: > "$W/chroot-calls"
check "finalize fixes the pkexec mode" "finalize_final_root && grep -qx \"$F /usr/bin/chmod 4755 /usr/bin/pkexec\" $W/chroot-calls"
rm -f "$F/usr/bin/pkexec"
: > "$W/chroot-calls"
check "finalize skips a missing pkexec" "finalize_final_root && ! grep -q 'bin/pkexec' $W/chroot-calls"
# unix_chkpwd must be setuid root (4755) or no user-run PAM client can
# authenticate — live-proven 2026-12-09: the MATE unlock dialog rejected
# the empty password until the bit was restored in the live guest.
mkdir -p "$F/usr/sbin"; : > "$F/usr/sbin/unix_chkpwd"
: > "$W/chroot-calls"
check "finalize fixes the unix_chkpwd mode" "finalize_final_root && grep -qx \"$F /usr/bin/chmod 4755 /usr/sbin/unix_chkpwd\" $W/chroot-calls"
rm -f "$F/usr/sbin/unix_chkpwd"
: > "$W/chroot-calls"
check "finalize skips a missing unix_chkpwd" "finalize_final_root && ! grep -q unix_chkpwd $W/chroot-calls"
# without the tools (or the dirs) finalize skips the rebuilds silently
rm -rf "$F/usr/share/glib-2.0/schemas" "$F/usr/share/mime" "$F/usr/bin/glib-compile-schemas" "$F/usr/bin/update-mime-database"
: > "$W/chroot-calls"
check "finalize skips missing cache tools" "finalize_final_root && [[ ! -s $W/chroot-calls ]]"

mkdir -p "$F/opt/seed"
check "finalize rejects a seed leak"    "! finalize_final_root"
rm -rf "$F/opt/seed"; rm -f "$F/usr/bin/bash"
check "finalize rejects missing bash"   "! finalize_final_root"

# recipe snapshot + trust key
DS="$W/distro"; mkdir -p "$DS/recipes/base/hello" "$DS/dist"
echo '# r' > "$DS/recipes/base/hello/recipe.toml"; echo deadbeef > "$DS/dist/nawa.pub"
mkdir -p "$F/usr/lib"; : > "$F/usr/bin/bash"
check "finalize installs the snapshot"  "DISTRO_SRC=$DS finalize_final_root"
check "recipes copied to the final root" "[[ -s $F/usr/share/nawa/recipes/base/hello/recipe.toml ]]"
check "snapshot rev recorded"           "grep -q '^snapshot-[0-9a-f]\{12\}\$' $F/var/lib/nawa/recipes.rev"
check "repository key trusted"          "[[ -s $F/etc/nawa/trusted-keys/nawa.pub ]]"
# the image upgrades from the schema-v5 repository it was built from
check "no repo configured without package-repo.sh" "[[ ! -e $F/etc/nawa/nawa.toml ]]"
mkdir -p "$DS/bootstrap"; cp "$(dirname "$0")/../bootstrap/package-repo.sh" "$DS/bootstrap/"
DISTRO_SRC=$DS finalize_final_root >/dev/null
check "default repo is the stable-v5 index" "grep -qx 'repo = \"https://github.com/mrdevmohamed/faseela-repo/releases/download/stable-v5\"' $F/etc/nawa/nawa.toml"
check "never the legacy stable endpoint"  "! grep -Eq 'download/stable(-v3)?\"' $F/etc/nawa/nawa.toml"
FLAVOR_REPO=https://mirror.example/v5 DISTRO_SRC=$DS finalize_final_root >/dev/null
check "the repo the flavor was built from wins" "grep -qx 'repo = \"https://mirror.example/v5\"' $F/etc/nawa/nawa.toml"
FLAVOR_REPO=/build/host/dir DISTRO_SRC=$DS finalize_final_root >/dev/null
check "a host directory is never written into the image" "! grep -q /build/host $F/etc/nawa/nawa.toml"
rm -rf "$DS/bootstrap"
rm -rf "$DS/dist"; rm -rf "$F/etc/nawa"
check "missing key warns, does not fail" "DISTRO_SRC=$DS finalize_final_root"
check "no key is trusted without dist/nawa.pub" "[[ ! -e $F/etc/nawa/trusted-keys/nawa.pub ]]"
echo '# changed' > "$DS/recipes/base/hello/recipe.toml"; r1=$(cat "$F/var/lib/nawa/recipes.rev")
DISTRO_SRC=$DS finalize_final_root >/dev/null 2>&1
check "snapshot rev follows the content" "[[ \$(cat $F/var/lib/nawa/recipes.rev) != $r1 ]]"

# legacy mode: everything is a no-op
FINAL_ROOT=""
check "disabled when FINAL_ROOT empty"  "! final_root_enabled"
check "install_final no-op"             "install_final /nonexistent"
check "sync no-op"                      "sync_final_root /nonexistent"
check "finalize no-op"                  "finalize_final_root"

# verify_final_root_no_seed_refs: the stage-3 self-hosting proof that scans a
# root's ELFs for interpreter/NEEDED/RPATH references into the deleted /opt/*
# seed dirs. Fixtures: a clean binary, one poisoned with DT_RUNPATH=/opt/seed,
# one whose interpreter points at /opt/cargo — plus non-ELFs that must not be
# flagged. Compiled here on purpose: readelf must parse REAL ELF metadata.
SR="$W/seedref"; mkdir -p "$SR/usr/bin" "$SR/usr/lib"
printf '#!/bin/sh\necho not-an-elf\n' > "$SR/usr/bin/a-script"
printf 'plain data, not an elf\n' > "$SR/usr/bin/notes.txt"
printf 'int main(void){return 0;}\n' > "$W/t.c"
gcc -o "$SR/usr/bin/clean" "$W/t.c" 2>/dev/null || echo "WARN: gcc unavailable — seedref checks degraded"
if [[ -x $SR/usr/bin/clean ]]; then
    gcc -Wl,-rpath,/opt/seed/lib -o "$SR/usr/bin/poisoned-rpath" "$W/t.c"
    gcc -Wl,--dynamic-linker=/opt/cargo/lib/ld.so -o "$SR/usr/bin/poisoned-interp" "$W/t.c"
    mkdir -p "$SR/cleanonly/usr/bin"
    cp "$SR/usr/bin/clean" "$SR/usr/bin/a-script" "$SR/cleanonly/usr/bin/"
    check "clean tree (script ignored) passes"  "verify_final_root_no_seed_refs $SR/cleanonly"
    # Go's debug/elf testdata contains genuine ELF fixtures. This one points
    # at a deliberately absent seed path but is data for tests, not a runtime
    # executable, so it must not invalidate a shipped root.
    mkdir -p "$SR/cleanonly/usr/lib/go/src/debug/elf/testdata"
    cp "$SR/usr/bin/poisoned-rpath" "$SR/cleanonly/usr/lib/go/src/debug/elf/testdata/libfixture.so_"
    check "ELF testdata fixture is ignored by seed scan" "verify_final_root_no_seed_refs $SR/cleanonly"
    out=$(verify_final_root_no_seed_refs "$SR" 2>&1); rc=$?
    check "poisoned tree fails the scan"        "[[ $rc -ne 0 ]]"
    check "rpath poison is named"               "printf '%s' \"\$out\" | grep -q poisoned-rpath"
    check "interpreter poison is named"         "printf '%s' \"\$out\" | grep -q poisoned-interp"
    check "the /opt path is shown"              "printf '%s' \"\$out\" | grep -q '/opt/seed/lib'"
    check "clean binary not accused"            "! printf '%s' \"\$out\" | grep -q 'bin/clean references'"
    out=$(READELF_BIN=/nonexistent-readelf verify_final_root_no_seed_refs "$SR/cleanonly" 2>&1) || true
    check "missing readelf warns, does not fail" "printf '%s' \"\$out\" | grep -q 'cannot scan'"
fi

# verify_final_root_needed_resolved: DT_NEEDED sonames must exist inside the
# root (the `ar: libfl.so.2: cannot open shared object file` class of bug).
if command -v gcc >/dev/null 2>&1; then
    NR="$W/needed"; mkdir -p "$NR/ok/usr/bin" "$NR/ok/usr/lib" "$NR/bad/usr/bin" "$NR/bad/usr/lib"
    printf 'int fl_yywrap(void){return 1;}\n' > "$W/fl.c"
    printf 'int fl_yywrap(void);\nint main(void){return fl_yywrap()-1;}\n' > "$W/m.c"
    gcc -shared -Wl,-soname,libfl.so.2 -o "$W/libfl.so.2.0.0" "$W/fl.c"
    gcc -o "$NR/ok/usr/bin/tool" "$W/m.c" "$W/libfl.so.2.0.0" -Wl,-rpath,'$ORIGIN/../lib'
    cp "$NR/ok/usr/bin/tool" "$NR/bad/usr/bin/tool"
    cp "$W/libfl.so.2.0.0" "$NR/ok/usr/lib/"; ln -s libfl.so.2.0.0 "$NR/ok/usr/lib/libfl.so.2"
    : > "$NR/ok/usr/lib/libc.so.6"; : > "$NR/bad/usr/lib/libc.so.6"
    # libc/ld.so come from the real glibc; give both roots the sonames the fixture needs
    for r in ok bad; do for l in $(readelf -d "$NR/$r/usr/bin/tool" | sed -n 's/.*Shared library: \[\(.*\)\]/\1/p' | grep -v '^libfl'); do : > "$NR/$r/usr/lib/$l"; done; done
    check "NEEDED present in root passes"       "verify_final_root_needed_resolved $NR/ok"
    out=$(verify_final_root_needed_resolved "$NR/bad" 2>&1); rc=$?
    check "missing libfl.so.2 fails the scan"   "[[ $rc -ne 0 ]]"
    check "offender and soname are named"       "printf '%s' \"\$out\" | grep -q 'usr/bin/tool needs libfl.so.2'"
    # A real ELF under Go's testdata/ is a fixture, not part of the runtime
    # dependency closure. The same missing DT_NEEDED outside testdata still
    # fails above, proving the exception is path-scoped.
    mkdir -p "$NR/testdata/usr/lib/go/src/debug/elf/testdata"
    cp "$NR/bad/usr/bin/tool" "$NR/testdata/usr/lib/go/src/debug/elf/testdata/libtiffxx.so_"
    : > "$NR/testdata/usr/lib/libc.so.6"
    for l in $(readelf -d "$NR/bad/usr/bin/tool" | sed -n 's/.*Shared library: \[\(.*\)\]/\1/p' | grep -v '^libfl'); do
        : > "$NR/testdata/usr/lib/$l"
    done
    check "ELF testdata fixture is ignored by NEEDED scan" "verify_final_root_needed_resolved $NR/testdata"
    # firmware blobs (Qualcomm .mbn = Hexagon ELF, NEEDED CORE_USER.so) are not host binaries
    mkdir -p "$NR/fw/usr/lib/firmware/ath10k"; cp "$NR/bad/usr/bin/tool" "$NR/fw/usr/lib/firmware/ath10k/wlanmdsp.mbn"
    : > "$NR/fw/usr/lib/libc.so.6"
    for l in $(readelf -d "$NR/bad/usr/bin/tool" | sed -n 's/.*Shared library: \[\(.*\)\]/\1/p'); do : > "$NR/fw/usr/lib/$l"; done
    rm -f "$NR/fw/usr/lib/libfl.so.2"
    check "ELF under usr/lib/firmware is ignored" "verify_final_root_needed_resolved $NR/fw"
    out=$(READELF_BIN=/nonexistent-readelf verify_final_root_needed_resolved "$NR/bad" 2>&1) || true
    check "missing readelf warns, does not fail" "printf '%s' \"\$out\" | grep -q 'cannot check'"
fi

echo; echo "  PASS: $PASS   FAIL: $FAIL"; [[ $FAIL -eq 0 ]]
