//! Nanodrop: one window showing the view in app.zig.
const std = @import("std");
const nanoui = @import("nanoui");
const app_view = @import("app.zig");
const Engine = @import("engine.zig").Engine;

pub const panic = nanoui.panic;
pub const std_options = nanoui.std_options;

pub fn main(init: nanoui.Init) void {
    const app = nanoui.App.create(init, .{ .name = "Nanodrop" }) catch return;
    defer app.destroy();
    var state: app_view.State = .{};
    defer state.deinit();
    const window = app.newWindow(.{
        .title = "Nanodrop",
        .width = 640,
        .height = 650,
        .min_width = 340,
        .min_height = 400,
        .content = .{ .view = .init(&state, app_view.State.view) },
        .on_close = .{ .ctx = &state, .func = app_view.State.closed },
    }) catch return;
    var engine: Engine = undefined;
    const offline = app.flags.snapshot != null or app.flags.hidden;
    const env = if (@TypeOf(init) == std.process.Init.Minimal) init.environ else init.minimal.environ;
    const source = env.getAlloc(app.gpa, "NANODROP_WORKER") catch null;
    defer if (source) |path| app.gpa.free(path);
    if (engine.start(app.io, window, offline, source)) |_| {
        state.engine = &engine;
    } else |_| {
        state.data.fatal = "Could not start the transfer service. Install Python 3 and reopen Nanodrop.";
    }
    defer if (state.engine) |e| e.stop();
    app.run() catch return;
}
