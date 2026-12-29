# Arch release packaging

The canonical source is <https://github.com/comi6818/nanodrop>. Publish the complete source there first, including `LICENSE.txt`, `apple/`, `src/`, `docs/` and `packaging/`. Run the following commands from the project root as a regular user. Nothing here pushes to GitHub or AUR.

## Development package

`nanodrop-git` tracks the default branch. Its version combines the version from `build.zig.zon`, the Git revision count and the short commit ID. Zig 0.17.1 and a recent Rust toolchain are required. The AUR `zig-bin` package can supply the matching compiler on Arch Linux ARM.

```sh
(
    cd packaging/aur/nanodrop-git
    makepkg -Csf
    makepkg --printsrcinfo > .SRCINFO
)
```

`makepkg` updates `pkgver` from the fetched checkout. Copy only `PKGBUILD` and `.SRCINFO` into the separate `nanodrop-git` AUR repository. The recipe uses `SKIP` only for the moving Git source. Do not submit an update for every upstream commit.

## Binary package

1. Set the release version in `build.zig.zon`. Use a matching GitHub tag such as `v0.0.1`. Build from that same source on each target architecture using Arch Linux or Arch Linux ARM.
2. Run `bash packaging/aur/release.sh` on each builder. This produces `zig-out/nanodrop-<version>-<arch>.tar.zst` and a local `zig-out/aur/nanodrop-bin/` recipe. The tarball contains a staged `usr/` tree, including licenses and the Folio plugin.
3. To publish both architectures, collect both archives under `zig-out/` in the same release checkout and run the command below once. For an ARM-only release, use the output from step 2 directly.

```sh
bash packaging/aur/release.sh zig-out/nanodrop-0.0.1-{aarch64,x86_64}.tar.zst
```

4. Upload the exact archives used for SHA-256 generation to the corresponding GitHub Release alongside access to the matching source. Keep the filenames unchanged. Do not replace a released archive in place.
5. Test the public downloads in a clean directory on each supported architecture. Copy only `PKGBUILD` and `.SRCINFO` from `zig-out/aur/nanodrop-bin/` into the separate `nanodrop-bin` AUR repository.

```sh
(cd zig-out/aur/nanodrop-bin && makepkg --verifysource && makepkg -Csf)
```

For packaging-only changes to an existing release, increment `pkgrel` and regenerate `.SRCINFO` with `makepkg --printsrcinfo`. The two packages provide `nanodrop` and conflict with each other. Neither installs a kernel module, changes firewall rules or enables a user service during package installation.
