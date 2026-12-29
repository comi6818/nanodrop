const std = @import("std");
const ui = @import("nanoui").ui;
const State = @import("app.zig").State;
const net = @import("engine.zig");
const expect = std.testing.expect;

fn desktop() State {
    return .{ .data = .{
        .name = "Workstation",
        .visible = true,
        .lan = true,
        .asahi = "brcmfmac",
        .ip = "192.168.1.18",
        .port = 8770,
        .code = "AB12 CD34",
        .directory = "/tmp/Downloads",
    } };
}

test "AirDrop firewall authorization stays visible during a session and can be removed afterward" {
    var state = desktop();
    defer state.deinit();
    state.data.radio = .active;
    state.data.firewall = .missing;
    state.data.awdl = "awdl0";
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 640, .height = 650 });
    defer t.deinit();
    t.settle(0.2);
    const trigger = t.findText("Allow AirDrop in Firewall").?;
    try expect(trigger.y + trigger.h <= 650 and t.containsText("TCP 8771"));
    state.data.firewall = .pending;
    t.settle(0.2);
    try expect(t.containsText("Waiting for firewall") and !t.hasText("Allow AirDrop in Firewall"));
    state.data.firewall = .allowed;
    state.data.radio = .ready;
    state.data.awdl = "";
    t.settle(0.2);
    try expect(t.hasText("Remove AirDrop Firewall Rule"));
}

test "device credits show transfer projects and return to device details" {
    var state = desktop();
    defer state.deinit();
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 640, .height = 650 });
    defer t.deinit();
    t.settle(0.2);
    try t.clickText("This Device");
    t.settle(0.2);
    try t.clickText("Credits");
    t.settle(0.2);
    try expect(t.hasText("NekoDrop") and t.hasText("WirDrop"));
    try expect(t.hasText("omdrop-awdl") and t.hasText("anisette-server-rs"));
    try expect(t.hasText("File Glider"));
    try t.clickText("Done");
    t.settle(0.2);
    try expect(t.hasText("Hide Details") and t.hasText("Open Folder"));
}

test "LAN details, file drop, clearing and address entry work without AWDL" {
    var state = desktop();
    defer state.deinit();
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 640, .height = 780 });
    defer t.deinit();
    t.settle(0.5);
    try expect(t.hasText("No devices found"));
    try expect(t.containsText("Apple AirDrop needs"));
    try expect(!t.ctx.animating and t.ctx.frame_in == null);
    try t.clickText("This Device");
    t.settle(0.3);
    try expect(t.hasText("192.168.1.18:8770"));
    try expect(t.containsText("AB12 CD34"));
    try expect(t.containsText("Asahi Linux") and t.containsText("brcmfmac"));
    try t.clickText("Hide Details");
    t.settle(0.3);
    t.drop(260, 180, &.{ "file:///tmp/one%20two.txt", "file:///tmp/notes.pdf" }, "");
    t.settle(0.2);
    try expect(t.hasText("one two.txt") and t.hasText("notes.pdf"));
    t.drop(260, 180, &.{"https://example.org/bad"}, "");
    t.settle(0.2);
    try expect(t.hasText("Drop local files only.") and t.hasText("notes.pdf"));
    try t.clickText("Clear");
    t.settle(0.2);
    try expect(t.hasText("Choose Files"));
    try t.clickText("Add by IP");
    t.settle(0.2);
    t.typeText("192.168.1.2:8999");
    try std.testing.expectEqualStrings("192.168.1.2:8999", state.address.text());
    try expect(t.shortcut(.{ .key = ui.Shortcut.escape }));
    t.settle(0.2);
    try expect(!t.hasText("Connect"));
}

test "Apple ID sign-in is separate from the verified AirDrop identity" {
    var state = desktop();
    defer state.deinit();
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 350, .height = 700 });
    defer t.deinit();
    t.settle(0.2);
    try t.clickText("Apple ID");
    t.settle(0.2);
    try expect(t.hasText("Sign In") and t.hasText("Import AirDrop Identity"));
    state.data.service = .running;
    t.settle(0.2);
    try expect(t.containsText("needs an update") and !t.hasText("Sign In"));
    state.data.icloud_supported = true;
    t.settle(0.2);
    try t.clickText("Region · Global");
    t.settle(0.2);
    try expect(t.hasText("Region · China mainland"));
    state.password.focus();
    t.settle(0.1);
    t.typeText("test-pass-word-only");
    try expect(state.password.text().len != 0 and !t.containsText("test-pass-word-only"));
    try t.clickText("Sign In");
    t.settle(0.2);
    try expect(state.password.text().len == 0);
    state.data.imported = true;
    t.settle(0.2);
    try expect(t.hasText("Discard") and !t.hasText("Use iCloud Contacts"));
    state.data.contacts = .verified;
    t.settle(0.2);
    try expect(t.hasText("Use iCloud Contacts"));
    try t.clickText("Done");
    t.settle(0.2);
    try expect(t.hasText("Choose Files") and !t.hasText("Sign In"));
}

test "Apple Account verification clears secrets and requires explicit activation" {
    var state = desktop();
    defer state.deinit();
    state.data.apple = .idle;
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 640, .height = 650 });
    defer t.deinit();
    t.settle(0.2);
    try t.clickText("Apple ID");
    t.settle(0.2);
    try expect(t.hasText("Sign In for AirDrop") and !t.hasText("Create App Password"));
    state.password.focus();
    t.settle(0.1);
    t.typeText("private-password");
    try expect(!t.containsText("private-password") and state.password.text().len > 0);
    try t.clickText("Sign In");
    try expect(state.password.text().len == 0);
    state.data.apple = .code;
    t.settle(0.2);
    state.password.focus();
    t.settle(0.1);
    t.typeText("123456");
    try expect(!t.containsText("123456") and state.password.text().len == 6);
    state.data.code_sent = false;
    t.settle(0.1);
    try expect(t.containsText("could not send a code"));
    try t.clickText("Verify");
    try expect(state.password.text().len == 0);
    state.data.apple = .ready;
    t.settle(0.2);
    try expect(t.hasText("Enable Contacts Only") and t.hasText("Cancel"));
    state.data.apple = .idle;
    state.data.signed_in = true;
    state.data.contacts = .verified;
    t.settle(0.2);
    try expect(t.hasText("Renew Identity") and t.hasText("Sign Out and Use Everyone"));
    try t.clickText("Import iCloud Contacts…");
    t.settle(0.2);
    try expect(t.hasText("Create App Password") and !t.hasText("Renew Identity"));
}

test "Contacts Only hides alternate receivers and keeps invalid identity locked" {
    var state = desktop();
    defer state.deinit();
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 390, .height = 720 });
    defer t.deinit();
    t.settle(0.2);
    try t.clickText("This Device");
    t.settle(0.2);
    try expect(t.hasText("Use Contacts Only"));
    state.data.contacts = .verified;
    state.data.lan = false;
    state.data.radio = .ready;
    t.settle(0.2);
    try expect(t.hasText("Choose vCard") and t.containsText("Only your Apple devices"));
    try expect(!t.hasText("Add by IP") and !t.hasText("Enable LocalSend"));
    try expect(!t.containsText("192.168.1.18") and !t.containsText("Everyone nearby"));
    state.data.has_contacts = true;
    t.settle(0.2);
    try expect(t.containsText("matching contacts"));
    state.details = false;
    state.data.contacts = .locked;
    state.data.contact_error = "Apple validation record expired.";
    t.settle(0.2);
    try expect(t.hasText(state.data.contact_error) and t.hasText("Reload Identity"));
    try expect(t.hasText("Use Everyone") and !t.hasText("Choose Files") and !t.hasText("Turn On for 10 Minutes"));
}

test "verified receiving choices are distinct from background service installation" {
    var state = desktop();
    defer state.deinit();
    state.data.service = .running;
    state.data.radio = .ready;
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 640, .height = 780 });
    defer t.deinit();
    t.settle(0.2);
    try t.clickText("This Device");
    t.settle(0.2);
    try expect(!t.hasText("Auto-accept my devices") and t.containsText("notifications"));
    state.data.contacts = .verified;
    state.data.lan = false;
    t.settle(0.2);
    try t.clickText("Auto-accept my devices");
    state.data.auto_accept = true;
    try t.clickText("Allow other Apple IDs");
    state.data.other_accounts = true;
    try t.clickText("Keep AirDrop on");
    state.data.keep_airdrop = true;
    state.data.radio = .active;
    t.settle(0.2);
    try expect(t.containsText("Verified Apple IDs") and !t.containsText("Only your Apple devices"));
    try t.clickText("Hide Details");
    t.settle(0.2);
    try expect(t.hasText("AirDrop · Background"));
    state.data.contacts = .locked;
    state.data.other_accounts = false;
    state.details = true;
    t.settle(0.2);
    try expect(!t.hasText("Keep AirDrop on") and !t.hasText("Auto-accept my devices"));
}

test "Folio hands off the latest selection once and never starts sending" {
    var state = desktop();
    defer state.deinit();
    state.details = true;
    state.data.selection_id = 1;
    state.data.selection = &.{ "file:///tmp/a%20%23.txt", "file:///tmp/%E5%A4%8F.pdf" };
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 640, .height = 780 });
    defer t.deinit();
    t.settle(0.2);
    try expect(t.hasText("2 files ready to send") and t.hasText("a #.txt") and t.hasText("夏.pdf"));
    try expect(!state.details and state.data.job == null);
    try t.clickText("Clear");
    t.settle(0.2);
    try expect(t.hasText("Choose Files"));
    state.data.selection_id = 2;
    state.data.selection = &.{"file:///tmp/new.txt"};
    t.settle(0.2);
    try expect(t.hasText("new.txt") and !t.hasText("夏.pdf"));
}

test "Linux background settings separate install, enable, pause and removal" {
    var state = desktop();
    defer state.deinit();
    state.data.service = .available;
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 640, .height = 650 });
    defer t.deinit();
    t.settle(0.2);
    try expect(!t.hasText("Install Service"));
    try t.clickText("This Device");
    t.settle(0.2);
    const install = t.findText("Install Service").?;
    try expect(install.y + install.h < 650 and !t.hasText("Turn On"));
    state.data.service = .off;
    t.settle(0.2);
    try expect(t.hasText("Turn On") and t.hasText("Uninstall Service"));
    state.data.service = .running;
    t.settle(0.2);
    try expect(t.hasText("Turn Off") and !t.hasText("Uninstall Service"));
    state.data.visible = false;
    t.settle(0.2);
    try expect(t.containsText("including in the background") and t.hasText("Resume Sharing"));
    state.data.service = .disconnected;
    state.details = false;
    t.settle(0.2);
    try expect(t.hasText("Reconnect") and !t.hasText("Resume Sharing"));
    state.data.service = .none;
    state.details = true;
    t.settle(0.2);
    try expect(!t.containsText("Background Sharing"));
}

test "Asahi presents setup, authorization, timed visibility and recovery" {
    var state = desktop();
    defer state.deinit();
    state.data.radio = .waiting;
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 640, .height = 650 });
    defer t.deinit();
    t.settle(0.3);
    try expect(t.containsText("Waiting for the built-in Wi-Fi") and !t.hasText("Turn On for 10 Minutes"));
    state.data.radio = .setup;
    t.settle(0.2);
    const setup = t.findText("Set Up AirDrop").?;
    try expect(setup.y + setup.h < 650 and t.containsText("brcmfmac-awdl-dkms"));
    try expect(!t.hasText("Turn Off AirDrop"));
    state.data.radio = .ready;
    state.data.radio_message = "Channel 52 is unavailable for concurrent AirDrop.";
    state.data.channel_blocked = true;
    state.data.wifi_hint = "A saved network is available on channel 161.";
    state.data.wifi_settings = true;
    state.data.direct = true;
    t.settle(0.2);
    try expect(t.hasText("Wi-Fi Settings…") and t.hasText(state.data.wifi_hint));
    try expect(!t.hasText("Turn On for 10 Minutes") and !t.hasText("Use AirDrop Offline…"));
    const fallback = t.findText("Enable LocalSend").?;
    try expect(fallback.y + fallback.h <= 650 and t.containsText("both devices"));
    state.details = true;
    t.settle(0.2);
    try t.clickText("Use AirDrop Offline…");
    t.settle(0.2);
    try expect(t.containsText("VPN") and !t.hasText("Enable LocalSend"));
    const offline = t.findText("Disconnect and Start").?;
    try expect(offline.y + offline.h <= 650);
    try t.clickText("Cancel");
    t.settle(0.2);
    try expect(t.hasText("Use AirDrop Offline…") and !t.hasText("Disconnect and Start"));
    state.data.mobile = true;
    t.settle(0.2);
    try expect(!t.hasText("Use AirDrop Offline…") and t.hasText("Turn Off LocalSend"));
    state.details = false;
    state.data.mobile = false;
    state.data.contacts = .verified;
    t.settle(0.2);
    try expect(!t.hasText("Enable LocalSend"));
    state.data.contacts = .everyone;
    state.data.direct = false;
    state.data.channel_blocked = false;
    state.data.radio_message = "";
    state.data.wifi_hint = "";
    t.settle(0.2);
    try expect(t.hasText("Turn On for 10 Minutes") and !t.hasText("Wi-Fi Settings…") and t.containsText("stay connected"));
    state.data.radio = .starting;
    t.settle(0.2);
    try expect(t.hasText("Cancel") and !t.hasText("Turn On for 10 Minutes"));
    state.data.radio = .active;
    state.data.minutes = 7;
    state.data.awdl = "awdl0";
    t.settle(0.2);
    try expect(t.containsText("7 min left") and t.hasText("Turn Off AirDrop"));
    state.data.radio = .stopping;
    t.settle(0.2);
    try expect(t.containsText("Turning off") and !t.hasText("Turn Off AirDrop"));
}
test "Contacts Only shows the active radio before reporting missing peers" {
    var state = desktop();
    defer state.deinit();
    state.data.contacts = .verified;
    state.data.radio = .ready;
    state.data.wifi_channel = 149;
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 390, .height = 700, .theme = .dark_theme });
    defer t.deinit();
    t.settle(0.2);
    const find = t.findText("Start & Find Contacts").?;
    try expect(find.y + find.h < 700 and find.x + find.w <= 390);
    try expect(t.hasText("Turn On for 10 Minutes") and t.containsText("12 seconds") and t.containsText("Channel 149"));
    try expect(!t.hasText("No devices found"));
    state.data.wifi_channel = 52;
    state.data.channel_blocked = true;
    state.data.radio_message = "Channel 52 is unavailable for concurrent AirDrop.";
    t.settle(0.2);
    try expect(!t.hasText("Start & Find Contacts") and !t.hasText("No devices found"));
    state.data.external_awdl = true;
    state.data.channel_blocked = false;
    state.data.radio_message = "";
    t.settle(0.2);
    try expect(t.hasText("Start & Find Contacts") and t.containsText("OWL adapter"));
    state.data.radio = .active;
    state.data.awdl = "awdl0";
    t.settle(0.2);
    try expect(t.hasText("Turn Off AirDrop") and t.hasText("Refresh") and t.hasText("No devices found"));
}

test "Bluetooth sharing works without LAN or AWDL and requires device consent" {
    var state = desktop();
    defer state.deinit();
    state.data.lan = false;
    state.data.radio = .ready;
    state.data.radio_message = "Channel 52 is unavailable for concurrent AirDrop.";
    state.data.channel_blocked = true;
    state.data.bluetooth.state = .off;
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 350, .height = 650, .theme = .dark_theme });
    defer t.deinit();
    t.settle(0.2);
    const receive = t.findText("Receive via Bluetooth").?;
    try expect(receive.x + receive.w < 350 and receive.y + receive.h < 650);
    t.drop(212, 220, &.{"file:///tmp/notes.pdf"}, "");
    t.settle(0.2);
    try expect(t.hasText("Share via Bluetooth"));
    state.data.bluetooth = .{ .state = .waiting, .files = &.{"notes.pdf"} };
    t.settle(0.2);
    try expect(t.hasText("Stop Sharing") and !t.hasText("Clear") and !t.containsText("Channel 52"));
    state.data.bluetooth.state = .confirm;
    state.data.bluetooth.peer = "AA:BB:CC:DD:EE:FF";
    t.settle(0.2);
    try expect(t.hasText("Decline") and t.hasText("Allow") and t.hasText("notes.pdf"));
    try expect(t.containsText("AA:BB:CC:DD:EE:FF"));
    state.data.bluetooth.state = .connected;
    t.settle(0.2);
    try expect(t.hasText("Stop Sharing") and !t.hasText("Allow"));
    state.data.bluetooth.state = .off;
    state.data.contacts = .verified;
    t.settle(0.2);
    try expect(!t.hasText("Share via Bluetooth"));
}

test "compact dark window exposes devices, consent and transfer results" {
    var state = desktop();
    defer state.deinit();
    state.data.awdl = "awdl0";
    state.data.peers = &.{.{ .key = "A", .name = "Phone", .awdl = true, .code = "" }};
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 350, .height = 650, .theme = .dark_theme });
    defer t.deinit();
    t.settle(0.3);
    try expect(t.hasText("Phone") and t.hasText("AirDrop"));
    try expect(!t.containsText("Apple AirDrop needs"));
    state.data.job = .{ .token = "T", .phase = .ask, .files = &.{"photo.jpg"}, .peer = "Phone", .address = "fe80::1", .total = 400 };
    t.settle(0.3);
    try expect(t.hasText("Accept") and t.hasText("Decline") and !t.hasText("Send"));
    try expect(t.hasText("photo.jpg") and t.containsText("fe80::1"));
    const accept = t.findText("Accept").?;
    try expect(accept.x + accept.w < 350 and accept.y + accept.h < 650);
    state.data.job.?.phase = .receiving;
    state.data.job.?.done = 200;
    t.settle(0.3);
    try expect(t.containsText("50%") and t.hasText("Cancel"));
    state.data.job.?.phase = .received;
    state.data.job.?.detail = "photo (1).jpg";
    t.settle(0.3);
    try expect(t.containsText("photo (1).jpg") and t.hasText("Open Folder"));
}

test "pausing hides recipients and failures provide actionable feedback" {
    var state = desktop();
    defer state.deinit();
    state.data.visible = false;
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 480, .height = 500 });
    defer t.deinit();
    t.settle(0.2);
    try expect(t.hasText("Resume Sharing") and !t.hasText("Choose Files"));
    state.data.fatal = "Install Python cryptography";
    t.settle(0.2);
    try expect(t.hasText(state.data.fatal) and !t.hasText("Resume Sharing"));
}

test "real worker receives commands from the window and updates visibility" {
    var engine: net.Engine = undefined;
    try engine.start(std.testing.io, null, true, "src/drop/worker.py");
    defer engine.stop();
    var state: State = .{ .engine = &engine };
    defer state.deinit();
    var t: ui.Tester = undefined;
    try t.init(std.testing.allocator, .init(&state, State.view), .{ .width = 640, .height = 800 });
    defer t.deinit();
    t.settle(0.3);
    try expect(state.data.visible and state.data.port > 0);
    try t.clickText("This Device");
    t.settle(0.2);
    try t.clickText("Pause Sharing");
    for (0..100) |_| {
        t.frame();
        if (!state.data.visible) break;
        try std.Io.sleep(std.testing.io, .fromMilliseconds(10), .awake);
    }
    try expect(t.hasText("Resume Sharing"));
    try t.clickText("Resume Sharing");
    for (0..100) |_| {
        t.frame();
        if (state.data.visible) break;
        try std.Io.sleep(std.testing.io, .fromMilliseconds(10), .awake);
    }
    try t.clickText("Hide Details");
    t.settle(0.2);
    t.scroll(320, 600, -800);
    t.settle(0.3);
    try t.clickText("Enable LocalSend");
    for (0..100) |_| {
        t.frame();
        if (state.data.mobile) break;
        try std.Io.sleep(std.testing.io, .fromMilliseconds(10), .awake);
    }
    t.scroll(320, 600, -800);
    t.settle(0.2);
    try expect(t.hasText("Turn Off LocalSend") and t.containsText("Open LocalSend"));
    try t.clickText("Turn Off LocalSend");
    for (0..100) |_| {
        t.frame();
        if (!state.data.mobile) break;
        try std.Io.sleep(std.testing.io, .fromMilliseconds(10), .awake);
    }
    try expect(t.hasText("Enable LocalSend"));
    try expect(t.hasText("Choose Files"));
}
