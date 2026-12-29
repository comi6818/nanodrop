//! The worker owns network and file I/O. Only the newest immutable snapshot
//! crosses to the main thread. Neither pipe is serviced by the render loop.
const std = @import("std");
const builtin = @import("builtin");
const nano = @import("nanoui");
const String = []const u8;
const allocator = std.heap.c_allocator;

pub const Peer = struct {
    key: String,
    name: String,
    code: String,
    awdl: bool,
    mobile: bool = false,
};

pub const Job = struct {
    token: String,
    phase: enum { ask, waiting, receiving, sending, received, sent, cancelled, declined, expired, @"error" },
    peer: String,
    address: String = "",
    files: []const String,
    total: u64 = 0,
    done: u64 = 0,
    detail: String = "",

    pub fn active(j: Job) bool {
        return switch (j.phase) {
            .waiting, .ask, .sending, .receiving => true,
            else => false,
        };
    }
};

pub const Snapshot = struct {
    name: String = "",
    visible: bool = false,
    code: String = "",
    ip: String = "",
    port: u16 = 0,
    directory: String = "",
    lan: bool = false,
    mobile: bool = false,
    awdl: String = "",
    asahi: String = "",
    bluetooth: struct {
        state: enum { none, off, starting, waiting, confirm, connected } = .none,
        token: String = "",
        peer: String = "",
        files: []const String = &.{},
    } = .{},
    radio: enum { none, waiting, disabled, unsupported, missing, no_polkit, setup, ready, starting, active, stopping } = .none,
    radio_message: String = "",
    direct: bool = false,
    channel_blocked: bool = false,
    wifi_channel: u16 = 0,
    external_awdl: bool = false,
    wifi_hint: String = "",
    wifi_settings: bool = false,
    service: enum { none, available, off, running, failed, unavailable, disconnected } = .none,
    service_message: String = "",
    contacts: enum { everyone, verified, locked } = .everyone,
    contact_error: String = "",
    has_contacts: bool = false,
    auto_accept: bool = false,
    other_accounts: bool = false,
    keep_airdrop: bool = false,
    selection_id: u64 = 0,
    selection: []const String = &.{},
    apple: enum { off, idle, preparing, signing, code, issuing, ready, renewing, stopping } = .off,
    apple_error: String = "",
    code_sent: bool = true,
    firewall: enum { none, missing, pending, allowed } = .none,
    signed_in: bool = false,
    icloud_supported: bool = false,
    importing: bool = false,
    imported: bool = false,
    using_icloud: bool = false,
    icloud_error: String = "",
    minutes: u16 = 0,
    warning: String = "",
    notice: String = "",
    fatal: String = "",
    peers: []const Peer = &.{},
    job: ?Job = null,
};

const Parsed = std.json.Parsed(Snapshot);
const Queue = std.Io.Queue([]u8);

pub const Engine = struct {
    io: std.Io,
    child: std.process.Child,
    reader: std.Thread = undefined,
    writer: std.Thread = undefined,
    storage: [16][]u8 = undefined,
    outgoing: Queue = undefined,
    lock: std.Io.Mutex = .init,
    pending: ?Parsed = null,
    current: ?Parsed = null,
    ended: bool = false,
    window: ?*nano.Window = null,
    offline: bool = false,
    ready: std.Io.Event = .unset,

    pub fn start(self: *Engine, io: std.Io, window: ?*nano.Window, offline: bool, source: ?String) !void {
        const dir = try std.process.executableDirPathAlloc(io, allocator);
        defer allocator.free(dir);
        const script = try std.fs.path.join(allocator, &.{ dir, "drop", "worker.py" });
        defer allocator.free(script);
        const python = if (builtin.os.tag == .windows) "python" else "python3";
        const args = [_]String{ python, "-B", "-u", source orelse script, "--loopback" };
        self.* = .{ .io = io, .window = window, .offline = offline, .child = try std.process.spawn(io, .{
            .argv = args[0..if (offline) @as(usize, 5) else 4],
            .stdin = .pipe,
            .stdout = .pipe,
        }) };
        errdefer self.child.kill(io);
        self.outgoing = .init(&self.storage);
        self.writer = try .spawn(.{}, writeLoop, .{self});
        errdefer {
            self.outgoing.close(io);
            self.writer.join();
        }
        self.reader = try .spawn(.{}, readLoop, .{self});
        if (offline) self.ready.waitUncancelable(io);
    }

    pub fn stop(self: *Engine) void {
        self.window = null;
        self.outgoing.close(self.io);
        self.writer.join();
        self.reader.join();
        _ = self.child.wait(self.io) catch self.child.kill(self.io);
        if (self.pending) |p| p.deinit();
        if (self.current) |p| p.deinit();
    }

    pub fn command(self: *Engine, value: anytype) !void {
        const data = try std.json.Stringify.valueAlloc(allocator, value, .{});
        errdefer {
            std.crypto.secureZero(u8, data);
            allocator.free(data);
        }
        if (try self.outgoing.putUncancelable(self.io, &.{data}, 0) == 0) return error.Busy;
    }

    fn writeLoop(self: *Engine) void {
        const file = self.child.stdin.?;
        defer {
            file.close(self.io);
            self.child.stdin = null;
        }
        var broken = false;
        while (self.outgoing.getOneUncancelable(self.io)) |data| {
            defer allocator.free(data);
            defer std.crypto.secureZero(u8, data);
            if (broken) continue;
            file.writeStreamingAll(self.io, data) catch {
                broken = true;
                continue;
            };
            file.writeStreamingAll(self.io, "\n") catch {
                broken = true;
            };
        } else |_| {}
    }

    fn readLoop(self: *Engine) void {
        defer {
            self.lock.lockUncancelable(self.io);
            self.ended = true;
            self.ready.set(self.io);
            self.lock.unlock(self.io);
            if (!self.offline) _ = nano.App.onMain(self, redraw);
        }
        var buffer: [512 * 1024]u8 = undefined;
        var reader = self.child.stdout.?.readerStreaming(self.io, &buffer);
        while (reader.interface.takeDelimiter('\n') catch return) |line| {
            const parsed = std.json.parseFromSlice(Snapshot, allocator, line, .{
                .ignore_unknown_fields = true,
                .allocate = .alloc_always,
            }) catch continue;
            self.lock.lockUncancelable(self.io);
            const previous = self.pending;
            self.pending = parsed;
            if (self.offline) self.ready.set(self.io);
            self.lock.unlock(self.io);
            if (previous) |p| p.deinit() else if (!self.offline) {
                _ = nano.App.onMain(self, redraw);
            }
        }
    }

    fn redraw(ctx: ?*anyopaque) callconv(.c) void {
        const self: *Engine = @ptrCast(@alignCast(ctx.?));
        if (self.window) |window| window.redraw();
    }

    pub fn snapshot(self: *Engine) Snapshot {
        self.lock.lockUncancelable(self.io);
        defer self.lock.unlock(self.io);
        if (self.pending) |p| {
            if (self.current) |c| c.deinit();
            self.current = p;
            self.pending = null;
        }
        if (self.current) |c| {
            if (!self.ended or c.value.fatal.len > 0) return c.value;
        }
        if (self.ended) return .{ .fatal = "Transfer service stopped. Check Python 3 and cryptography, then reopen Nanodrop." };
        return .{};
    }
};
