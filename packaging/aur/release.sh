#!/usr/bin/env bash
# No arguments builds the local architecture. Pass one or more finished archives
# to regenerate the binary PKGBUILD without rebuilding the release.
set -euo pipefail
cd "$(dirname "$0")/../.."
source packaging/aur/nanodrop-git/PKGBUILD
version=$(sed -n 's/^ *\.version = "\([0-9.]*\)",/\1/p' build.zig.zon)
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
output="$PWD/zig-out/aur/nanodrop-bin"
mkdir -p "$output"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

if (($# == 0)); then
    machine=$(uname -m)
    case "$machine" in aarch64|x86_64) ;; *) exit 1 ;; esac
    name="nanodrop-$version-$machine"
    zig build -Dcpu=baseline -Doptimize=ReleaseSafe --prefix "$work/build"
    mkdir "$work/$name"
    bash packaging/arch/install.sh "$work/build/bin" "$work/$name" nanodrop-bin
    strip --strip-unneeded "$work/$name/usr/lib/nanodrop/"{appleid,nanodrop}
    tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner --zstd \
        -C "$work" -cf "$work/$name.tar.zst" "$name"
    mv "$work/$name.tar.zst" zig-out/
    set -- "zig-out/$name.tar.zst"
fi

# Keep dependencies in sync with the VCS recipe. The resulting files are
# standalone and do not require the project checkout when submitted to AUR.
arch=()
for archive in "$@"; do
    case "${archive##*/}" in
        "nanodrop-$version-aarch64.tar.zst") machine=aarch64 ;;
        "nanodrop-$version-x86_64.tar.zst") machine=x86_64 ;;
        *) echo "Unexpected release filename: $archive" >&2; exit 1 ;;
    esac
    [[ -f $archive && " ${arch[*]} " != *" $machine "* ]]
    arch+=("$machine")
done

array() {
    printf '%s=(\n' "$1"
    shift
    printf "    '%s'\n" "$@"
    printf ')\n'
}
{
    head -n1 packaging/aur/nanodrop-git/PKGBUILD
    echo 'pkgname=nanodrop-bin'
    echo "pkgver=$version"
    echo 'pkgrel=1'
    echo "pkgdesc='$pkgdesc (prebuilt)'"
    array arch "${arch[@]}"
    echo "url='$url'"
    array license "${license[@]}"
    array depends "${depends[@]}"
    array optdepends "${optdepends[@]}"
    echo 'provides=("nanodrop=$pkgver")'
    echo "conflicts=('nanodrop')"
    echo "options=('!strip' '!debug')"
    for machine in "${arch[@]}"; do
        digest=$(sha256sum < "$1")
        printf 'source_%s=("$url/releases/download/v$pkgver/nanodrop-$pkgver-%s.tar.zst")\n' "$machine" "$machine"
        printf "sha256sums_%s=('%s')\n" "$machine" "${digest%% *}"
        shift
    done
    cat <<'RECIPE'

package() {
    cp -a "nanodrop-$pkgver-$CARCH/usr" "$pkgdir/"
}
RECIPE
} > "$work/PKGBUILD"
(cd "$work" && makepkg --printsrcinfo > .SRCINFO)
mv "$work/PKGBUILD" "$work/.SRCINFO" "$output/"
printf 'Prepared %s for GitHub release v%s (%s)\n' "$output" "$version" "${arch[*]}"
