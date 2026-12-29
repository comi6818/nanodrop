# Nanodrop

[English](README.md) · [Arch 软件包](#arch-软件包) · [从源码构建](#从源码构建) · [Asahi Linux 上的 AirDrop](#asahi-linux-上的-airdrop) · [致谢](CREDITS.md) · [AGPL-3.0](LICENSE.txt)

Nanodrop 是一款优先适配 **Asahi Linux** 的跨平台桌面文件分享工具。你可以从 Folio 右键分享文件到附近的 iPhone，也可以关闭窗口，在后台接收自己其他 Apple 设备发来的文件。局域网传输无需登录 Apple 账号。

<p align="center">
  <img src="docs/sharing.png" width="48%" alt="浅色模式下的文件分享界面，已选中一个文件">
  <img src="docs/receiving.png" width="48%" alt="深色模式下的接收设置，包含三个独立开关">
</p>

**原生 AirDrop 互通仍处于实验阶段。** Wi-Fi 硬件和驱动需要支持 Apple Wireless Direct Link（AWDL）。设备型号、信道和系统版本都会影响兼容性。Nanodrop 是独立项目，与 Apple 无关联。

## 选择传输方式

| 接收设备 | 传输方式 | 使用条件 |
| --- | --- | --- |
| 使用系统分享菜单的 iPhone、iPad 或 Mac | AirDrop | 需要 AWDL、Wi-Fi 和蓝牙。双方无需连接同一网络。 |
| 另一台运行 Nanodrop 的电脑 | 局域网 | 连接同一局域网，发送前核对接收端的验证码。 |
| 运行 [LocalSend](https://localsend.org/) 的手机或电脑 | **Enable LocalSend** | 连接同一局域网，在 LocalSend 中开启加密。 |
| 没有 Wi-Fi 的 iPhone | **Share via Bluetooth** 或 **Receive via Bluetooth** | Linux 端使用 BlueZ，手机安装 [File Glider](https://apps.apple.com/us/app/file-glider/id1583976527)。这条通道使用独立的蓝牙协议。 |

第一次使用时，可以先用同一局域网内的两台电脑试传。把文件拖进窗口，或点击 **Choose Files**，然后在 **Nearby Devices** 下选择设备。如果搜不到，在接收端的 **This Device** 中查看地址和端口，再到发送端点击 **Add by IP** 手动连接。

默认接收目录是 `~/Downloads/Nanodrop`，可通过 **This Device → Open Folder** 打开。AirDrop 单次最多传输 256 个普通文件，每个文件小于 8 GiB，合计不超过 16 GiB。请先把文件夹压缩成 ZIP。

## Arch 软件包

### 已签名的 pacman 软件源

软件源单独托管在 [pacman 分支](https://github.com/comi6818/nanodrop/tree/pacman)。安装前请确认该分支已有你的架构目录（`aarch64` 或 `x86_64`）。如果还未发布，请使用下方的源码配方。

```sh
curl -fsSL https://raw.githubusercontent.com/comi6818/nanodrop/main/install.sh -o nanodrop-install.sh && sudo bash nanodrop-install.sh
```

运行前请先查看[安装脚本](https://github.com/comi6818/nanodrop/blob/main/install.sh)。首次使用时，请通过独立渠道向维护者核对显示的指纹。确认后，密钥信任会对**所有软件源**生效。脚本验证数据库签名，将确认过的指纹和软件源写入 `/etc/pacman.conf`，再运行 `pacman -Syu --needed nanodrop/nanodrop-bin`，安装时一并升级系统。以后随 `sudo pacman -Syu` 更新。运行 `sudo bash nanodrop-install.sh --remove` 可以移除软件源配置及专用密钥，保留已安装的程序。

### 构建 Git 版软件包

[nanodrop-git 构建配方](packaging/aur/nanodrop-git/PKGBUILD) 支持 `aarch64` 和 `x86_64`，从 GitHub 获取当前源码，安装桌面启动项、传输进程、Apple ID 助手和 Folio 插件。后台服务和无线共享仍需自行开启。

请先安装 `base-devel` 和 `git`。打包需要 Zig 0.17.1，如果发行版仓库中的 Zig 版本较旧，可以使用同时支持这两种架构的 [AUR 软件包 zig-bin](https://aur.archlinux.org/packages/zig-bin)。请以普通用户身份运行 `makepkg`。

```sh
git clone https://github.com/comi6818/nanodrop.git
cd nanodrop/packaging/aur/nanodrop-git
makepkg -si
```

该配方会重新拉取上游分支。如需构建本地改动，请使用下方的源码构建方式。`nanodrop-bin` 的生成和发布步骤见 [Arch 打包指南](packaging/aur/README.md)。

## 从源码构建

请使用包含 `apple/` 的完整源码。桌面界面使用 [nanoui](https://github.com/justrach/nanoui) 和 Zig 0.17.1。传输进程需要 Python 3.10+ 和 [cryptography 42+](src/drop/requirements.txt)。如果发行版提供的 Zig 版本较旧，请单独安装对应版本。

### Arch Linux 和 Asahi Linux

确认 `zig` 在 `PATH` 中后，在仓库根目录安装依赖，以普通用户身份构建和运行。

```sh
sudo pacman -S --needed base-devel git gtk4 python python-cryptography openssl pkgconf rust
zig build
./zig-out/bin/nanodrop
```

Linux 本机构建默认使用 Rust 1.95+ 和 Cargo 编译 Apple ID 登录助手。已有兼容的 Rust 工具链时可省略 `rust` 包。首次构建会下载 Zig 依赖、[固定版本的 WirDrop 源码](apple/build.py) 和 Cargo 依赖。无需直接登录时，可在干净的源码目录运行 `zig build -Dappleid=false`，跳过登录助手和 Rust 依赖。

| Linux 可选功能 | 额外依赖 |
| --- | --- |
| Asahi AirDrop | [omdrop-awdl](https://github.com/netmojo-systems/omdrop-awdl) 驱动和工具、`iw`、`polkit`。信道建议和可选的离线模式依赖 NetworkManager。 |
| 蓝牙发现与 File Glider | `bluez`、`python-dbus`、`python-gobject`、已启动的蓝牙服务和兼容的蓝牙适配器 |
| 直接登录 Apple ID | 支持普通用户运行的 `podman`、提供 `secret-tool` 的 `libsecret`、已解锁的 Secret Service 密钥环和互联网连接 |
| 后台接收通知 | systemd 用户会话、`libnotify` 和支持操作按钮的桌面通知服务 |

**Arch 打包提示**　建议把 `zig-out/bin/` 的内容一起放在 `/usr/lib/nanodrop/` 等专用目录，再将主程序软链接到 `/usr/bin/`。主程序会从自身所在目录查找 `drop/worker.py`。提供直接登录功能时，请同时分发 `appleid` 和 `WirDrop-LICENSE`，并随包附上 [CREDITS.md](CREDITS.md)。Folio 插件也依赖下文的相对目录结构。

### 其他平台

目前主要在 Apple 芯片的 Linux 设备上开发和测试。其他 Linux 桌面无需 Broadcom 驱动即可使用局域网传输。Windows x64 已通过交叉编译，macOS arm64 仅通过编译器语义检查。这两个平台都尚未完成端到端实机验证。

Linux 和 macOS 通过 `python3` 启动传输进程，Windows 使用 `python`。非 Arch 用户可以在虚拟环境中运行 `python3 -m pip install -r src/drop/requirements.txt`，保持环境激活后启动 Nanodrop。Windows 请将命令中的 `python3` 换成 `python`。Apple 身份验证还需要 OpenSSL 3+ 命令行工具。

## Asahi Linux 上的 AirDrop

1. 打开 Wi-Fi 和蓝牙。在受支持的 Omarchy 环境中，如果看到 **Set Up AirDrop**，点击并检查 `brcmfmac-awdl-dkms` 软件包安装提示。其他发行版请参照 [驱动项目的安装说明](https://github.com/netmojo-systems/omdrop-awdl)，核对内核和硬件支持情况。
2. 点击 **Turn On for 10 Minutes**。无需登录即可测试，先把接收端 Apple 设备的隔空投送设为“所有人（10 分钟）”，保持设备唤醒并靠近电脑。
3. 在 Nanodrop 中点击 **Refresh** 搜索附近设备。从 Apple 设备发往电脑时，在系统分享菜单中选择“隔空投送”，再选择电脑。接收前核对传输请求。

[AirDrop 使用蓝牙发现附近设备](https://support.apple.com/zh-cn/guide/security/sec2261183f4/web)，文件通过 Wi-Fi 直连传输。驱动支持当前信道时，可以保持联网。如果窗口提示信道冲突，可以换一个接入点，或使用 LocalSend。**This Device → Use AirDrop Offline…** 需要你确认后才会暂时断开当前 Wi-Fi 网络，并在结束时尝试重连。这可能会中断互联网和 VPN 连接。

## Apple ID 与隐私

登录 Apple ID 是可选功能。默认的 **Everyone** 模式需要逐次确认接收。设备名称无法证明发送者的身份。

- **在 Linux 上直接登录**　关闭 AirDrop，打开 **Apple ID**，输入账号和密码，按提示完成双重认证。验证通过后点击 **Enable Contacts Only**。该非官方登录流程会向 Apple 申请 AirDrop 身份，并读取 iCloud 通讯录用于本地匹配。Apple 可能拒绝签发或续期。
- **导入已有身份**　通过 **Apple ID → Import AirDrop Identity** 选择自己的身份目录。目录内需有 `validation_record.cms`，以及 `certificate.der` 和 `key.pk8.der`，或 `certificate.pem` 和 `key.pem`。未加密的私钥只能由本人访问，Linux 下权限设为 `0600`。
- **导入通讯录**　可以选择 vCard，或通过 **Import iCloud Contacts…** 使用 [App 专用密码](https://support.apple.com/zh-cn/102654) 读取通讯录。单独导入通讯录无法取得 AirDrop 身份。

直接登录时，Nanodrop 会临时启动本地 Podman 容器完成设备认证。会话凭据由系统密钥环保管，Nanodrop 不保存 Apple 账号密码。请保护 `$XDG_CONFIG_HOME/nanodrop`（通常为 `~/.config/nanodrop`）中的身份文件、联系人哈希以及手动导入的身份目录。不要把它们附在问题报告中。

**Contacts Only** 会关闭局域网、LocalSend 和 File Glider 分享。**Start & Find Contacts** 和 **Refresh** 可能通过蓝牙广播你本人联系方式的短哈希。身份无效或过期时，共享会锁定，直到续期或手动切换到 Everyone。

## 后台接收

打开 **This Device → Background Sharing**，依次点击 **Install Service** 和 **Turn On**。`nanodrop.service` 会在登录桌面时启动。关闭窗口后，可以直接在桌面通知中点击 **Accept** 或 **Decline**。若桌面不支持通知按钮，请打开 Nanodrop 处理请求。

通过身份验证后，**This Device → Receiving** 提供三个默认关闭的选项。

| 设置 | 开启后的行为 |
| --- | --- |
| **Auto-accept my devices** | 仅在验证发送端属于同一 Apple 账号后自动保存文件。 |
| **Allow other Apple IDs** | 允许通讯录之外、通过验证的 Apple 账号看到你的 Apple 身份并发起请求。每次传输仍需确认。 |
| **Keep AirDrop on** | 共享开启时，运行中的 Linux 用户服务会自动续开受支持的 AirDrop 会话。 |

**Pause Sharing** 也会暂停后台接收。服务记录了传输进程的绝对路径，移动或删除安装目录前，请先关闭各传输通道，再依次选择 **Turn Off → Uninstall Service**。

## Folio 右键分享

本地构建完成后，在仓库根目录执行一次以下命令。如果软件包已经安装了插件，可以跳过这一步。

```sh
plugins="${XDG_DATA_HOME:-$HOME/.local/share}/folio/plugins"
mkdir -p "$plugins"
ln -sT "$PWD/zig-out/bin/folio/nanodrop" "$plugins/nanodrop"
```

在 Folio 中按 **F5**，选中一个或多个文件，右键选择 **Share → Nanodrop…**。文件会出现在待发送列表中，选择接收设备后才会发送。请保留软链接指向的构建目录。系统软件包可以把 `/usr/share/folio/plugins/nanodrop` 链接到安装目录中的 `folio/nanodrop`。

## 常见问题

- **搜不到设备**　检查双方可见性。Asahi 用户可以运行 `iw dev` 和 `/usr/lib/omdrop/omdrop-discoverable status --json` 查看状态。若自行管理 AWDL 或 OWL 接口，可将 `NANODROP_AWDL` 设为接口名。该接口需要链路本地 IPv6 地址。
- **能看到设备但接收失败**　检查防火墙。可选的 UFW 规则允许 `awdl0` 上链路本地 IPv6 地址之间的 TCP `8771` 流量。设备发现使用 mDNS 和 UDP `5353`。
- **没有后台通知**　运行 `systemctl --user status nanodrop.service`，检查桌面通知权限和共享是否已暂停。要自定义设备名或接收目录，请在安装服务前设置 `NANODROP_NAME` 或 `NANODROP_DOWNLOADS`。

## 开发与测试

```sh
zig build test
python3 -B -m unittest discover -s src/drop
```

界面测试在离屏环境中运行，协议测试使用本地对端和生成的测试身份。测试通过无法保证特定 Apple 设备和系统版本的兼容性。反馈问题时，请提供系统版本、Wi-Fi 芯片和信道、传输方向和完整报错，并隐去个人信息。

感谢 NekoDrop、WirDrop、omdrop-awdl 等项目。完整列表见 [致谢](CREDITS.md)。

## 许可证

Nanodrop 采用 [GNU Affero 通用公共许可证第 3 版](LICENSE.txt)（`AGPL-3.0-only`）。[源代码](https://github.com/comi6818/nanodrop)托管在 GitHub，第三方组件保留各自的许可证。
