const std = @import("std");

pub fn build(b: *std.Build) void {
    const target = b.standardTargetOptions(.{});
    const optimize = b.standardOptimizeOption(.{});
    const portable = b.option(bool, "portable", "Use portable text and CPU rendering") orelse false;
    const filters = b.option([]const []const u8, "test-filter", "Run only the tests whose names contain this") orelse &.{};

    const nanoui_pkg = @import("nanoui");
    const os = target.result.os.tag;
    const is_wasi = os == .wasi;
    const nanoui_dep = b.dependency("nanoui", .{
        .target = target,
        .optimize = optimize,
        .portable = if (is_wasi) true else portable,
    });
    const nanoui = nanoui_dep.module("nanoui");

    const root_module = b.createModule(.{
        .root_source_file = b.path("src/main.zig"),
        .target = target,
        .optimize = optimize,
        .single_threaded = if (is_wasi) true else null,
        .imports = &.{.{ .name = "nanoui", .module = nanoui }},
    });

    const credits = b.path("CREDITS.md");
    root_module.addAnonymousImport("credits", .{ .root_source_file = credits });
    if (os == .ios) {
        const exe = b.addExecutable(.{ .name = "nanodrop", .root_module = root_module });
        const opts: nanoui_pkg.ios.Options = .{ .name = "Nanodrop", .id = "dev.nanoui.nanodrop" };
        const bundle = nanoui_pkg.ios.app(b, exe, opts);
        b.getInstallStep().dependOn(&b.addInstallDirectory(.{
            .source_dir = bundle,
            .install_dir = .prefix,
            .install_subdir = "ios/Nanodrop.app",
        }).step);
        const step = b.step("run", "Run Nanodrop in the booted iOS Simulator");
        if (target.result.abi == .simulator) {
            const run = nanoui_pkg.ios.runInSimulator(b, bundle, opts, nanoui_dep.path("."));
            run.addPassthruArgs();
            step.dependOn(&run.step);
        } else {
            step.dependOn(&b.addFail("install on a device from Xcode or with `xcrun devicectl`").step);
        }
        return;
    }

    if (target.result.abi.isAndroid()) {
        const lib = nanoui_pkg.android.library(b, .{
            .name = "nanodrop",
            .root_module = root_module,
            .nanoui = nanoui,
        });
        const opts: nanoui_pkg.android.Options = .{ .name = "Nanodrop", .id = "dev.nanoui.nanodrop" };
        const apk = nanoui_pkg.android.apk(b, lib, opts);
        b.getInstallStep().dependOn(&b.addInstallFileWithDir(apk, .prefix, "android/Nanodrop.apk").step);
        const run = nanoui_pkg.android.runOnDevice(b, apk, opts, nanoui_dep.path("."));
        run.addPassthruArgs();
        b.step("run", "Run Nanodrop on the Android device adb sees").dependOn(&run.step);
        return;
    }

    const exe = b.addExecutable(.{ .name = "nanodrop", .root_module = root_module });
    if (is_wasi) {
        b.getInstallStep().dependOn(nanoui_pkg.web.install(b, exe, nanoui_dep.path(".")));
        return;
    }

    // A window of its own on Windows, without a console window beside it.
    if (os == .windows) exe.subsystem = .windows;
    if (os == .linux) exe.pie = true;
    b.installArtifact(exe);
    b.getInstallStep().dependOn(&b.addInstallFileWithDir(credits, .bin, "CREDITS.md").step);
    if (os == .linux) b.getInstallStep().dependOn(&b.addInstallFileWithDir(b.path("src/folio/nanodrop/manifest.json"), .bin, "folio/nanodrop/manifest.json").step);
    for ([_][]const u8{ "worker.py", "jobs.py", "bluetooth.py", "glider.py", "transport.py", "archive.py", "discovery.py", "awdl.py", "beacon.py", "localsend.py", "radio.py", "direct.py", "wifi.py", "firewall.py", "service.py", "background.py", "contacts.py", "receiving.py", "notifications.py", "share.py", "icloud.py", "appleid.py", "apple-aai-ca.pem", "apple-aai2-ca.pem", "requirements.txt" }) |name| {
        const file = b.path(b.fmt("src/drop/{s}", .{name}));
        b.getInstallStep().dependOn(&b.addInstallFileWithDir(file, .bin, b.fmt("drop/{s}", .{name})).step);
    }
    const run = b.addRunArtifact(exe);
    run.setCwd(b.path("."));
    run.setEnvironmentVariable("NANODROP_WORKER", "src/drop/worker.py");
    const native_linux = os == .linux and b.graph.host.result.os.tag == .linux and target.result.cpu.arch == b.graph.host.result.cpu.arch;
    if (native_linux and (b.option(bool, "appleid", "Build the Linux Apple ID helper with Cargo") orelse true)) {
        const helper = b.addSystemCommand(&.{"python3"});
        helper.addFileArg(b.path("apple/build.py"));
        helper.addFileInput(b.path("apple/secret.rs"));
        helper.addFileInput(b.path("apple/anisette.rs"));
        const account = helper.addOutputFileArg("appleid");
        const license = helper.addOutputFileArg("WirDrop-LICENSE");
        const install = b.addInstallFileWithDir(account, .bin, "appleid");
        b.getInstallStep().dependOn(&install.step);
        b.getInstallStep().dependOn(&b.addInstallFileWithDir(license, .bin, "WirDrop-LICENSE").step);
        run.step.dependOn(&install.step);
    }
    run.addPassthruArgs();
    b.step("run", "Run Nanodrop (opens its window)").dependOn(&run.step);

    // Tests render the view offscreen with ui.Tester: no window opens.
    const tests = b.addTest(.{
        .root_module = b.createModule(.{
            .root_source_file = b.path("src/tests.zig"),
            .target = target,
            .optimize = optimize,
            .imports = &.{.{ .name = "nanoui", .module = nanoui }},
        }),
        .filters = filters,
    });
    tests.root_module.addAnonymousImport("credits", .{ .root_source_file = credits });
    b.step("test", "Run the tests").dependOn(&b.addRunArtifact(tests).step);
}
