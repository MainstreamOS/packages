#!/usr/bin/env bash
# build-repo.sh — build the signed [mainstream] pacman repo from packages.list.
#
# For each listed AUR package: clone its pkgbase, install its OFFICIAL build
# and runtime deps with pacman (no AUR helper — our list has no AUR-only build
# deps that the outputs actually need), build with makepkg, sign it, then
# assemble a pacman repo database in ./out/.
#
# Designed to run in an Arch container (archlinux:base-devel) as a NON-root
# user with passwordless sudo for pacman — makepkg refuses to run as root.
#
# Env:
#   GPGKEY   key id/fingerprint to sign each package and the db with. When set,
#            the client uses SigLevel = Required. If unset, an UNSIGNED repo is
#            built (local testing only — never publish unsigned).
#   REPO     repo name (default: mainstream)
#   OUTDIR   output directory (default: ./out)
#   PUBLISHED_ASSETS  snapshot from scripts/repo_safety.py. Required in CI;
#            reserves a new pkgrel for rebuilds of already published versions.
#   MAINSTREAM_PKG_REPO_BASE / MAINSTREAM_PKG_BRANCH  fork recipe source
#            (defaults: https://github.com/MainstreamOS / mainstream).

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${REPO:-mainstream}"
OUTDIR="${OUTDIR:-$ROOT/out}"
LIST="$ROOT/packages.list"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
DOTS_REPO="${DOTS_REPO:-https://github.com/MainstreamOS/dots-hyprland.git}"
DOTS_BRANCH="${DOTS_BRANCH:-mainstream}"
DOTS_SRC="$WORK/.dots-src"
MAINSTREAM_PKG_REPO_BASE="${MAINSTREAM_PKG_REPO_BASE:-https://github.com/MainstreamOS}"
MAINSTREAM_PKG_BRANCH="${MAINSTREAM_PKG_BRANCH:-mainstream}"

[ -f "$LIST" ] || { echo "missing $LIST" >&2; exit 1; }
if [ "${CI:-}" = true ] && [ -z "${PUBLISHED_ASSETS:-}" ]; then
    echo "CI requires a published asset snapshot before building" >&2; exit 1
fi
if [ -n "${PUBLISHED_ASSETS:-}" ] && [ ! -r "$PUBLISHED_ASSETS" ]; then
    echo "cannot read published asset snapshot: $PUBLISHED_ASSETS" >&2; exit 1
fi
rm -rf "$OUTDIR"; mkdir -p "$OUTDIR"

# Enable [multilib] so lib32-* build deps (e.g. obs-vkcapture's 32-bit split)
# resolve; the stock base-devel container ships it commented out.
if ! grep -q '^\[multilib\]' /etc/pacman.conf; then
    printf '\n[multilib]\nInclude = /etc/pacman.d/mirrorlist\n' | sudo tee -a /etc/pacman.conf >/dev/null
fi

# Refresh the sync dbs once so dependency installs resolve.
sudo pacman -Sy --noconfirm >/dev/null

sudo pacman -S --needed --noconfirm --asdeps lib32-vulkan-icd-loader
sudo pacman -S --needed --noconfirm --asdeps lib32-libglvnd lib32-mesa

# Build deps held at an older release because the current one is broken. Each
# is installed from the Arch archive up front and then withheld from every
# dependency install below, so nothing can quietly pull the broken one back in.
#   gradle -> 9.7.0 compiles Kotlin DSL scripts against a prebuilt public API
#             jar, which it ships in a new lib/api/ directory. Arch's PKGBUILD
#             copies lib/, lib/plugins/ and lib/agents/ by name and not
#             recursively, so that directory never reaches the package and any
#             .gradle.kts build dies at configure time looking for the module.
#             Both limine packages build limine-entry-tool with the system
#             gradle, and its scripts are Kotlin.
declare -A PINS=( [gradle]="gradle-9.6.1-1-any.pkg.tar.zst" )

# What the repos' package has to contain before a pin is pointless. A version
# number cannot answer that and would eventually lie: a newer gradle built with
# the same PKGBUILD drops the same directory, and a bare version bump would read
# as a fix.
declare -A PIN_FIXED_WHEN=( [gradle]="usr/share/java/gradle/lib/api/" )

for pin in "${!PINS[@]}"; do
    file="${PINS[$pin]}"
    want="${file#"$pin"-}"; want="${want%-*.pkg.tar.zst}"
    have="$(pacman -Q "$pin" 2>/dev/null | cut -d' ' -f2)"
    marker="${PIN_FIXED_WHEN[$pin]:-}"
    if [ -n "$marker" ]; then
        info="$(pacman -Si "$pin" 2>/dev/null)"
        prepo="$(sed -nE 's/^Repository[[:space:]]*: //p' <<<"$info")"
        parch="$(sed -nE 's/^Architecture[[:space:]]*: //p' <<<"$info")"
        # Says nothing when it cannot tell, rather than guessing either way.
        if [ -n "$prepo" ] && [ -n "$parch" ] \
           && curl -fsS --max-time 30 "https://archlinux.org/packages/$prepo/$parch/$pin/files/json/" 2>/dev/null \
              | grep -q "$marker"; then
            echo "pin: the repos' $pin now ships $marker — this pin can be dropped"
        fi
    fi
    if [ "$have" = "$want" ]; then
        echo "pin: $pin already at $want"
        continue
    fi
    url="https://archive.archlinux.org/packages/${pin:0:1}/$pin/$file"
    if curl -fsSL --retry 5 --retry-delay 4 --retry-connrefused -o "$WORK/$file" "$url"; then
        curl -fsSL --retry 3 -o "$WORK/$file.sig" "$url.sig" 2>/dev/null || rm -f "$WORK/$file.sig"
        if sudo pacman -U --noconfirm --asdeps "$WORK/$file"; then
            echo "pin: $pin held at $want"
        else
            echo "pin: $pin could not be installed at $want — builds needing it will fail" >&2
        fi
    else
        echo "pin: $pin $want could not be downloaded from the archive" >&2
    fi
    rm -f "$WORK/$file" "$WORK/$file.sig"
done

mapfile -t entries < <(sed -E 's/#.*//; s/^[[:space:]]+//; s/[[:space:]]+$//' "$LIST" | grep -v '^$')

built=0; failed=0; failures=()
sign=(); [ -n "${GPGKEY:-}" ] && sign=(--sign --key "$GPGKEY")
# How each AUR base fared, so a split base named more than once in the list
# (xrizer and its lib32 and common halves) goes through makepkg once: one run
# already leaves every package it produces in out/.
declare -A base_done=()
# Every package a ::kernel, ::signed or ::signed-kernel recipe makes or replaces, headers included, so the
# unlisted-package sweep keeps them.
kernel_pkgs=()

# Import pinned upstream PGP keys so makepkg verifies source signatures without
# relying on external keyservers for existing packages.
for k in "$ROOT"/keys/upstream/*.asc; do
    [ -f "$k" ] && gpg --import "$k" >/dev/null 2>&1 || true
done

import_pgp_keys() {
    local dir="$1" key keys
    if [ -d "$dir/keys/pgp" ]; then
        for key in "$dir"/keys/pgp/*.asc; do
            [ -f "$key" ] && gpg --import "$key" >/dev/null 2>&1 || true
        done
    fi
    keys="$(cd "$dir" && makepkg --printsrcinfo 2>/dev/null \
        | sed -nE 's/^[[:space:]]*validpgpkeys = //p')"
    [ -n "$keys" ] || return 0
    for key in $keys; do
        gpg --list-keys "$key" >/dev/null 2>&1 && continue
        echo "  pgp: importing upstream key $key"
        gpg --keyserver hkps://keyserver.ubuntu.com --recv-keys "$key" >/dev/null 2>&1 \
            || gpg --keyserver hkps://keys.openpgp.org --recv-keys "$key" >/dev/null 2>&1 \
            || echo "!! pgp: could not import $key from keyservers" >&2
    done
}

# Packages whose check() cannot run in this container. The runner hands the
# build a stdout/stderr owned by root, and dropping to the build user makes
# `> /dev/stderr` a re-open of a pipe it no longer owns — EACCES. A check() that
# only prints an advisory that way dies on the message rather than the test.
#   xpadneo-dkms -> "LINUX-HEADERS required to run check", the branch it takes
#                   here anyway, since the container has no kernel tree to
#                   build modules against.
nocheck_pkgs=" xpadneo-dkms "

# codeberg.org answers git clients with HTTP 403 ("remote: Bye"), so
# game-devices-udev's source= can't be retrieved there. Send it to the
# maintainer's own GitHub mirror instead: it carries tag 1.0 signed by the same
# key the PKGBUILD pins, and `git archive` of that tag hashes to the exact b2sum
# the PKGBUILD records, so makepkg's checksum still verifies the real upstream
# release. Exported rather than set with `git config --global` so it applies to
# makepkg's internal clone without writing to the invoking user's ~/.gitconfig.
export GIT_CONFIG_COUNT=1
export GIT_CONFIG_KEY_0="url.https://github.com/fabiscafe/game-devices-udev.insteadOf"
export GIT_CONFIG_VALUE_0="https://codeberg.org/fabiscafe/game-devices-udev"

clone_dots() {
    [ -d "$DOTS_SRC/sdata/dist-arch" ] && return 0
    for attempt in 1 2 3; do
        rm -rf "$DOTS_SRC"
        if git clone --depth=1 --filter=blob:none --sparse --branch "$DOTS_BRANCH" "$DOTS_REPO" "$DOTS_SRC" >/dev/null 2>&1 \
           && ( cd "$DOTS_SRC" && git sparse-checkout set sdata/dist-arch >/dev/null 2>&1 ); then
            return 0
        fi
        [ "$attempt" -lt 3 ] && sleep $((attempt*4))
    done
    return 1
}

# Repairs to a fetched PKGBUILD, applied to the work copy so the upstream one is
# never edited. Each is announced, and says so when it finds nothing to do —
# a patch that has stopped matching is how a package silently reverts to broken.
patch_pkgbuild() {
    local name="$1" dir="$2" pkgbuild="$2/PKGBUILD"
    [ -f "$pkgbuild" ] || return 0
    case "$name" in
    obs-move-transition)
        # The PKGBUILD waives the deprecation error for C++ but not for C, and
        # move-filter.c calls obs_properties_add_button, which OBS 32 deprecated.
        # Same waiver, same spelling, for the other language.
        if grep -q 'CMAKE_C_FLAGS' "$pkgbuild"; then
            echo "  patch: obs-move-transition already sets CMAKE_C_FLAGS — upstream fixed it, drop this patch."
        elif grep -q 'CMAKE_CXX_FLAGS="-Wno-error=deprecated-declarations"' "$pkgbuild"; then
            sed -i 's|\(-DCMAKE_CXX_FLAGS="-Wno-error=deprecated-declarations" \\\)|\1\n  -DCMAKE_C_FLAGS="-Wno-error=deprecated-declarations" \\|' "$pkgbuild"
            echo "  patch: obs-move-transition — waived the C deprecation error alongside the C++ one."
        else
            echo "!! patch: obs-move-transition — the CXX waiver this patch keys on is gone; the build may fail."
        fi
        ;;
    sunshine)
        # System ships newer Boost than the exact 1.89.0 Sunshine requests, so
        # cmake/dependencies/Boost_Sunshine.cmake falls back to FetchContent
        # Boost 1.89.0. CMake 4.5.0 enforces path-boundary prefixes in
        # source_group(TREE ...), rejecting Boost 1.89.0 libs/locale/CMakeLists.txt:236
        # (include/boost/locale vs include/boost/locale.hpp). Inject a
        # FetchContent PATCH_COMMAND in prepare() (runs during makepkg --nobuild
        # before --noextract) to widen the TREE prefix to include/boost.
        if grep -q 'Boost_Sunshine\.cmake' "$pkgbuild"; then
            echo "  patch: sunshine already patches Boost_Sunshine.cmake — upstream fixed it, drop this patch."
        elif sed -n '/^prepare() {/,/^}/p' "$pkgbuild" | grep -qE '^[[:space:]]*cd "\$pkgname"[[:space:]]*$'; then
            local snippet
            snippet="$(cat <<'EOF'
    if [ -f cmake/dependencies/Boost_Sunshine.cmake ] && ! grep -q 'PATCH_COMMAND' cmake/dependencies/Boost_Sunshine.cmake; then
        sed -i 's#^\([[:space:]]*URL_HASH \${BOOST_HASH}\)$#\1\n                PATCH_COMMAND sed -i [[s|CMAKE_CURRENT_SOURCE_DIR}/include/boost/locale|CMAKE_CURRENT_SOURCE_DIR}/include/boost|]] libs/locale/CMakeLists.txt#' cmake/dependencies/Boost_Sunshine.cmake
    fi
EOF
)"
            SNIPPET="$snippet" awk '
                /^prepare\(\) \{/ { in_prep = 1 }
                in_prep && /^[[:space:]]*cd "\$pkgname"[[:space:]]*$/ {
                    print
                    print ENVIRON["SNIPPET"]
                    in_prep = 0
                    next
                }
                /^}/ { in_prep = 0 }
                { print }
            ' "$pkgbuild" > "$pkgbuild.tmp" && mv "$pkgbuild.tmp" "$pkgbuild"
            echo "  patch: sunshine — injected FetchContent PATCH_COMMAND for Boost.Locale CMake 4.5 compatibility."
        else
            echo "!! patch: sunshine — prepare() cd \"\$pkgname\" anchor is gone; the Boost/CMake 4.5 patch was not applied."
        fi
        ;;
    esac
}

# The legacy NVIDIA drivers must not answer for names no package in the
# repositories owns, since pacman resolves those by provides in repository order.
generic_provides=(nvidia vulkan-driver opengl-driver opencl-driver lib32-vulkan-driver lib32-opengl-driver lib32-opencl-driver)
# A Vulkan driver they stop providing is replaced by a dependency on Mesa's software one,
# so a package that needs one still finds it.
swrast_for="vulkan-driver=vulkan-swrast lib32-vulkan-driver=lib32-vulkan-swrast"
legacy_nvidia=('nvidia-[0-9][0-9][0-9]xx-*' 'lib32-nvidia-[0-9][0-9][0-9]xx-*' 'opencl-nvidia-[0-9][0-9][0-9]xx'
               'lib32-opencl-nvidia-[0-9][0-9][0-9]xx' 'libxnvctrl-[0-9][0-9][0-9]xx')
# "<package> <dependency>" for each dependency the strip added, for the check after the builds.
swrast_added="$WORK/swrast-added"
is_legacy_nvidia() {
    local p
    for p in "${legacy_nvidia[@]}"; do
        # shellcheck disable=SC2254
        case "$1" in $p) return 0 ;; esac
    done
    return 1
}
strip_generic_provides() {
    local name="$1" pkgbuild="$2/PKGBUILD"
    is_legacy_nvidia "$name" && [ -f "$pkgbuild" ] || return 0
    awk -v strip=" ${generic_provides[*]} " -v swrast=" $swrast_for " -v added="$swrast_added" '
        function bare(t) { gsub(/["\047]/, "", t); sub(/[<>=].*/, "", t); return t }
        /^package_[^(]*\(\)/ { cur = $0; sub(/^package_/, "", cur); sub(/[[:space:]]*\(.*/, "", cur) }
        /^[[:space:]]*provides=\(/ { inp = 1; match($0, /^[[:space:]]*/); ind = substr($0, 1, RLENGTH); deps = "" }
        inp {
            pre = ""; body = $0; post = ""
            if ((i = index(body, "provides=(")) > 0) { pre = substr(body, 1, i + 9); body = substr(body, i + 10) }
            else { match(body, /^[[:space:]]*/); pre = substr(body, 1, RLENGTH); body = substr(body, RLENGTH + 1) }
            if ((j = index(body, ")")) > 0) { post = substr(body, j); body = substr(body, 1, j - 1); inp = 0 }
            n = split(body, tok, /[[:space:]]+/); out = ""
            for (k = 1; k <= n; k++) {
                if (tok[k] == "") continue
                v = bare(tok[k])
                if (index(strip, " " v " ") == 0) { out = out (out == "" ? "" : " ") tok[k]; continue }
                if ((w = index(swrast, " " v "=")) > 0) {
                    d = substr(swrast, w + length(v) + 2); sub(/ .*/, "", d)
                    deps = deps " \047" d "\047"; print cur, d >> added
                }
            }
            print pre out post
            if (!inp && deps != "") print ind "depends+=(" substr(deps, 2) ")"
            next
        }
        { print }' "$pkgbuild" > "$pkgbuild.strip" || { rm -f "$pkgbuild.strip"; return 1; }
    if cmp -s "$pkgbuild" "$pkgbuild.strip"; then
        echo "  patch: $name provides none of ${generic_provides[*]}"
    else
        echo "  patch: $name no longer provides any of ${generic_provides[*]}"
    fi
    mv -f "$pkgbuild.strip" "$pkgbuild"
}
# What a built package still provides of those, and the added dependencies it lacks, from its .PKGINFO.
generic_provides_in() {  # <.PKGINFO text>
    sed -n 's/^provides = //p' <<<"$1" | sed 's/[<>=].*//' \
        | grep -xF -f <(printf '%s\n' "${generic_provides[@]}") | tr '\n' ' '
}
swrast_missing_in() {  # <.PKGINFO text> <package name>
    local deps name dep
    deps="$(sed -n 's/^depend = //p' <<<"$1" | sed 's/[<>=].*//')"
    [ -r "$swrast_added" ] || return 0
    while read -r name dep; do
        [ "$name" = "$2" ] && ! grep -qxF "$dep" <<<"$deps" && printf '%s ' "$dep"
    done < "$swrast_added"
    return 0
}

build_package() {
    local dir="$1"
    (
        cd "$dir" || exit 1
        export PKGDEST="$OUTDIR"
        if [ -n "${PUBLISHED_ASSETS:-}" ]; then
            # Resolve VCS pkgver() first: it resets pkgrel when sources advance.
            # The real build reuses these prepared sources, so prepare() is not
            # run twice and cannot reset the rebuild's new pkgrel afterward.
            env "${mkenv[@]}" makepkg --nobuild -f --noconfirm --nodeps \
                "${check[@]}" || exit 1
            env "${mkenv[@]}" makepkg --printsrcinfo > .SRCINFO || exit 1
            python "$ROOT/scripts/repo_safety.py" bump-pkgrel \
                PKGBUILD .SRCINFO "$PUBLISHED_ASSETS" || exit 1
            env "${mkenv[@]}" makepkg --noextract -f --noconfirm --nodeps \
                "${check[@]}" "${sign[@]}"
        else
            env "${mkenv[@]}" makepkg -f --noconfirm --nodeps \
                "${check[@]}" "${sign[@]}"
        fi
    )
}

for entry in "${entries[@]}"; do
    name="${entry%%::*}"
    base="${entry##*::}"          # equals name when there is no ::
    if [ "$base" = kernel ] || [ "$base" = signed ] || [ "$base" = signed-kernel ]; then
        # Kernels take hours and about 30 GB, and signed boot files need the Secure Boot
        # signer, so only .github/workflows/kernels.yml builds them.
        # This run keeps whatever build is live, at any version, and never fails over a missing one.
        echo "════ $name  (kernel: published build only) ════"
        dir="$WORK/$name"; rm -rf "$dir"
        if [ ! -f "$ROOT/pkgbuilds/$name/PKGBUILD" ] || ! cp -r "$ROOT/pkgbuilds/$name" "$dir" \
           || ! ( cd "$dir" && makepkg --printsrcinfo > .SRCINFO 2>/dev/null ); then
            echo "!! unreadable kernel recipe: pkgbuilds/$name"; failed=$((failed+1)); failures+=("$name(kernel)"); continue
        fi
        mapfile -t kpkgs < <(sed -nE 's/^pkgname = //p' "$dir/.SRCINFO")
        # A renamed kernel's old packages stay live until kernels.yml publishes the new ones.
        mapfile -t kold < <(sed -nE 's/^[[:space:]]*replaces = ([^<>=]+).*/\1/p' "$dir/.SRCINFO" | sort -u)
        kernel_pkgs+=("${kpkgs[@]}" "${kold[@]}")
        if [ -z "${PUBLISHED_ASSETS:-}" ]; then
            echo "  no published snapshot: $name is left out of this repo"; continue
        fi
        python "$ROOT/scripts/repo_safety.py" keep-published "$dir/.SRCINFO" "$PUBLISHED_ASSETS" "$OUTDIR"
        case $? in
        0) echo "  kept the published $name"; built=$((built+1)) ;;
        3) echo "  $name is not published yet; kernels.yml builds it" ;;
        *) echo "!! could not keep the published $name"
           failed=$((failed+1))
           for kp in "${kpkgs[@]}" "${kold[@]}"; do failures+=("$kp(kernel)"); done ;;
        esac
        continue
    fi
    if [ "$base" = local ]; then
        # Build from a PKGBUILD shipped in this repo (pkgbuilds/<name>/), copied
        # into the work dir so makepkg's src/pkg output doesn't dirty the repo.
        echo "════ $name  (local PKGBUILD) ════"
        if [ ! -f "$ROOT/pkgbuilds/$name/PKGBUILD" ]; then
            echo "!! missing local PKGBUILD: pkgbuilds/$name"; failed=$((failed+1)); failures+=("$name(local)"); continue
        fi
        dir="$WORK/$name"; cp -r "$ROOT/pkgbuilds/$name" "$dir"
    elif [ "$base" = mainstream-git ]; then
        # Standalone recipes maintained in Mainstream forks, including their
        # checked-in patches and hook files. They use the same signing and
        # immutable publication path as every other package in this repo.
        echo "════ $name  (Mainstream fork: $MAINSTREAM_PKG_BRANCH) ════"
        dir="$WORK/$name"
        cloned=false
        for attempt in 1 2 3; do
            rm -rf "$dir"
            if git clone --depth=1 --branch "$MAINSTREAM_PKG_BRANCH" \
                "$MAINSTREAM_PKG_REPO_BASE/$name.git" "$dir"; then
                cloned=true; break
            fi
            [ "$attempt" -lt 3 ] && sleep $((attempt*4))
        done
        if ! $cloned || [ ! -f "$dir/PKGBUILD" ]; then
            echo "!! Mainstream recipe unavailable: $name"; failed=$((failed+1)); failures+=("$name(mainstream-clone)"); continue
        fi
    elif [ "$base" = dots ]; then
        echo "════ $name  (dots: sdata/dist-arch/$name) ════"
        if ! clone_dots; then
            echo "!! dots clone failed for $name"; failed=$((failed+1)); failures+=("$name(dots-clone)"); continue
        fi
        if [ ! -f "$DOTS_SRC/sdata/dist-arch/$name/PKGBUILD" ]; then
            echo "!! missing in dots: sdata/dist-arch/$name/PKGBUILD"; failed=$((failed+1)); failures+=("$name(dots)"); continue
        fi
        dir="$WORK/$name"; rm -rf "$dir"; cp -r "$DOTS_SRC/sdata/dist-arch/$name" "$dir"
    else
        echo "════ $name  (aur repo: $base) ════"
        if [ -n "${base_done[$base]+set}" ]; then
            if [ "${base_done[$base]}" = ok ]; then
                echo "  built with $base earlier in this run"; built=$((built+1))
            else
                echo "!! build failed: $name (with $base)"; failed=$((failed+1)); failures+=("$name(build)")
            fi
            continue
        fi
        dir="$WORK/$base"
        # Retry the AUR clone: aur.archlinux.org is a single host and drops the
        # occasional connection mid-clone (SSL "unexpected eof"), which otherwise
        # fails the whole build and skips publish. 3 attempts, increasing backoff.
        cloned=false
        for attempt in 1 2 3; do
            rm -rf "$dir"
            if git clone --depth=1 "https://aur.archlinux.org/$base.git" "$dir" 2>&1; then
                cloned=true; break
            fi
            [ "$attempt" -lt 3 ] && { echo "  clone attempt $attempt failed for $base; retrying in $((attempt*4))s..."; sleep $((attempt*4)); }
        done
        if ! $cloned; then
            echo "!! clone failed: $base"; failed=$((failed+1)); failures+=("$name(clone)"); continue
        fi
    fi

    check=()
    case "$nocheck_pkgs" in *" $name "*) check=(--nocheck) ;; esac
    patch_pkgbuild "$name" "$dir"
    strip_generic_provides "$name" "$dir"
    import_pgp_keys "$dir"
    extra_dep=""; mkenv=()

    # Generate .SRCINFO to inspect package metadata. For VCS packages (with dynamic
    # pkgver()), evaluate pkgver() first so it reflects current upstream sources.
    if grep -q '^[[:space:]]*pkgver()' "$dir/PKGBUILD" 2>/dev/null; then
        ( cd "$dir" && makepkg --nobuild -f --noconfirm --nodeps "${check[@]}" >/dev/null 2>&1 ) || true
    fi
    ( cd "$dir" && makepkg --printsrcinfo > .SRCINFO 2>/dev/null ) || true

    # Fast-path: if the package is already published in the repository at the
    # current version and release, reuse the existing signed packages directly
    # and skip redundant dependency resolution and compilation.
    if [ -n "${PUBLISHED_ASSETS:-}" ] && [ -f "$dir/.SRCINFO" ]; then
        if python "$ROOT/scripts/repo_safety.py" reuse-pkg "$dir/.SRCINFO" "$PUBLISHED_ASSETS" "$OUTDIR" "$LIST"; then
            echo "  reused $name from published release (up to date)"
            built=$((built+1))
            case "$base" in local|dots|mainstream-git) ;; *) base_done[$base]=ok ;; esac
            continue
        fi
    fi

    # Install build/runtime deps that resolve from the official repos. Provider-
    # aware (pacman -Sp), so virtuals like cargo (provided by rust, needed by
    # topgrade) install too; AUR-only deps are skipped — we don't pull the AUR.
    deps="$(cd "$dir" && makepkg --printsrcinfo 2>/dev/null \
        | sed -nE 's/^[[:space:]]*(depends|makedepends|checkdepends) = //p' | sed -E 's/[<>=:].*//' | sort -u)"
    # obs-studio 33.0.0 cmake files require SIMDe headers, but Arch's obs-studio
    # package omits simde from runtime depends and AUR plugins do not declare it.
    case " $deps " in
    *" obs-studio "*)
        deps="$deps simde"
        ;;
    esac
    official=()
    for d in $deps; do
        # A pinned package is already installed at the version we want, and
        # naming it as a target here would upgrade it straight back to the
        # broken one — --needed only skips a target that is already current.
        [ -n "${PINS[$d]+held}" ] && continue
        pacman -Sp "$d" </dev/null >/dev/null 2>&1 && official+=("$d")
    done
    if [ ${#official[@]} -gt 0 ]; then
        sudo pacman -S --needed --noconfirm --asdeps "${official[@]}" || true
    fi

    # A PKGBUILD that decides what to compile in by looking at the build machine
    # has to find it there. sunshine reads `pacman -Qi cuda` to pick its capture
    # path, and the answer here is baked into the binary every NVIDIA host runs.
    case "$name" in
    sunshine)
        if sudo pacman -S --needed --noconfirm --asdeps cuda; then
            extra_dep=cuda; mkenv=(_use_cuda=true)
        else
            echo "!! $name: cuda unavailable — the published binary loses the zero-copy NVENC path."
        fi
        ;;
    esac
    if build_package "$dir" 2>&1; then
        built=$((built+1)); case "$base" in local|dots|mainstream-git) ;; *) base_done[$base]=ok ;; esac
    else
        echo "!! build failed: $name"; failed=$((failed+1)); failures+=("$name(build)")
        case "$base" in local|dots|mainstream-git) ;; *) base_done[$base]=fail ;; esac
    fi
    # Nearly 5 GiB that every later package in the list would build around.
    [ -n "$extra_dep" ] && { sudo pacman -Rns --noconfirm "$extra_dep" >/dev/null 2>&1 || true; }
    # The recipe's sources and staging trees are not needed again, and an NVIDIA
    # driver's alone come to several GiB.
    rm -rf "${dir:?}"
done

# Keep only the packages named in packages.list. Split AUR bases emit sibling
# packages (qt5-avif-image-plugin alongside qt6; material-icons/woff2 fonts
# alongside the symbols font) and makepkg's default debug option adds *-debug —
# none of those belong in the published repo.
shopt -s nullglob
wanted=""; for e in "${entries[@]}" "${kernel_pkgs[@]}"; do wanted="$wanted ${e%%::*}"; done; wanted=" $wanted "
for f in "$OUTDIR"/*.pkg.tar.zst; do
    pn="$(pacman -Qpq "$f" 2>/dev/null)"
    case "$wanted" in
        *" $pn "*) ;;
        *) echo "  dropping unlisted package: $(basename "$f")"; rm -f "$f" "$f.sig" ;;
    esac
done

# GitHub Release assets can't carry the ':' epoch separator: the upload mangles
# it (1:1.2.0 -> 1.1.2.0), so epoch packages can 404 at install time. Rename
# epoch packages to a colon-free filename BEFORE
# repo-add so the db's %FILENAME% matches the colon-free asset we publish. The
# epoch stays in the package's internal %VERSION% (pacman orders from there), so
# only the download filename changes; consumers normalise ':'->'_' to match.
for f in "$OUTDIR"/*:*.pkg.tar.zst; do
    [ -e "$f" ] || continue
    safe="$(dirname "$f")/$(basename "$f" | tr ':' '_')"
    echo "  epoch package: $(basename "$f") -> $(basename "$safe")"
    mv -f "$f" "$safe"
    [ -e "$f.sig" ] && mv -f "$f.sig" "$safe.sig"
done

# A legacy NVIDIA package the strip did not take effect on is not published; a copy
# already published stays.
for f in "$OUTDIR"/*.pkg.tar.zst; do
    pn="$(pacman -Qpq "$f" 2>/dev/null)"
    is_legacy_nvidia "$pn" || continue
    why=""
    info="$(bsdtar -qxOf "$f" .PKGINFO 2>/dev/null)"
    bad="$(generic_provides_in "$info")"; [ -n "$bad" ] && why="still provides ${bad% }"
    bad="$(swrast_missing_in "$info" "$pn")"; [ -n "$bad" ] && why="${why:+$why and }does not depend on ${bad% }"
    [ -z "$why" ] && continue
    echo "!! $pn $why, so this build is not published"
    rm -f "$f" "$f.sig"; failed=$((failed+1)); failures+=("$pn(provides)")
done

# The db is rebuilt from out/ alone, so a package that failed would drop out of
# the repo entirely — and pacman cannot install what the db does not list. Some
# of these carry the system: the limine pair own the target's boot entries. So
# the copy the published repo already has is fetched back in, which keeps the
# repo installable at the version it had. The run still goes red, and the next
# clean build replaces it.
if [ "$failed" -gt 0 ]; then
    rel="https://github.com/${GITHUB_REPOSITORY:-MainstreamOS/packages}/releases/download/mainstream-repo"
    dbtmp="$(mktemp)"; dbx="$(mktemp -d)"
    if curl -fsSL --retry 5 --retry-delay 4 --retry-connrefused -o "$dbtmp" "$rel/$REPO.db" 2>/dev/null \
       && tar xzf "$dbtmp" -C "$dbx" 2>/dev/null; then
        for entry in "${failures[@]}"; do
            name="${entry%%(*}"
            # Match the line after %NAME%, not the name anywhere in desc — it
            # also appears in another package's %DEPENDS%.
            desc=""
            for d in "$dbx"/*/desc; do
                [ -f "$d" ] || continue
                [ "$(awk '/^%NAME%/{getline; print; exit}' "$d")" = "$name" ] && { desc="$d"; break; }
            done
            [ -n "$desc" ] || { echo "  carry-forward: $name has no published build to fall back on"; continue; }
            fn="$(awk '/^%FILENAME%/{getline; print; exit}' "$desc")"
            ver="$(awk '/^%VERSION%/{getline; print; exit}' "$desc")"
            case "$fn" in ""|*/*) continue ;; esac
            # The db carries no %PGPSIG%; clients verify each package against the
            # .sig beside it. One without the other installs on nobody's machine,
            # so both come back or neither does.
            if curl -fsSL --retry 5 --retry-delay 4 -o "$OUTDIR/$fn" "$rel/$fn" 2>/dev/null \
               && { [ -z "${GPGKEY:-}" ] || curl -fsSL --retry 5 --retry-delay 4 -o "$OUTDIR/$fn.sig" "$rel/$fn.sig" 2>/dev/null; }; then
                echo "  carry-forward: $name $ver kept from the published repo"
            else
                rm -f "$OUTDIR/$fn" "$OUTDIR/$fn.sig"
                echo "  carry-forward: $name $ver could not be downloaded intact" >&2
            fi
        done
    else
        echo "  carry-forward: the published db could not be read — failed packages will be missing from this repo" >&2
    fi
    rm -rf "$dbtmp" "$dbx"
fi

pkgs=("$OUTDIR"/*.pkg.tar.zst)
[ ${#pkgs[@]} -gt 0 ] || { echo "no packages produced" >&2; exit 1; }

rm -f "$OUTDIR/$REPO".db* "$OUTDIR/$REPO".files*
if [ -n "${GPGKEY:-}" ]; then
    repo-add --sign --key "$GPGKEY" "$OUTDIR/$REPO.db.tar.gz" "${pkgs[@]}"
else
    repo-add "$OUTDIR/$REPO.db.tar.gz" "${pkgs[@]}"
fi

# GitHub release assets can't be symlinks, so publish real files named exactly
# as pacman requests them: <repo>.db and <repo>.files (+ .sig).
# repo-add leaves these three as symlinks to the .tar.gz, so the copy has to
# unlink the destination first — plain `cp -f` sees source and target resolving
# to one file and refuses, leaving the symlink in place.
cp -f --remove-destination "$OUTDIR/$REPO.db.tar.gz"    "$OUTDIR/$REPO.db"
cp -f --remove-destination "$OUTDIR/$REPO.files.tar.gz" "$OUTDIR/$REPO.files"
[ -f "$OUTDIR/$REPO.db.tar.gz.sig" ] && cp -f --remove-destination "$OUTDIR/$REPO.db.tar.gz.sig" "$OUTDIR/$REPO.db.sig"
[ -f "$OUTDIR/$REPO.files.tar.gz.sig" ] && cp -f --remove-destination "$OUTDIR/$REPO.files.tar.gz.sig" "$OUTDIR/$REPO.files.sig"

echo "────────────────────────────────────────"
echo "built=$built  failed=$failed  →  $OUTDIR"
# A package that will not build is nearly always its own upstream's problem — a
# toolchain that moved under it, a source that vanished — and holding the other
# forty back does nothing about that. The repo goes out with what it has. The
# workflow reads this line and fails the run once publishing is done. Older
# files are retained independently of build success. Producing nothing at all
# is still fatal, and exits above.
[ "$failed" -eq 0 ] || printf 'failures: %s\n' "${failures[*]}" >&2
