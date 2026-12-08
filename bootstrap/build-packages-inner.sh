#!/usr/bin/env bash
# bootstrap/build-packages-inner.sh — runs INSIDE a rootfs (invoked by
# faseela-repo's .github/workflows/packages.yml via enter-root.sh): build the packages named
# in $PKGS with nawa and leave the archives in $BUILD/out.
#
# Differences from "just loop over the names":
#   * packages are built in DEPENDENCY order (nawa deps-all), whatever order
#     $PKGS lists them in, so a whole-tree build works;
#   * an archive that is already in $BUILD/out (the workflow pre-loads
#     everything already PUBLISHED there) is never rebuilt: its package is
#     up to date. A recipe bump (version/rel) changes the id, so it rebuilds;
#   * a published archive that a package needs is INSTALLED from the archive
#     instead of being compiled again;
#   * one failing package does not stop the run (KEEP_GOING=1): packages that
#     depend on it are skipped, everything else is still built and published;
#   * BUDGET_MIN: after that many minutes no NEW package is started, so the
#     workflow still has time to publish before the runner's 6 h limit. The
#     next run continues where this one stopped (published = done);
#   * a package's work tree ($BUILD/<id>/{src,pkg}) is deleted as soon as a
#     build succeeded. nawa only wipes a tree when it builds THAT package
#     again, never afterwards, and a Rust package leaves several GB of
#     cargo target/ behind: ~20 COSMIC components filled the runner's disk
#     ("No space left on device") hours into a run. The trees of FAILED
#     builds stay, because the workflow collects their *.log files.
#
# Env:  PKGS         space-separated recipe names (required)
#       ISOLATION    none|env|sandbox|closure          (default sandbox)
#       NAWA_JOBS     parallel jobs per build           (default 4)
#       BUDGET_MIN   stop starting packages after N min (default 0 = no limit)
#       KEEP_GOING   1 = continue after a failure       (default 1)
#       KEEP_WORK    1 = keep every package's work tree (default 0: see below)
#       REPO BUILD NAWA_BIN   overridable for tests (/faseela, /build, /usr/bin/nawa)
#
# Writes $BUILD/report.txt (human readable) and $BUILD/status (KEY=value:
# BUILT FAILED SKIPPED UPTODATE INCOMPLETE). Exit 1 if anything failed.
set -euo pipefail

export PATH=/usr/bin:/bin:/usr/sbin:/sbin
REPO="${REPO:-/faseela}"
BUILD="${BUILD:-/build}"
NAWA_BIN="${NAWA_BIN:-/usr/bin/nawa}"
: "${PKGS:?PKGS is empty}"
ISOLATION="${ISOLATION:-sandbox}"
BUDGET_MIN="${BUDGET_MIN:-0}"
KEEP_GOING="${KEEP_GOING:-1}"
OUT="$BUILD/out"

nawa() {
    "$NAWA_BIN" --recipes "$REPO/recipes" --profiles "$REPO/profiles" \
        --builddir "$BUILD" --jobs "${NAWA_JOBS:-4}" "$@"
}

# <name>-<version>-<rel> of a recipe = the stem of its archive (Recipe::id).
rid() {
    local f
    f="$(ls "$REPO"/recipes/*/"$1"/recipe.toml 2>/dev/null | head -n1)" || true
    [[ -n $f ]] || return 1
    awk -v n="$1" '
        /^\[/ { insec = ($0 ~ /^\[package\][ \t]*$/); next }
        insec {
            line = $0; sub(/[ \t]*#.*$/, "", line)
            if (line ~ /^[ \t]*(version|rel)[ \t]*=/) {
                key = line; sub(/[ \t]*=.*/, "", key); gsub(/[ \t]/, "", key)
                val = line; sub(/^[^=]*=[ \t]*/, "", val); gsub(/["\t ]/, "", val)
                v[key] = val
            }
        }
        END { if (v["version"] == "") exit 1
              print n "-" v["version"] "-" (v["rel"] == "" ? 1 : v["rel"]) }' "$f"
}

# name of the recipe whose id is $1 (reverse of rid); prints nothing if none.
# The id is "name-version-rel", so the name is a prefix of it: only recipe
# dirs that are a prefix can match, and rid() verifies the full id.
name_of_id() {
    local want="$1" d n
    for d in "$REPO"/recipes/*/*/; do
        n="${d%/}"; n="${n##*/}"
        case "$want" in
            "$n"-*) [[ $(rid "$n" 2>/dev/null) == "$want" ]] && { echo "$n"; return 0; } ;;
        esac
    done
    return 1
}

# Install the published archive of <id> into the build root. When nawa refuses
# it because "installed packages do not satisfy runtime requirement X", X is
# usually a package the build root already has in an OLDER release (the seed
# rootfs predates the published repository, so `nawa deps` considers X
# installed and never lists it). Install X's published archive first, then
# retry. Without this the failure cascades: every dependent archive is
# "missing" and `nawa install --build` compiles the whole dependency tree
# from source although all of it is already published.
declare -A req_tried=()
install_published() {      # <id> [depth]
    local id="$1" depth="${2:-0}" out req rq
    (( depth > 0 )) || req_tried=()
    if out="$(nawa install --yes --allow-unsigned "$OUT/$id.nawa.tar.zst" 2>&1)"; then
        [[ -z $out ]] || printf '%s\n' "$out"
        return 0
    fi
    [[ -z $out ]] || printf '%s\n' "$out"
    (( depth < 4 )) || return 1
    local fixed=0
    while IFS= read -r req; do
        [[ -n $req && -z ${req_tried[$req]:-} ]] || continue
        req_tried[$req]=1
        rq="$(rid "$req")" || continue
        [[ -f $OUT/$rq.nawa.tar.zst ]] || continue
        echo "-- $id needs $req: installing the published archive $rq first"
        install_published "$rq" $((depth + 1)) && fixed=1
    done < <(grep -oE 'runtime requirement [A-Za-z0-9][A-Za-z0-9._+-]*' <<< "$out" | awk '{print $3}')
    (( fixed )) || return 1
    nawa install --yes --allow-unsigned "$OUT/$id.nawa.tar.zst"
}

mkdir -p "$OUT"
START=$SECONDS
: > "$BUILD/report.txt"
note() { echo "$*" | tee -a "$BUILD/report.txt"; }

# Work trees nawa left under $BUILD: <id>/ holding both src/ and pkg/ (out/,
# logs/, fetch/ ... have no such pair and are never touched).
declare -A keepwork=()     # trees of failed builds, kept for their logs
work_trees() {
    local d
    for d in "$BUILD"/*/; do
        d="${d%/}"
        [[ -d $d/src && -d $d/pkg ]] && echo "${d##*/}"
    done
}
prune_work() {             # after a success: free everything not kept
    [[ ${KEEP_WORK:-0} == 1 ]] && return 0
    local w
    while IFS= read -r w; do
        [[ -n ${keepwork[$w]:-} ]] && continue
        rm -rf -- "${BUILD:?}/$w" || echo "-- warning: could not remove $BUILD/$w" >&2
    done < <(work_trees)
}
keep_failed_work() {       # after a failure: what is there now stays
    local w
    while IFS= read -r w; do keepwork[$w]=1; done < <(work_trees)
}
disk_free() {
    local f
    f="$(df -h --output=avail "$BUILD" 2>/dev/null | tail -n1 | tr -d ' ')" || f=""
    echo "${f:-unknown}"
}

# ---- what to build, in dependency order ----------------------------------
ALL_ORDER="$(nawa deps-all --include-installed)"
for want in $PKGS; do
    grep -qxF -- "$want" <<< "$ALL_ORDER" || {
        echo "build-packages: no recipe named '$want'" >&2; exit 1; }
done
ORDER=""
while IFS= read -r p; do
    [[ -n $p ]] || continue
    case " $PKGS " in *" $p "*) ORDER+="$p " ;; esac
done <<< "$ALL_ORDER"
total=$(wc -w <<< "$ORDER")
echo "== build-packages: $total package(s), isolation=$ISOLATION, budget=${BUDGET_MIN} min"

declare -A failed=()     # id -> 1  (failed, or skipped because a dependency failed)
built=() failed_l=() skipped_l=() uptodate=() deferred=()
incomplete=0
i=0
for p in $ORDER; do
    i=$((i + 1))
    id="$(rid "$p")" || { note "FAILED   $p (cannot read its recipe)"; failed_l+=("$p"); failed[$p]=1; continue; }

    if [[ -f $OUT/$id.nawa.tar.zst ]]; then
        uptodate+=("$id")
        continue
    fi

    if (( BUDGET_MIN > 0 && (SECONDS - START) / 60 >= BUDGET_MIN )); then
        incomplete=1; deferred+=("$p")
        continue
    fi

    echo "::group::[$i/$total] $id (isolation=$ISOLATION)"
    # ---- dependencies: reuse published archives, compile only the rest ----
    # `nawa deps` lists what is NOT installed yet, dependencies first, the
    # package itself last: "  3. name-1.2-1 (build deps: a, b)".
    need=()
    mapfile -t need < <(nawa deps "$p" 2>/dev/null \
        | sed -E 's/^[[:space:]]*[0-9]+\.[[:space:]]+//; s/[[:space:]]+\(build deps:.*$//' || true)
    missing=() depfail=""
    for d in "${need[@]}"; do
        [[ -n $d && $d != "$id" ]] || continue
        if [[ -n ${failed[$d]:-} ]]; then depfail="$d"; break; fi
        if [[ -f $OUT/$d.nawa.tar.zst ]]; then
            echo "-- dependency $d: installing the published archive"
            install_published "$d" \
                || { echo "-- dependency $d: the published archive cannot be installed; it will be compiled"; missing+=("$d"); }
        else
            # LOUD on purpose: this used to fail silently, and a single
            # member here sends the target down `nawa install --build`,
            # which compiles the whole install closure from source (run
            # 48018739805: one missing base-devel member rebuilt 110
            # packages, LLVM included, although 109 of them were already
            # published). Grep the log for "NO archive in" to find it.
            echo "-- dependency $d: NO archive in $OUT ($d.nawa.tar.zst not found); it will be built from source"
            missing+=("$d")
        fi
    done

    if [[ -n $depfail ]]; then
        echo "-- skipped: dependency $depfail failed"
        echo "::endgroup::"
        note "SKIPPED  $id (dependency $depfail failed)"
        skipped_l+=("$id"); failed[$id]=1
        continue
    fi

    # A dependency with no published archive is usually a base-devel member
    # the shard download never fetched: the planner's closure does not seed
    # from base-devel, but `nawa deps` does, and the seed rootfs predates
    # its rel bumps (run 48018739805: base-devel, diffutils, file, gawk,
    # make, patch). Compile ONLY that member, install its fresh archive,
    # and keep the target on the plain `nawa build` path — that is all the
    # compilation this target needs. If a member cannot be built or its
    # archive cannot be installed, leave it unresolved and fall through to
    # `nawa install --build` below (the old behaviour) instead of failing.
    if (( ${#missing[@]} )); then
        still_missing=()
        for m in "${missing[@]}"; do
            mn="$(name_of_id "$m")" || {
                echo "-- missing dependency $m: no recipe with this id; leaving it for install --build"
                still_missing+=("$m"); continue; }
            echo "-- missing dependency $m: building $mn from source (no archive in $OUT)"
            if nawa build --isolation "$ISOLATION" "$mn" && [[ -f $OUT/$m.nawa.tar.zst ]]; then
                if install_published "$m"; then
                    echo "-- missing dependency $m: built and installed"
                    prune_work
                else
                    echo "-- missing dependency $m: built but its archive cannot be installed; leaving it for install --build"
                    still_missing+=("$m")
                fi
            else
                echo "-- missing dependency $m: could not be built from source; leaving it for install --build"
                keep_failed_work
                still_missing+=("$m")
            fi
        done
        missing=("${still_missing[@]}")
    fi

    ok=0
    if (( ${#missing[@]} )) && [[ ! -d /var/lib/nawa/local/$p ]]; then
        # `install` builds the package AND the dependencies nobody has built yet
        nawa install --build --yes --allow-unsigned --isolation "$ISOLATION" "$p" && ok=1
    else
        # Do not import a just-built target into the shared build root yet:
        # its runtime requirements are not necessarily part of its build
        # closure. A later target installs this archive through the dependency
        # loop above, after nawa deps has ordered its full run closure.
        # This keeps runtime-only services out of unrelated builds.
        nawa build --isolation "$ISOLATION" "$p" && ok=1
    fi
    if (( ok )) && [[ ! -f $OUT/$id.nawa.tar.zst ]]; then
        echo "-- nawa succeeded but left no $id.nawa.tar.zst in $OUT"
        ok=0
    fi
    echo "::endgroup::"

    if (( ok )); then
        prune_work
        note "BUILT    $id  ($(( (SECONDS - START) / 60 )) min into the run, $(disk_free) disk free)"
        built+=("$id")
    else
        keep_failed_work
        note "FAILED   $id"
        failed_l+=("$id"); failed[$id]=1
        if [[ $KEEP_GOING != 1 ]]; then break; fi
    fi
done

for p in "${deferred[@]}"; do note "DEFERRED $p (time budget used up)"; done

{
    echo "BUILT=${#built[@]}"
    echo "FAILED=${#failed_l[@]}"
    echo "SKIPPED=${#skipped_l[@]}"
    echo "UPTODATE=${#uptodate[@]}"
    echo "INCOMPLETE=$incomplete"
} > "$BUILD/status"

if (( ${#built[@]} )); then
    echo "== built archives (new this run):"
    printf '   %s\n' "${built[@]}"
fi
echo "== built ${#built[@]}, up to date ${#uptodate[@]}, failed ${#failed_l[@]}, skipped ${#skipped_l[@]}, deferred ${#deferred[@]}"
if (( ${#failed_l[@]} + ${#skipped_l[@]} )); then
    echo "build-packages: FAILED: ${failed_l[*]} ${skipped_l[*]}" >&2
    exit 1
fi
