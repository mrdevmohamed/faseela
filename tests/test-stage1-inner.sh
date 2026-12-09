#!/usr/bin/env bash
# tests/test-stage1-inner.sh — stage1-inner.sh [1/3] essential-dirs step
# against a throwaway tree that mimics the rootfs seed: needs no root, no
# chroot, no real toolchain (the [2/3] compilers are stubs).
#
# Regression: release build-20261209-0426-r219 ships /var/lock (and /var/run)
# as a symlink to /run/lock (resp. /run), while /run is tmpfs-populated at
# boot so the target is absent from the packed rootfs. mkdir -p fails on a
# dangling symlink ("File exists"), so the core job died in stage1 with
#   mkdir: cannot create directory '/var/lock': File exists
# The step must create the link target first. The r143 seed shipped both as
# real directories, which is why this only broke once the seed changed.
set -uo pipefail
REPO="${FASEELA_REPO:-$(cd "$(dirname "$0")/.." && pwd)}"
W="$(mktemp -d /tmp/stage1-inner-test.XXXXXX)"; trap 'rm -rf "$W"' EXIT
PASS=0 FAIL=0
check(){ if eval "$2" >/dev/null 2>&1; then echo "PASS $1"; PASS=$((PASS+1)); else echo "FAIL $1"; FAIL=$((FAIL+1)); fi; }

# --- fake root mimicking the r219 seed --------------------------------------
F="$W/root"
mkdir -p "$F/run" "$F/var" "$F/etc" "$F/usr/bin" "$F/usr/lib"
ln -s ../run/lock "$F/var/lock"   # dangling: target absent from the seed
ln -s ../run "$F/var/run"         # resolves: /run exists
# the rest of the essential dirs are created by the step itself

# --- stub toolchain for the [2/3] seed check --------------------------------
# Only command -v is used for most tools; the three compilers must produce a
# runnable binary printing the token the script expects.
BIN="$W/bin"; mkdir -p "$BIN"
# NOTE: bash/sh/env are NOT stubbed — the host provides them, and a stub
# bash would be self-recursive (its #!/usr/bin/env bash shebang resolves
# to itself once the stub dir is on PATH).
for t in make gcc g++ cc c++ ld as ar ldconfig grep sed gawk awk \
         tar gzip xz zstd bzip2 patch m4 bison find diff file pkg-config \
         python3 perl curl install sha256sum; do
    printf '#!/usr/bin/env bash\nexit 0\n' > "$BIN/$t"
done
# cc: `cc -O2 -pthread t.c -o tc` then ./tc must print "c-ok"
cat > "$BIN/cc" <<'STUB'
#!/usr/bin/env bash
while [[ $# -gt 0 ]]; do [[ $1 == -o ]] && { shift; printf '#!/bin/sh\necho c-ok\n' > "$1"; chmod +x "$1"; exit 0; }; shift; done
exit 0
STUB
# g++: `g++ -O2 -pthread t.cc -o tcc` then ./tcc must print "cxx-ok 7"
sed 's/c-ok/cxx-ok 7/' "$BIN/cc" > "$BIN/g++"
# rustc: `rustc -O t.rs -o trs` then ./trs must print "rust-ok"
sed 's/c-ok/rust-ok/' "$BIN/cc" > "$BIN/rustc"
# cargo is only checked with command -v
printf '#!/usr/bin/env bash\nexit 0\n' > "$BIN/cargo"
# ldd is used for real (prints the host glibc version); keep the host one.
chmod +x "$BIN"/*

# --- run the real script against the fake root ------------------------------
# Resolve bash BEFORE putting the stub dir on PATH, so the interpreter is
# always the real one.
BASH_BIN="$(command -v bash)"
out=$(PATH="$BIN:$PATH" LFS="$F" "$BASH_BIN" "$REPO/bootstrap/stage1-inner.sh" 2>&1)
rc=$?
echo "$out" | grep -E '^\s*== \[|SEED CHECK|File exists' | sed 's/^/  | /'

check "stage1-inner exits 0 on the r219-style seed" "[[ $rc -eq 0 ]]"
check "[1/3] reached [3/3] (seed toolchain verified)" \
    "printf '%s' \"\$out\" | grep -q 'stage1-inner: seed toolchain verified'"
check "var/lock resolves to a directory" "[[ -d $F/var/lock ]]"
check "run/lock was created through the link" "[[ -d $F/run/lock ]]"
check "var/lock is still the seed's symlink" "[[ -L $F/var/lock ]]"
check "var/run still resolves to /run" "[[ -d $F/var/run ]]"
check "all essential dirs exist" \
    "(for d in boot dev etc home media mnt opt proc root run srv sys tmp var/log var/spool var/cache var/lib var/local var/lock var/mail var/opt var/run usr/bin usr/include usr/lib usr/sbin usr/share usr/src; do [[ -d $F/\$d ]] || exit 1; done)"
check "no 'File exists' error in the output" "! printf '%s' \"\$out\" | grep -q 'File exists'"

echo; echo "  PASS: $PASS   FAIL: $FAIL"; [[ $FAIL -eq 0 ]]
