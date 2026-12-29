#!/usr/bin/env bash
# Run from the source root with a clean Zig install tree and a staging directory.
set -euo pipefail
bin=${1:?expected the Zig bin directory}
root=${2:?expected the package staging directory}
[[ $root != / && -d $root ]]
app="$root/usr/lib/nanodrop"
package=${3:?expected the Arch package name}
licenses="$root/usr/share/licenses/$package"
docs="$root/usr/share/doc/nanodrop"
install -d "$root/usr/bin" "$app/drop" "$licenses" "$docs/docs" "$root/usr/share/folio/plugins"
install -m755 "$bin"/{nanodrop,appleid} "$app/"
install -m644 "$bin"/drop/*.{py,pem,txt} "$app/drop/"
install -Dm644 "$bin/folio/nanodrop/manifest.json" "$app/folio/nanodrop/manifest.json"
ln -s ../lib/nanodrop/nanodrop "$root/usr/bin/nanodrop"
ln -s ../../../lib/nanodrop/folio/nanodrop "$root/usr/share/folio/plugins/nanodrop"
install -Dm644 packaging/arch/nanodrop.desktop "$root/usr/share/applications/nanodrop.desktop"
install -m644 README.md README.zh-CN.md CREDITS.md "$docs/"
install -m644 docs/{sharing,receiving}.png "$docs/docs/"
install -m644 LICENSE.txt "$bin/WirDrop-LICENSE" "$licenses/"
ln -s "../../licenses/$package/LICENSE.txt" "$docs/LICENSE.txt"
install -Dm644 packaging/aur/README.md "$docs/packaging/aur/README.md"
install -Dm644 packaging/aur/nanodrop-git/PKGBUILD "$docs/packaging/aur/nanodrop-git/PKGBUILD"
install -Dm644 src/drop/requirements.txt "$docs/src/drop/requirements.txt"
install -Dm644 apple/build.py "$docs/apple/build.py"
for dep in zig-pkg/nanoui-*/ zig-pkg/http_zig-*/; do
    dir="$licenses/${dep#zig-pkg/}"
    install -Dm644 "${dep}LICENSE" "${dir}LICENSE"
    if [[ -f ${dep}THIRD_PARTY_NOTICES.md ]]; then
        install -m644 "${dep}THIRD_PARTY_NOTICES.md" "$dir"
        install -d "${dir}third_party/licenses"
        install -m644 "${dep}third_party/licenses/"* "${dir}third_party/licenses/"
    fi
done
