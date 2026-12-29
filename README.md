# Nanodrop

[简体中文](README.zh-CN.md) · [Arch packages](#arch-packages) · [Build](#build-from-source) · [Asahi Linux](#airdrop-on-asahi-linux) · [Credits](CREDITS.md) · [AGPL-3.0](LICENSE.txt)

Nanodrop is a desktop file sharing app for **Asahi Linux** and other platforms. Send a file to a nearby iPhone from Folio, receive files from your own Apple devices in the background, or share over a local network without an Apple account.

<p align="center">
  <img src="docs/sharing.png" width="48%" alt="Nanodrop in light mode with a file selected for sharing">
  <img src="docs/receiving.png" width="48%" alt="Nanodrop in dark mode showing the three receiving preferences">
</p>

**Native AirDrop is experimental.** It requires Apple Wireless Direct Link (AWDL) support from the Wi-Fi hardware and driver. Compatibility varies by device, channel and OS release. Nanodrop is an independent project with no affiliation with Apple.

## Choose a transfer method

| Destination | Use | Requirements |
| --- | --- | --- |
| iPhone, iPad or Mac using the system share sheet | AirDrop | AWDL, Wi-Fi and Bluetooth. Both devices can be on different networks. |
| Another computer running Nanodrop | Local network | Same LAN. Compare the receiver’s code before sending. |
| Phone or computer running [LocalSend](https://localsend.org/) | **Enable LocalSend** | Same LAN, with encryption enabled in LocalSend. |
| iPhone without Wi-Fi | **Share via Bluetooth** or **Receive via Bluetooth** | Linux with BlueZ and [File Glider](https://apps.apple.com/us/app/file-glider/id1583976527) on the phone. This uses a separate Bluetooth protocol. |

On a fresh install, try two computers on the same LAN. Drop files onto the window or select **Choose Files**, then choose a device under **Nearby Devices**. If discovery fails, use **Add by IP** with the address and port shown under **This Device** on the receiver.

Received files go to `~/Downloads/Nanodrop`. Use **This Device → Open Folder** to find them. AirDrop accepts up to 256 regular files per transfer, each under 8 GiB, with a 16 GiB total limit. Zip folders first.

## Arch packages

### Signed pacman repository

The [pacman branch](https://github.com/comi6818/nanodrop/tree/pacman) hosts the signed repository separately from the source. Check that it lists your architecture (`aarch64` or `x86_64`) before installing. If it has not been published for your system, use the source recipe below.

```sh
curl -fsSL https://raw.githubusercontent.com/comi6818/nanodrop/main/install.sh -o nanodrop-install.sh && sudo bash nanodrop-install.sh
```

Review the [installer](https://github.com/comi6818/nanodrop/blob/main/install.sh) before running it. On first use, verify the displayed fingerprint independently with the maintainer. Accepting it trusts the key **system-wide**. The installer verifies the signed database, saves the approved fingerprint in `/etc/pacman.conf` and runs `pacman -Syu --needed nanodrop/nanodrop-bin`, including a full system upgrade. Future updates use `sudo pacman -Syu`. To remove only the repository and its dedicated key, run `sudo bash nanodrop-install.sh --remove`.

### Build the Git package

The [nanodrop-git recipe](packaging/aur/nanodrop-git/PKGBUILD) builds the current GitHub source on `aarch64` and `x86_64`. It installs the desktop entry, worker, Apple ID helper and Folio plugin. The user service and wireless sharing remain opt-in.

Install `base-devel` and `git` first. The recipe requires Zig 0.17.1. If your repositories ship an older Zig, the [zig-bin AUR package](https://aur.archlinux.org/packages/zig-bin) also provides Zig on both architectures. Run `makepkg` as your regular user.

```sh
git clone https://github.com/comi6818/nanodrop.git
cd nanodrop/packaging/aur/nanodrop-git
makepkg -si
```

This recipe fetches the upstream branch again. To build local edits, use the source instructions below. See [Arch release packaging](packaging/aur/README.md) for the `nanodrop-bin` release process.

## Build from source

Use a full checkout, including `apple/`. The desktop UI uses [nanoui](https://github.com/justrach/nanoui) and Zig 0.17.1. The transfer worker needs Python 3.10+ and [cryptography 42+](src/drop/requirements.txt). Install Zig separately if your distribution ships an older version.

### Arch Linux and Asahi Linux

From the repository root, with Zig on `PATH`, install the dependencies and build as your regular user.

```sh
sudo pacman -S --needed base-devel git gtk4 python python-cryptography openssl pkgconf rust
zig build
./zig-out/bin/nanodrop
```

The default native Linux build uses Rust 1.95+ and Cargo for the optional Apple ID helper. An existing compatible Rust toolchain works too. The first build downloads Zig dependencies, a [pinned WirDrop archive](apple/build.py) and Cargo dependencies. To skip the helper and its Rust dependencies, use `zig build -Dappleid=false` in a clean checkout.

| Optional Linux feature | Additional packages or services |
| --- | --- |
| Asahi AirDrop | [omdrop-awdl](https://github.com/netmojo-systems/omdrop-awdl) driver and tools, `iw`, `polkit`. NetworkManager provides channel suggestions and the optional offline mode. |
| Bluetooth discovery and File Glider | `bluez`, `python-dbus`, `python-gobject`, a running Bluetooth service and a compatible adapter |
| Direct Apple ID sign-in | `podman` configured for rootless use, `libsecret` with `secret-tool`, an unlocked Secret Service keyring and internet access |
| Background requests | A systemd user session, `libnotify` and a desktop notification server with action buttons |

**Arch packaging.** Keep the contents of `zig-out/bin/` together under a private directory such as `/usr/lib/nanodrop/` and symlink the executable into `/usr/bin/`. The executable locates `drop/worker.py` beside it. Include `appleid` and `WirDrop-LICENSE` together when shipping direct sign-in. Include [CREDITS.md](CREDITS.md) with distribution notices. The Folio plugin also relies on the directory layout below.

### Other platforms

Linux on Apple silicon is the primary target. Other Linux desktops can use LAN sharing without a Broadcom driver. Windows x64 has been cross-compiled. The macOS arm64 code has passed a compiler check only. Neither platform has been tested end to end here.

The worker uses `python3` on Linux and macOS and `python` on Windows. Outside Arch, install the worker dependencies with `python3 -m pip install -r src/drop/requirements.txt` in a virtual environment and launch Nanodrop with that environment active. On Windows use `python` instead. Apple identity verification also requires the OpenSSL 3+ command-line tools.

## AirDrop on Asahi Linux

1. Enable Wi-Fi and Bluetooth. On supported Omarchy installations, choose **Set Up AirDrop** if offered. Review the `brcmfmac-awdl-dkms` package transaction. On other distributions, follow the [driver installation instructions](https://github.com/netmojo-systems/omdrop-awdl) for your kernel and hardware.
2. Choose **Turn On for 10 Minutes**. To test without an account, set the receiving Apple device to **Everyone for 10 Minutes**. Keep it awake and nearby.
3. Select **Refresh** to look for devices. To send to Nanodrop, open the share sheet on the Apple device and select **AirDrop**. Check the request before accepting.

Bluetooth helps [AirDrop discover peers](https://support.apple.com/guide/security/sec2261183f4/web). The file travels over direct Wi-Fi. You can stay connected to your access point on supported channels. If the app reports a channel conflict, try another access point or LocalSend. **This Device → Use AirDrop Offline…** explicitly disconnects from the access point and tries to reconnect afterward. It can interrupt internet and VPN sessions.

## Apple ID and privacy

Apple ID sign-in is optional. The default **Everyone** mode requires approval for incoming transfers. Device names alone do not establish identity.

- **Direct sign-in on Linux.** Turn off AirDrop, open **Apple ID**, sign in and enter a verification code if requested. Choose **Enable Contacts Only** after verification. This unofficial flow requests an AirDrop identity and reads iCloud contacts for local matching. Apple can refuse issuance or renewal.
- **Existing identity.** Use **Apple ID → Import AirDrop Identity** with your own `validation_record.cms` and either `certificate.der` plus `key.pk8.der` or `certificate.pem` plus `key.pem`. Keep the unencrypted private key accessible only to your account (mode `0600` on Linux).
- **Contacts.** Add a vCard or use **Import iCloud Contacts…** with an [app-specific password](https://support.apple.com/en-us/102654). Contact import alone cannot issue an AirDrop identity.

Direct sign-in runs a short-lived local Podman container for device authentication. The session uses the system keyring. Nanodrop does not save your Apple account password. Protect local identity files and contact hashes under `$XDG_CONFIG_HOME/nanodrop` (normally `~/.config/nanodrop`) and any imported identity folder. Never attach these to bug reports.

**Contacts Only** turns off LAN, LocalSend and File Glider sharing. **Start & Find Contacts** and **Refresh** can broadcast short hashes of your contact details over Bluetooth. An invalid or expired identity locks sharing until you renew it or explicitly switch to Everyone.

## Background sharing

In **This Device → Background Sharing**, select **Install Service**, then **Turn On**. The `nanodrop.service` user unit starts at sign-in. Close the window and use **Accept** or **Decline** in desktop notifications. Without notification actions, open Nanodrop to review requests.

After identity verification, **This Device → Receiving** offers three opt-in settings.

| Setting | Effect |
| --- | --- |
| **Auto-accept my devices** | Save files without prompting only when the sender proves it belongs to the same Apple account. |
| **Allow other Apple IDs** | Allow verified accounts outside your contacts to see your Apple identity and request a transfer. Each request needs approval. |
| **Keep AirDrop on** | Let the running Linux service renew supported AirDrop sessions while sharing is enabled. |

**Pause Sharing** also pauses the service’s receiving activity. Before moving or deleting the installation, turn off sharing transports, then select **Turn Off → Uninstall Service**. The unit records the worker’s absolute path.

## Folio integration

For a local Linux build, run these commands once from the repository root. Skip this step if your package already installs the plugin.

```sh
plugins="${XDG_DATA_HOME:-$HOME/.local/share}/folio/plugins"
mkdir -p "$plugins"
ln -sT "$PWD/zig-out/bin/folio/nanodrop" "$plugins/nanodrop"
```

Press **F5** in Folio. Select one or more files, right-click and choose **Share → Nanodrop…**. Nanodrop opens with the selection ready and waits for you to choose a recipient. Keep the build directory in place. A system package can link `/usr/share/folio/plugins/nanodrop` to the installed `folio/nanodrop` directory.

## Troubleshooting

- **No nearby devices.** Check visibility on both devices. On Asahi, inspect `iw dev` and `/usr/lib/omdrop/omdrop-discoverable status --json`. For a separately managed AWDL or OWL interface, set `NANODROP_AWDL` to its name. It needs a link-local IPv6 address.
- **Visible but unable to receive.** Check the firewall. The optional UFW rule permits link-local IPv6 TCP traffic on `awdl0` port `8771`. Discovery uses mDNS on UDP `5353`.
- **Background requests missing.** Check `systemctl --user status nanodrop.service`, desktop notification permissions and **Pause Sharing**. Set `NANODROP_NAME` or `NANODROP_DOWNLOADS` before installing the service to override the device name or destination.

## Development

```sh
zig build test
python3 -B -m unittest discover -s src/drop
```

The UI tests render offscreen. Protocol tests use local peers and generated identities. Successful tests do not guarantee compatibility with a particular Apple device or OS release. When reporting a problem, include the OS, Wi-Fi chipset and channel, transfer direction and exact error. Redact personal identifiers.

See [Credits](CREDITS.md) for NekoDrop, WirDrop, omdrop-awdl and the other projects behind Nanodrop.

## License

Nanodrop is licensed under the [GNU Affero General Public License, version 3 only](LICENSE.txt) (`AGPL-3.0-only`). [Source code](https://github.com/comi6818/nanodrop) is available on GitHub. Third-party components retain their respective licenses.
