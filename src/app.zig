const std = @import("std");
const builtin = @import("builtin");
const nano = @import("nanoui");
const ui = nano.ui;
const net = @import("engine.zig");
const String = []const u8;
const alloc = std.heap.c_allocator;
const widgets = @import("widgets.zig");
const panel = widgets.panel;
const title = widgets.title;
const note = widgets.note;
const button = widgets.button;
const ghost = widgets.ghost;

pub const State = struct {
    engine: ?*net.Engine = null,
    data: net.Snapshot = .{},
    files: []const String = &.{},
    selection_id: u64 = 0,
    address: ui.TextBuffer = .{},
    account: bool = false,
    contacts_tab: bool = false,
    email: ui.TextBuffer = .{},
    password: ui.TextBuffer = .{},
    china: bool = false,
    secret_id: usize = 0,
    details: bool = false,
    credits: bool = false,
    confirm_direct: bool = false,
    adding: bool = false,
    picking: bool = false,
    purpose: Pick = .files,
    message: String = "",

    pub fn deinit(s: *State) void {
        s.clear();
        s.address.deinit();
        s.email.deinit();
        s.clearPassword();
        s.password.deinit();
    }

    fn clearPassword(s: *State) void {
        std.crypto.secureZero(u8, s.password.buf.allocatedSlice());
        s.password.clear();
        s.password.last_id = 0;
        s.secret_id +%= 1;
    }

    fn closeAccount(s: *State) void {
        s.account = false;
        s.contacts_tab = false;
        if (s.data.apple != .off) s.command(.{ .action = "apple_cancel" });
        s.email.clear();
        s.clearPassword();
        s.command(.{ .action = "icloud_cancel" });
    }

    pub fn closed(ctx: *anyopaque, _: *nano.Window) void {
        const s: *State = @ptrCast(@alignCast(ctx));
        if (s.engine) |e| e.window = null;
    }

    fn clear(s: *State) void {
        for (s.files) |p| alloc.free(p);
        alloc.free(s.files);
        s.files = &.{};
    }

    const Pick = enum { files, identity, vcard };

    fn pick(s: *State, purpose: Pick) void {
        if (s.picking) return;
        const e = s.engine orelse return;
        if (e.offline) return;
        s.picking = true;
        s.purpose = purpose;
        if (builtin.os.tag == .macos) {
            nano.App.soon(s, choose);
        } else if (!nano.App.onMain(s, choose)) s.picking = false;
    }

    fn choose(ctx: ?*anyopaque) callconv(.c) void {
        const s: *State = @ptrCast(@alignCast(ctx.?));
        defer s.picking = false;
        const e = s.engine orelse return;
        const window = e.window orelse return;
        defer if (e.window) |w| w.redraw();
        const opts: nano.dialog.OpenOptions = switch (s.purpose) {
            .files => .{ .multiple = true, .title = "Choose Files to Send" },
            .identity => .{ .title = "Choose Apple AirDrop Identity Folder", .files = false, .directories = true },
            .vcard => .{ .title = "Choose Contacts", .extensions = &.{"vcf"} },
        };
        const result = if (@hasDecl(nano.dialog, "openForWindow"))
            nano.dialog.openForWindow(alloc, window, opts)
        else
            nano.dialog.open(alloc, opts);
        if (result catch {
            s.message = "Could not open the file picker.";
            return;
        }) |paths| {
            if (s.purpose != .files) {
                defer alloc.free(paths);
                defer for (paths) |path| alloc.free(path);
                if (paths.len > 0) s.command(.{ .action = if (s.purpose == .identity) @as(String, "contacts_import") else "contacts_card", .path = paths[0] });
                return;
            }
            s.clear();
            s.files = paths;
            s.message = "";
        }
    }

    fn drop(s: *State, urls: []const String) !void {
        if (urls.len == 0) return error.NoFiles;
        const paths = try alloc.alloc(String, urls.len);
        var saved: usize = 0;
        errdefer {
            for (paths[0..saved]) |p| alloc.free(p);
            alloc.free(paths);
        }
        for (urls, paths) |url, *p| {
            if (!std.mem.startsWith(u8, url, "file:///")) return error.NotLocal;
            const offset = if (builtin.os.tag == .windows) 8 else 7;
            const str = try alloc.dupe(u8, url[offset..]);
            defer alloc.free(str);
            const path = std.Uri.percentDecodeInPlace(str);
            if (!std.unicode.utf8ValidateSlice(path) or std.mem.indexOfScalar(u8, path, 0) != null) return error.InvalidPath;
            p.* = try alloc.dupe(u8, path);
            saved += 1;
        }
        s.clear();
        s.files = paths;
        s.message = "";
    }

    fn command(s: *State, value: anytype) void {
        s.message = "";
        const e = s.engine orelse return;
        e.command(value) catch {
            s.message = "Transfer service busy. Try again.";
        };
    }

    pub fn view(s: *State, c: *ui.Context) void {
        if (s.engine) |engine| s.data = engine.snapshot();
        const d = s.data;
        const compact = c.size.w < 510;
        const busy = if (d.job) |j| j.active() else false;
        const sharing = d.bluetooth.state != .none and d.bluetooth.state != .off;
        if (!busy and !sharing and d.selection_id != 0 and d.selection_id != s.selection_id) {
            s.selection_id = d.selection_id;
            if (s.account) s.closeAccount();
            s.credits = false;
            s.details = false;
            s.adding = false;
            if (d.job) |job| s.command(.{ .action = "dismiss", .token = job.token });
            if (d.service != .none) s.command(.{ .action = "selection_consumed", .serial = d.selection_id });
            s.drop(d.selection) catch {
                s.message = "Could not load the selected files.";
            };
        }
        const dark = c.theme.dark;
        c.theme.muted = .hex(if (dark) 0xb4b6c0 else 0x595d69);
        c.theme.accent = .hex(if (dark) 0x87c5ff else 0x0063ce);
        c.theme.accent_hover = .hex(if (dark) 0xadd9ff else 0x0057bb);
        c.theme.accent_text = if (dark) .hex(0x0a223b) else .white;
        c.focus_ring = .{ .color = c.theme.accent };
        if (c.shortcut(.{ .cmd = true, .key = 'o' }) and !busy and !sharing) s.pick(.files);
        if (c.shortcut(.{ .cmd = true, .key = 'r' }) and d.visible) s.command(.{ .action = "refresh" });
        if (d.radio != .ready or !d.direct or d.mobile or busy or s.account or !s.details or !d.visible) s.confirm_direct = false;
        if (c.shortcut(.{ .key = ui.Shortcut.escape })) {
            s.adding = false;
            s.confirm_direct = false;
            if (s.credits) s.credits = false else s.details = false;
            if (s.account) s.closeAccount();
        }
        const root = ui.div(c).column().sizeFull().scrollY().itemsCenter().bg(c.theme.background);
        defer root.end();
        if (!busy and !sharing) {
            c.acceptDrop(root.index);
            if (c.dropAt(root.index)) |payload| {
                s.drop(payload.urls) catch {
                    s.message = "Drop local files only.";
                };
            }
        }
        const content = ui.div(c).column().wFull().maxW(750).p(if (compact) 16 else 28).gap(18);
        defer content.end();
        {
            const header = ui.div(c).row().itemsCenter().wFull().wrapRows(6).gap(8);
            defer header.end();
            const identity = ui.div(c).column().grow().gap(4);
            ui.text(c, if (s.credits) "Credits" else if (s.account) "Apple ID" else "Nanodrop", .{ .size = if (compact) 21 else 26, .weight = .bold, .tracking = -0.6 });
            const status: String = if (d.fatal.len > 0) "Service unavailable" else if (d.name.len == 0) "Starting…" else if (d.contacts == .locked) "Contacts Only · Locked" else if (!d.visible) "Sharing paused" else if (sharing) "Bluetooth" else if (d.other_accounts) "Verified Apple IDs" else if (d.contacts == .verified) "Contacts Only" else if (d.awdl.len > 0 or d.radio == .active) (if (d.lan) "AirDrop + LAN" else "AirDrop") else "Local network";
            ui.text(c, if (d.visible) c.print("{s}  ·  {s}", .{ d.name, status }) else status, .{ .size = 13, .color = c.theme.muted, .wrap = true });
            identity.end();
            if (s.credits) {
                if (button(c, "Done", false)) s.credits = false;
            } else if (s.account) {
                if (button(c, "Done", false)) s.closeAccount();
            } else {
                if (!busy and d.fatal.len == 0 and ghost(c, "Apple ID")) {
                    s.account = true;
                    s.details = false;
                    s.adding = false;
                }
                if (button(c, if (s.details) "Hide Details" else "This Device", false)) s.details = !s.details;
            }
        }
        if (d.service == .disconnected) {
            s.background(c, false);
            return;
        }
        if (d.fatal.len > 0) {
            note(c, d.fatal);
            return;
        }
        if (d.job) |job| s.transfer(c, job);
        if (s.credits) {
            if (widgets.credits(c)) |repo| s.command(.{ .action = "credit", .repo = repo });
            return;
        }
        if (s.account) {
            if (d.service_message.len > 0) note(c, d.service_message);
            if (s.message.len > 0) note(c, s.message);
            if (d.notice.len > 0) note(c, d.notice);
            if (d.apple != .off and !busy) {
                if (!s.contacts_tab) s.appleID(c);
                if (d.apple != .idle) return;
                if (ghost(c, if (s.contacts_tab) "Back to AirDrop Identity" else "Import iCloud Contacts…")) {
                    s.clearPassword();
                    s.contacts_tab = !s.contacts_tab;
                    if (!s.contacts_tab) s.command(.{ .action = "icloud_cancel" });
                    return;
                }
            }
            if (!s.contacts_tab) s.privacy(c, busy);
            if (!busy and (s.contacts_tab or d.apple == .off)) s.signIn(c);
            return;
        }
        const native = d.radio != .none and (d.awdl.len == 0 or std.mem.eql(u8, d.awdl, "awdl0"));
        if (s.confirm_direct and s.details and d.contacts != .locked) {
            if (widgets.direct(c, &s.confirm_direct)) s.command(.{ .action = "radio_direct" });
            return;
        }
        if (s.details or d.contacts == .locked) s.privacy(c, busy);
        if (s.details and d.contacts == .verified and !busy) {
            if (widgets.receiving(c, d)) |choice| s.command(choice);
        }
        if (s.details and d.service != .none) s.background(c, busy);
        if (s.details) s.device(c, busy);
        if (s.message.len > 0) note(c, s.message);
        if (d.notice.len > 0) note(c, d.notice);
        if (d.warning.len > 0) note(c, d.warning);
        if (busy or d.contacts == .locked) return;
        if (!d.visible and d.name.len > 0) {
            const paused = panel(c).itemsCenter().py(38);
            defer paused.end();
            title(c, "Sharing is paused");
            note(c, "Resume to find devices and receive requests.");
            if (button(c, "Resume Sharing", true)) s.command(.{ .action = "resume" });
            return;
        }
        if (native and !sharing and !d.channel_blocked) s.airdrop(c);
        if (d.contacts == .everyone and d.bluetooth.state != .none) {
            if (widgets.bluetooth(c, d, s.files.len)) |action| {
                if (action == .choose) s.pick(.files) else if (action == .bluetooth_start) {
                    s.command(.{ .action = @tagName(action), .paths = s.files });
                } else s.command(.{ .action = @tagName(action), .token = d.bluetooth.token });
            }
            if (sharing) return;
        }
        if (native and d.channel_blocked) s.airdrop(c);
        s.selection(c);
        if (native and d.contacts == .verified and d.awdl.len == 0 and d.radio != .active) return;
        {
            const row = ui.div(c).row().itemsCenter().wFull().wrapRows(6).gap(6);
            defer row.end();
            const heading = ui.div(c).grow();
            title(c, if (compact) "Nearby" else "Nearby Devices");
            heading.end();
            if (ghost(c, "Refresh")) s.command(.{ .action = "refresh" });
            if (d.contacts == .everyone and button(c, if (s.adding) "Close" else "Add by IP", false)) {
                s.adding = !s.adding;
                if (s.adding) s.address.focus();
            }
        }
        if (s.adding and d.contacts == .everyone) {
            const manual = panel(c);
            defer manual.end();
            note(c, "Enter the address shown under This Device on the other computer.");
            const row = ui.div(c).row().wFull().gap(8).itemsCenter();
            defer row.end();
            const result = ui.textField(c, &s.address, .{ .width = .fill, .placeholder = "192.168.1.5:8770", .label = "Device address" });
            if (button(c, "Connect", true) or result.submitted) {
                s.command(.{ .action = "connect", .address = s.address.text() });
            }
        }
        if (d.peers.len == 0) {
            const empty = panel(c).gap(6);
            defer empty.end();
            ui.text(c, "No devices found", .{ .weight = .semibold, .size = 15 });
            note(c, if (d.contacts == .verified) "Turn on AirDrop on both devices. Only verified contacts and your own devices appear." else if (d.awdl.len > 0) "Open AirDrop and select Everyone for 10 Minutes, or open Nanodrop on the same Wi-Fi." else "Open Nanodrop on another computer on the same Wi-Fi.");
        } else {
            for (d.peers) |p| {
                ui.key(c, p.key);
                const row = panel(c).row().itemsCenter();
                defer row.end();
                const info = ui.div(c).column().grow().gap(5);
                ui.text(c, p.name, .{ .weight = .semibold, .size = 16, .wrap = true });
                note(c, if (p.awdl) "AirDrop" else if (p.mobile) "LocalSend · HTTPS" else c.print("Verify code  {s}", .{p.code}));
                info.end();
                if (ui.button(c, "Send", .{ .focusable = true, .variant = .primary, .disabled = s.files.len == 0 }).clicked) {
                    s.command(.{ .action = "send", .key = p.key, .paths = s.files });
                }
            }
        }
        if (native and d.radio == .ready and d.radio_message.len > 0) return;
        if (!native and d.awdl.len == 0) {
            note(c, if (d.contacts == .verified) "Contacts Only requires an active AWDL interface." else "Apple AirDrop needs AWDL. For iPhone or Android on this Wi-Fi, use LocalSend.");
        }
        if (d.contacts == .everyone and widgets.localSend(c, d)) s.command(.{ .action = "mobile" });
    }

    fn airdrop(s: *State, c: *ui.Context) void {
        const d = s.data;
        const box = panel(c);
        defer box.end();
        {
            const row = ui.div(c).row().wFull().itemsCenter().wrapRows(6).gap(8);
            defer row.end();
            const heading = ui.div(c).grow();
            title(c, if (d.radio == .active and d.keep_airdrop and d.service == .running) "AirDrop · Background" else if (d.radio == .active) c.print("AirDrop · {d} min left", .{d.minutes}) else if (d.external_awdl) "Apple AirDrop · OWL" else "Apple AirDrop");
            heading.end();
            switch (d.radio) {
                .setup => if (button(c, "Set Up AirDrop", false)) s.command(.{ .action = "radio_install" }),
                .ready => if (d.channel_blocked) {
                    if (ghost(c, "Refresh")) s.command(.{ .action = "refresh" });
                    if (d.wifi_settings and button(c, "Wi-Fi Settings…", false)) s.command(.{ .action = "wifi_settings" });
                } else if (widgets.startAirDrop(c, d)) |find| s.command(.{ .action = "radio_start", .find_contacts = find }),
                .active => if (button(c, "Turn Off AirDrop", false)) s.command(.{ .action = "radio_stop" }),
                .starting => if (ghost(c, "Cancel")) s.command(.{ .action = "radio_stop" }),
                else => {},
            }
        }
        if (widgets.firewall(c, d)) |action| s.command(.{ .action = action });
        if (d.radio == .ready and d.radio_message.len > 0) {
            note(c, d.radio_message);
            if (d.wifi_hint.len > 0) note(c, d.wifi_hint);
            if (d.contacts == .everyone and d.awdl.len == 0 and widgets.localSend(c, d)) s.command(.{ .action = "mobile" });
            return;
        }
        widgets.radioStatus(c, d);
        if (d.radio_message.len > 0) note(c, d.radio_message);
    }

    fn appleID(s: *State, c: *ui.Context) void {
        const d = s.data;
        const box = panel(c);
        defer box.end();
        title(c, if (d.apple == .code) "Verification Code" else if (d.signed_in) "Apple ID · Signed In" else "Sign In for AirDrop");
        if (d.apple_error.len > 0) note(c, d.apple_error);
        if (d.radio == .starting or d.radio == .active or d.radio == .stopping) return note(c, "Turn off AirDrop before changing accounts.");
        switch (d.apple) {
            .idle, .code => {
                if (d.signed_in) {
                    note(c, "Nanodrop renews your identity while running. Signing out removes this session and switches sharing to Everyone.");
                    if (button(c, "Renew Identity", false)) s.command(.{ .action = "apple_renew" });
                    return;
                }
                const verify = d.apple == .code;
                if (verify) {
                    note(c, if (d.code_sent) "Enter the six-digit code from your trusted device or text message." else "Apple requested two-factor authentication but could not send a code. Get a verification code from a trusted device or cancel and try again.");
                } else {
                    note(c, "This unofficial client requests an AirDrop certificate and reads iCloud contacts to match them locally. Podman handles device authentication. Your keyring stores the session, never your password.");
                    const user = ui.textField(c, &s.email, .{ .width = .fill, .placeholder = "Apple Account", .label = "Apple Account" });
                    if (user.submitted) s.password.focus();
                }
                ui.key(c, c.print("apple-{d}", .{s.secret_id}));
                const label: String = if (verify) "Six-digit code" else "Apple Account password";
                const input = ui.textField(c, &s.password, .{ .width = .fill, .password = true, .placeholder = label, .label = label });
                if (button(c, if (verify) "Verify" else "Sign In", true) or input.submitted) {
                    if (verify) s.command(.{ .action = "apple_code", .code = s.password.text() }) else s.command(.{ .action = "apple_login", .email = s.email.text(), .password = s.password.text() });
                    s.clearPassword();
                }
                if (!verify) return;
            },
            .ready => {
                note(c, "Apple identity verified. Enabling Contacts Only replaces your identity and contact list, and turns off LAN and LocalSend.");
                if (button(c, "Enable Contacts Only", true)) s.command(.{ .action = "apple_use" });
            },
            .preparing => note(c, "Starting the local Podman container. The first download may take a few minutes…"),
            .signing => note(c, "Signing in with Apple…"),
            .issuing => note(c, "Waiting for Apple to issue your certificate. This may take several minutes…"),
            .renewing => return note(c, "Renewing your AirDrop identity…"),
            .stopping => return note(c, "Ending sign-in…"),
            .off => unreachable,
        }
        if (ghost(c, "Cancel")) {
            s.clearPassword();
            s.command(.{ .action = "apple_cancel" });
        }
    }

    fn signIn(s: *State, c: *ui.Context) void {
        const d = s.data;
        const box = panel(c);
        defer box.end();
        title(c, if (d.using_icloud) "iCloud Contacts · In Use" else "iCloud Contacts");
        if (d.service == .running and !d.icloud_supported) {
            note(c, "The background service needs an update. Turn Background Sharing off and on in This Device, then reopen Apple ID.");
            return;
        }
        if (d.importing) {
            note(c, "Signing in and reading iCloud Contacts…");
            if (button(c, "Cancel", false)) s.command(.{ .action = "icloud_cancel" });
            return;
        }
        if (d.imported) {
            note(c, if (d.contacts == .verified) "Contacts ready. Replace the current list with these email and phone number hashes?" else "Contacts ready. Import an AirDrop identity above to use them. Done discards this import.");
            const actions = ui.div(c).row().wFull().itemsCenter().wrapRows(6).gap(6);
            defer actions.end();
            if (d.contacts == .verified and d.radio != .active and d.radio != .starting and d.radio != .stopping and button(c, "Use iCloud Contacts", true)) s.command(.{ .action = "contacts_cloud" });
            if (ghost(c, "Discard")) s.command(.{ .action = "icloud_cancel" });
            return;
        }
        note(c, "Sign in to import contacts once. Use an app-specific password from account.apple.com, never your Apple ID password. Nanodrop does not save it.");
        const user = ui.textField(c, &s.email, .{ .width = .fill, .placeholder = "Apple ID email address", .label = "Apple ID email address" });
        if (user.submitted) s.password.focus();
        ui.key(c, c.print("app-password-{d}", .{s.secret_id}));
        const secret = ui.textField(c, &s.password, .{ .width = .fill, .password = true, .placeholder = "App-specific password", .label = "App-specific password" });
        if (d.icloud_error.len > 0) note(c, d.icloud_error);
        {
            const buttons = ui.div(c).row().wFull().itemsCenter().wrapRows(6).gap(6);
            defer buttons.end();
            if (button(c, "Sign In", true) or secret.submitted) {
                s.command(.{ .action = "icloud_login", .email = s.email.text(), .password = s.password.text(), .china = s.china });
                s.clearPassword();
            }
            if (button(c, if (s.china) "Region · China mainland" else "Region · Global", false)) s.china = !s.china;
            if (ghost(c, "Create App Password")) s.command(.{ .action = "apple_account" });
        }
        if (d.using_icloud and d.radio != .active and d.radio != .starting and d.radio != .stopping) {
            note(c, "Sign in again to update the list. Removing it limits requests to your own devices.");
            if (button(c, "Remove iCloud Contacts", false)) s.command(.{ .action = "contacts_clear" });
        }
    }

    fn privacy(s: *State, c: *ui.Context, busy: bool) void {
        const d = s.data;
        const box = panel(c);
        defer box.end();
        title(c, if (d.contacts == .everyone) "AirDrop Identity" else if (d.contacts == .locked) "Contacts Only · Locked" else if (d.other_accounts) "Apple ID · Verified" else "Contacts Only · Verified");
        note(c, switch (d.contacts) {
            .everyone => if (s.account) "You can import an identity from a Mac or Nekodrop. Contacts Only turns off LAN and LocalSend." else "Open Apple ID or import an identity to limit sharing to contacts. This turns off LAN and LocalSend.",
            .verified => if (d.other_accounts) "Nearby devices with a verified Apple ID can request files. LAN and LocalSend are off." else if (d.has_contacts) "Your Apple devices and matching contacts can request files. LAN and LocalSend are off." else "Only your Apple devices can request files. Choose a vCard to allow contacts.",
            .locked => "Sharing is blocked. Reload your Apple identity or switch to Everyone.",
        });
        if (d.contact_error.len > 0) note(c, d.contact_error);
        if (busy) return;
        if (d.radio == .starting or d.radio == .active or d.radio == .stopping) {
            note(c, "Turn off AirDrop before changing visibility.");
            return;
        }
        const row = ui.div(c).row().wFull().itemsCenter().wrapRows(6).gap(6);
        defer row.end();
        if (d.contacts == .verified) {
            if (button(c, "Choose vCard", false)) s.pick(.vcard);
        } else if (!d.signed_in and button(c, if (s.account) "Import AirDrop Identity" else if (d.contacts == .locked) "Choose Identity" else "Use Contacts Only", false)) s.pick(.identity);
        if (d.contacts != .everyone) {
            if (ghost(c, "Reload Identity")) s.command(.{ .action = "contacts_reload" });
            if (ghost(c, if (d.signed_in) "Sign Out and Use Everyone" else "Use Everyone")) s.command(.{ .action = "contacts_off" });
        }
    }

    fn device(s: *State, c: *ui.Context, busy: bool) void {
        const d = s.data;
        const box = panel(c);
        defer box.end();
        if (d.visible and d.contacts == .everyone) {
            if (d.ip.len > 0) ui.text(c, c.print("{s}:{d}", .{ d.ip, d.port }), .{ .mono = true, .size = 17, .weight = .semibold });
            note(c, c.print("Your code  {s}   ·   Check it on the sender before sharing.", .{d.code}));
            if (d.asahi.len > 0) note(c, c.print("Asahi Linux · {s}", .{d.asahi}));
            if (d.awdl.len > 0) {
                note(c, c.print("AirDrop on {s} · Everyone mode. Refresh to find nearby devices.", .{d.awdl}));
            } else if (d.radio == .none) {
                note(c, "For Apple devices, enable awdl0 or an OWL interface with link-local IPv6, then refresh. Regular Wi-Fi works between Nanodrop devices.");
            }
        }
        if (d.directory.len > 0) note(c, c.print("Received files   {s}", .{d.directory}));
        const row = ui.div(c).row().gap(6).wFull().wrapRows(6);
        defer row.end();
        if (button(c, "Open Folder", false)) s.command(.{ .action = "open" });
        if (!busy and d.visible and ghost(c, "Pause Sharing")) s.command(.{ .action = "pause" });
        if (ghost(c, "Credits")) s.credits = true;
        if (!busy and d.visible and !d.mobile and d.contacts != .locked and d.direct and d.radio == .ready and
            ghost(c, "Use AirDrop Offline…")) s.confirm_direct = true;
    }

    fn background(s: *State, c: *ui.Context, busy: bool) void {
        if (widgets.background(c, s.data, busy)) |action| s.command(.{ .action = action });
    }

    fn selection(s: *State, c: *ui.Context) void {
        const hovered = c.input.drag_over != null;
        const area = panel(c).itemsCenter().py(24).gap(11);
        defer area.end();
        if (hovered) _ = area.border(c.theme.accent).borderW(2);
        if (s.files.len == 0) {
            widgets.signal(c);
            ui.text(c, if (hovered) "Release to add files" else "Drop files here", .{ .size = 21, .weight = .semibold, .tracking = -0.35 });
            if (button(c, "Choose Files", true)) s.pick(.files);
        } else {
            title(c, if (s.files.len == 1) "Ready to send" else c.print("{d} files ready to send", .{s.files.len}));
            for (s.files) |path| ui.text(c, c.print("{s}", .{std.fs.path.basename(path)}), .{ .wrap = true });
            const row = ui.div(c).row().gap(8);
            defer row.end();
            if (button(c, "Change Files", false)) s.pick(.files);
            if (ghost(c, "Clear")) {
                s.clear();
                s.message = "";
            }
        }
    }

    fn transfer(s: *State, c: *ui.Context, j: net.Job) void {
        ui.key(c, j.token);
        const box = panel(c);
        defer box.end();
        const heading: String = switch (j.phase) {
            .ask => "Receive files?",
            .waiting => "Waiting for approval",
            .receiving => "Receiving",
            .sending => "Sending",
            .received => "Files received",
            .sent => "Files sent",
            .declined => "Request declined",
            .expired => "Request expired",
            .cancelled => "Transfer cancelled",
            .@"error" => "Transfer failed",
        };
        title(c, heading);
        note(c, if (j.address.len > 0) c.print("{s}  ·  {s}", .{ j.peer, j.address }) else j.peer);
        if (j.phase == .ask) note(c, if (s.data.contacts == .verified) "Apple account verified. The device name is self-reported." else "The sender’s name is unverified. Accept only files you expect.");
        for (j.files) |name| ui.text(c, name, .{ .size = 15, .weight = .medium, .wrap = true });
        if (j.phase == .receiving or j.phase == .sending) {
            if (j.total > 0) {
                const fraction = @as(f32, @floatFromInt(j.done)) / @as(f32, @floatFromInt(j.total));
                ui.progress(c, @min(1, fraction), .fill);
                note(c, c.print("{d:.0}%  ·  {Bi:.1} of {Bi:.1}", .{ 100 * fraction, j.done, j.total }));
            } else note(c, c.print("{Bi:.1} transferred", .{j.done}));
        } else if (j.total > 0) note(c, c.print("{Bi:.1}", .{j.total}));
        if (j.phase == .@"error") note(c, j.detail);
        if (j.phase == .received) note(c, c.print("Saved as {s} in {s}", .{ j.detail, s.data.directory }));
        const actions = ui.div(c).row().gap(8).wFull().wrapRows(6);
        defer actions.end();
        if (j.phase == .ask) {
            if (button(c, "Decline", false)) s.command(.{ .action = "decline", .token = j.token });
            if (button(c, "Accept", true)) s.command(.{ .action = "accept", .token = j.token });
        } else if (j.active()) {
            if (button(c, "Cancel", false)) s.command(.{ .action = "cancel", .token = j.token });
        } else {
            if (j.phase == .received and button(c, "Open Folder", true)) s.command(.{ .action = "open" });
            if (button(c, "Done", false)) {
                if (j.phase == .sent) s.clear();
                s.command(.{ .action = "dismiss", .token = j.token });
            }
        }
    }
};
