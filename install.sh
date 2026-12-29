#!/usr/bin/env bash
# Pin the verified key in the managed pacman entry after the first confirmation.
set -euo pipefail
export LC_ALL=C
base=https://raw.githubusercontent.com/comi6818/nanodrop/pacman
config=/etc/pacman.conf

fail() { echo "Nanodrop: $*" >&2; exit 1; }
fetch() {
    curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --connect-timeout 15 --max-time 90 --retry 2 "$base/$1"
}

fingerprint=$(sed -n 's/^# BEGIN Nanodrop //p' "$config")
existing=false
if [[ -n $fingerprint ]]; then
    existing=true
elif [[ ${1:-} == --remove ]]; then
    echo 'No managed Nanodrop repository to remove.'
    exit 0
elif [[ $# == 0 || $1 == --fingerprint ]]; then
    fingerprint=$(fetch fingerprint) || fail 'Could not fetch the Nanodrop repository fingerprint.'
fi
case ${1:-} in
    --fingerprint) [[ $fingerprint =~ ^[0-9A-F]{40}$ ]] || fail 'Invalid fingerprint.'; echo "$fingerprint"; exit 0 ;;
    --remove|'') ;;
    *) fail 'Usage: sudo bash install.sh [--remove | --fingerprint]' ;;
esac
[[ $fingerprint =~ ^[0-9A-F]{40}$ ]] || fail 'Invalid or ambiguous repository fingerprint.'
((EUID == 0)) || fail 'Review this script and run it with sudo bash.'
[[ -f $config && ! -L $config ]] || fail 'Expected a regular /etc/pacman.conf.'
exec 9>/run/lock/nanodrop-repo.lock
flock -n 9 || fail 'Another installer is running.'
work=$(mktemp -d)
next=''
cleanup() {
    if [[ -n $next ]]; then rm -f "$next"; fi
    rm -rf "$work"
}
trap cleanup EXIT
begin="# BEGIN Nanodrop $fingerprint"
end='# END Nanodrop'
block="$begin
[nanodrop]
SigLevel = Required TrustedOnly
Server = $base/\$arch
$end"

# Preserve unrelated settings and refuse to edit a hand-maintained entry.
if $existing; then
    current=$(sed -n '/^# BEGIN Nanodrop /,/^# END Nanodrop$/p' "$config")
    [[ $current == "$block" ]] || fail 'The Nanodrop entry was modified. Review pacman.conf manually.'
else
    repos=$(pacman-conf --config "$config" --repo-list)
    if grep -Fxq nanodrop <<< "$repos"; then fail 'A different [nanodrop] repository already exists.'; fi
fi

update_config() {
    next=$(mktemp "$config.XXXXXX")
    cp --preserve=mode,ownership "$config" "$next"
    if [[ $1 == add ]]; then
        if [[ -s $config && -n $(tail -c 1 "$config") ]]; then printf '\n' >> "$next"; fi
        printf '%s\n' "$block" >> "$next"
    else
        sed '/^# BEGIN Nanodrop /,/^# END Nanodrop$/d' "$config" > "$next"
    fi
    pacman-conf --config "$next" --repo-list >/dev/null
    mv -fT "$next" "$config"
    next=''
}

if [[ ${1:-} == --remove ]]; then
    if $existing; then
        update_config remove
        pacman-key --delete "$fingerprint"
        echo 'Removed the repository and its dedicated signing key. Installed packages were kept.'
    fi
    exit 0
fi

arch=$(uname -m)
case $arch in aarch64|x86_64) ;; *) fail "Unsupported architecture: $arch" ;; esac
fetch nanodrop.asc > "$work/nanodrop.asc"
fetch "$arch/nanodrop.db" > "$work/nanodrop.db" || fail "No reachable signed repository for $arch. Check the published architectures."
fetch "$arch/nanodrop.db.sig" > "$work/nanodrop.db.sig"
# Verify before adding a trust anchor to pacman, including on repeat installs.
gpg --no-options --batch --homedir "$work" --dearmor -o "$work/keyring.gpg" "$work/nanodrop.asc"
actual=$(gpg --no-options --batch --homedir "$work" --with-colons --show-keys "$work/nanodrop.asc" |
    awk -F: '$1=="pub" {primary=1} $1=="fpr" && primary {print $10; primary=0}')
[[ $actual == "$fingerprint" ]] || fail 'Unexpected signing key. No changes made.'
gpgv --homedir "$work" --keyring "$work/keyring.gpg" "$work/nanodrop.db.sig" "$work/nanodrop.db"

printf 'Repository: %s/%s\nDedicated pacman signing key: %s\n' "$base" "$arch" "$fingerprint"
if ! $existing; then
    echo 'Check this fingerprint independently before trusting it system-wide. A full pacman upgrade will run.'
    read -r -p 'Trust the verified fingerprint and continue? [y/N] ' answer
    [[ $answer == y || $answer == Y ]] || exit 1
    pacman-key --add "$work/nanodrop.asc"
    pacman-key --lsign-key "$fingerprint"
    update_config add
fi
if ! pacman -Syu --needed nanodrop/nanodrop-bin; then
    echo 'Installation incomplete. Re-run the installer to retry, or use --remove to unregister the repository.' >&2
    exit 1
fi
