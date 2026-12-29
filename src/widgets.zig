const std = @import("std");
const ui = @import("nanoui").ui;
const String = []const u8;

pub fn panel(c: *ui.Context) ui.Div {
    return ui.div(c).column().wFull().p(if (c.size.w < 510) 14 else 20).gap(10).rounded(18).bg(c.theme.surface);
}

pub fn title(c: *ui.Context, text: String) void {
    ui.text(c, text, .{ .size = 18, .weight = .semibold, .tracking = -0.25, .wrap = true });
}

pub fn note(c: *ui.Context, text: String) void {
    ui.text(c, text, .{ .size = 14, .leading = 1.22, .wrap = true, .color = c.theme.muted });
}

pub fn button(c: *ui.Context, text: String, primary: bool) bool {
    return ui.button(c, text, .{ .variant = if (primary) .primary else .secondary, .size = if (primary) 15 else 14, .focusable = true }).clicked;
}

pub fn ghost(c: *ui.Context, text: String) bool {
    return ui.button(c, text, .{ .variant = .ghost, .focusable = true }).clicked;
}

const Snapshot = @import("engine.zig").Snapshot;
const Preference = struct { action: String, enabled: bool };

pub fn receiving(c: *ui.Context, d: Snapshot) ?Preference {
    const box = panel(c);
    defer box.end();
    title(c, "Receiving");
    var auto = d.auto_accept;
    if (ui.toggle(c, "Auto-accept my devices", &auto)) return .{ .action = "auto_accept", .enabled = auto };
    note(c, "Save files without asking only when both devices have the same verified Apple ID.");
    var others = d.other_accounts;
    if (ui.toggle(c, "Allow other Apple IDs", &others)) return .{ .action = "other_accounts", .enabled = others };
    note(c, "Also let people outside your contacts see your Apple identity and request files. You approve each transfer.");
    if (d.service == .running and (d.keep_airdrop or d.radio != .none)) {
        var keep = d.keep_airdrop;
        if (ui.toggle(c, "Keep AirDrop on", &keep)) return .{ .action = "keep_airdrop", .enabled = keep };
        note(c, "Start at sign-in and renew AirDrop while sharing is on. Pause sharing to stop receiving.");
    }
    return null;
}

pub fn background(c: *ui.Context, d: Snapshot, busy: bool) ?String {
    const box = panel(c);
    defer box.end();
    title(c, switch (d.service) {
        .running => "Background Sharing · On",
        .off => "Background Sharing · Off",
        else => "Background Sharing",
    });
    note(c, switch (d.service) {
        .available => "Install a service for your Linux account. It stays off until you turn it on.",
        .off => "Turn on to start at sign-in and review requests in desktop notifications.",
        .running => if (d.visible) "Starts at sign-in. Accept or decline requests in notifications, even with Nanodrop closed." else "Sharing is paused, including in the background.",
        .failed => "The service is enabled but has stopped. Restart it or turn it off.",
        .unavailable => "Background sharing is unavailable. Keep this window open to receive files.",
        .disconnected => "The background service is unreachable.",
        .none => unreachable,
    });
    if (d.service_message.len > 0) note(c, d.service_message);
    if (busy) return null;
    const switching = d.service == .running or d.service == .off or d.service == .failed;
    const radio_busy = d.radio == .active or d.radio == .starting or d.radio == .stopping;
    if (switching and (d.mobile or radio_busy)) {
        note(c, "Turn off AirDrop and LocalSend before switching services.");
        return null;
    }
    const row = ui.div(c).row().wFull().itemsCenter().wrapRows(6).gap(6);
    defer row.end();
    switch (d.service) {
        .available => if (button(c, "Install Service", false)) return "service_install",
        .off => {
            if (button(c, "Turn On", true)) return "service_on";
            if (ghost(c, "Uninstall Service")) return "service_remove";
        },
        .running => if (button(c, "Turn Off", false)) return "service_off",
        .failed => {
            if (button(c, "Restart Service", false)) return "service_on";
            if (ghost(c, "Turn Off")) return "service_off";
        },
        .disconnected => if (button(c, "Reconnect", false)) return "service_retry",
        .unavailable, .none => {},
    }
    return null;
}

pub fn localSend(c: *ui.Context, d: @import("engine.zig").Snapshot) bool {
    const mobile = ui.div(c).row().wFull().itemsCenter().wrapRows(6).gap(8);
    defer mobile.end();
    const toggle = button(c, if (d.mobile) "Turn Off LocalSend" else "Enable LocalSend", false);
    if (d.mobile) note(c, "Open LocalSend on your phone with encryption enabled.") else if (d.radio_message.len > 0) note(c, "Use LocalSend on both devices over this Wi-Fi.");
    return toggle;
}

const BluetoothAction = enum { choose, bluetooth_start, bluetooth_stop, bluetooth_allow };

pub fn bluetooth(c: *ui.Context, d: @import("engine.zig").Snapshot, count: usize) ?BluetoothAction {
    const b = d.bluetooth;
    const box = panel(c);
    defer box.end();
    {
        const row = ui.div(c).row().wFull().itemsCenter().wrapRows(6).gap(8);
        defer row.end();
        const heading = ui.div(c).grow();
        title(c, switch (b.state) {
            .starting => "Starting Bluetooth…",
            .waiting => "Waiting for File Glider",
            .confirm => "Allow this device?",
            .connected => "Bluetooth connected",
            else => "Bluetooth",
        });
        heading.end();
        if (b.state == .off) {
            if (count == 0 and d.channel_blocked and ghost(c, "Choose Files…")) return .choose;
            if (button(c, if (count == 0) "Receive via Bluetooth" else "Share via Bluetooth", d.channel_blocked or count > 0)) return .bluetooth_start;
        } else {
            if (button(c, if (b.state == .confirm) "Decline" else "Stop Sharing", false)) return .bluetooth_stop;
            if (b.state == .confirm and button(c, "Allow", true)) return .bluetooth_allow;
        }
    }
    switch (b.state) {
        .off => note(c, if (count == 0) "Use File Glider on iPhone without Wi-Fi. To send, choose files first." else "Open the selected files in File Glider on iPhone. No Wi-Fi needed."),
        .waiting => note(c, "In File Glider on iPhone, select Nanodrop and pair over Bluetooth. Waiting for up to 10 minutes."),
        .confirm => note(c, c.print("{s} wants to connect. Allow only if you just selected Nanodrop in File Glider.", .{b.peer})),
        .connected => note(c, c.print("{s}  ·  Add a file in File Glider to send it here. Stop sharing to change your selection.", .{b.peer})),
        else => {},
    }
    if (b.state != .off) {
        if (b.files.len == 0) note(c, "Receive only. Each incoming file needs approval.") else note(c, "The connected device can open these files in File Glider.");
        for (b.files) |name| ui.text(c, name, .{ .wrap = true, .weight = .medium });
    }
    return null;
}

pub fn direct(c: *ui.Context, confirm: *bool) bool {
    const box = panel(c);
    defer box.end();
    title(c, "Temporarily leave this Wi-Fi network?");
    note(c, "Internet, VPN and LAN connections may drop. Wi-Fi stays on for a 10-minute AirDrop session. Nanodrop will try to rejoin afterward unless you switch networks.");
    const row = ui.div(c).row().wFull().itemsCenter().wrapRows(6).gap(8);
    defer row.end();
    const start = button(c, "Disconnect and Start", true);
    if (start or ghost(c, "Cancel")) confirm.* = false;
    return start;
}

pub fn startAirDrop(c: *ui.Context, d: @import("engine.zig").Snapshot) ?bool {
    if (button(c, "Turn On for 10 Minutes", false)) return false;
    if (d.contacts == .verified and button(c, "Start & Find Contacts", true)) return true;
    return null;
}

pub fn radioStatus(c: *ui.Context, d: @import("engine.zig").Snapshot) void {
    if (d.radio == .ready or d.radio == .active) {
        if (d.external_awdl) {
            note(c, "Using the OWL adapter. Your built-in Wi-Fi stays connected. Turning off AirDrop leaves OWL running.");
        } else if (d.wifi_channel != 0 and !d.direct) {
            note(c, c.print("Wi-Fi connected · Channel {d}", .{d.wifi_channel}));
        }
    }
    note(c, switch (d.radio) {
        .waiting => "Waiting for the built-in Wi-Fi adapter. AirDrop will be available once the driver is ready.",
        .setup => "Your Mac’s Wi-Fi supports AWDL. Review the brcmfmac-awdl-dkms package in Terminal to enable AirDrop on Asahi Linux.",
        .missing => "Install the omdrop-discoverable helper for your distribution, then select Refresh.",
        .no_polkit => "Install polkit to authorize AirDrop on Asahi Linux.",
        .disabled => "AWDL is disabled in brcmfmac. Enable the driver’s awdl option, then select Refresh.",
        .unsupported => "This Wi-Fi driver lacks AWDL support. Use LocalSend on the same Wi-Fi.",
        .ready => if (d.contacts == .verified) "Both options start AirDrop for 10 minutes. Start & Find Contacts also broadcasts short hashes of your Apple contact details over Bluetooth for 12 seconds." else "You can stay connected to Wi-Fi. Everyone nearby can request a transfer. You choose which files to accept.",
        .starting => if (d.external_awdl) "Starting AirDrop on OWL…" else if (d.direct) "Starting direct AirDrop… Allow the system request. Keep Wi-Fi and Bluetooth on." else "Starting AirDrop… Allow the system request. Wi-Fi can take up to two minutes to get ready.",
        .active => if (d.contacts == .verified) "Refresh broadcasts short hashes of your Apple contact details to nearby devices." else if (d.direct) "Direct AirDrop is on. Turn it off to rejoin Wi-Fi sooner." else "Keep Wi-Fi and Bluetooth on. Refresh sends a brief Bluetooth wake signal. Files travel over direct Wi-Fi.",
        .stopping => if (d.external_awdl) "Turning off AirDrop…" else if (d.direct) "Turning off AirDrop and restoring Wi-Fi…" else "Turning off AirDrop… Waiting for the system helper.",
        .none => unreachable,
    });
}

pub fn firewall(c: *ui.Context, d: @import("engine.zig").Snapshot) ?String {
    switch (d.firewall) {
        .missing => {
            note(c, "UFW may block incoming AirDrop requests. Allow local IPv6 connections on awdl0 only (TCP 8771). This rule stays until removed.");
            if (button(c, "Allow AirDrop in Firewall", false)) return "allow_awdl";
        },
        .pending => note(c, "Waiting for firewall authorization…"),
        .allowed => if (d.radio == .ready and ghost(c, "Remove AirDrop Firewall Rule")) return "remove_awdl",
        .none => {},
    }
    return null;
}

pub fn credits(c: *ui.Context) ?String {
    @setEvalBranchQuota(10000);
    const text = @embedFile("credits");
    const prefix = "](https://github.com/";
    var selected: ?String = null;
    comptime var sections = std.mem.splitSequence(u8, text, "\n\n");
    _ = comptime sections.next().?;
    note(c, comptime sections.next().?);
    comptime var lines = std.mem.tokenizeScalar(u8, sections.next().?, '\n');
    const box = panel(c);
    defer box.end();
    inline while (comptime lines.next()) |line| {
        const start = comptime std.mem.indexOf(u8, line, prefix).?;
        const end = comptime std.mem.indexOfScalar(u8, line, ')').?;
        const name = line["- [".len..start];
        const repo = line[start + prefix.len .. end];
        const row = ui.div(c).row().wFull().itemsCenter().gap(8);
        const heading = ui.div(c).grow();
        title(c, name);
        heading.end();
        ui.key(c, repo);
        if (ghost(c, "GitHub ↗")) selected = repo;
        row.end();
        note(c, name ++ line[end + 1 ..]);
    }
    return selected;
}

pub fn signal(c: *ui.Context) void {
    const cv = ui.canvas(c, .{ .width = .{ .px = 128 }, .height = .{ .px = 116 } });
    const center: ui.Point = .{ .x = 64, .y = 58 };
    const ink = c.theme.accent;
    cv.circle(center, 56, ink.alpha(0.04));
    cv.ring(center, 56, 1.3, ink.alpha(0.18));
    cv.circle(center, 43, ink.alpha(0.08));
    cv.ring(center, 43, 1.6, ink.alpha(0.32));
    cv.circle(.{ .x = 30, .y = 32 }, 3.5, ink);
    cv.circle(.{ .x = 115, .y = 81 }, 4, ink);
    cv.circle(center, 30, ink);
    cv.fill(&.{ .{ .x = 46, .y = 56 }, .{ .x = 81, .y = 42 }, .{ .x = 61, .y = 61 } }, c.theme.accent_text);
    cv.fill(&.{ .{ .x = 64, .y = 64 }, .{ .x = 81, .y = 42 }, .{ .x = 70, .y = 76 } }, c.theme.accent_text);
}
