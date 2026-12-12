import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";
import vm from "node:vm";

const require = createRequire(import.meta.url);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const desktopRoot = path.resolve(__dirname, "..", "..");

const { LAUNCHER_PARTITION, getRemotePartitionName, upsertRemote } = require("../connectionsStore.js");
const { resolveBrandIconPath } = require("../windowIcon.js");

test("resolveBrandIconPath prefers high-res Linux PNGs and falls back cleanly", () => {
  const assetsDir = path.join(desktopRoot, "assets");
  const resolved = resolveBrandIconPath({ platform: "linux", assetsDir });
  assert.equal(resolved, path.join(assetsDir, "icons", "512x512.png"));
  assert.ok(fs.existsSync(resolved), "512x512.png must exist in desktop/assets/icons/");

  // Verify fallback to 256x256 when 512x512 is missing
  const fallback256 = resolveBrandIconPath({
    platform: "linux",
    assetsDir: "/fake/assets",
    existsSync: (p) => p.endsWith(path.join("icons", "256x256.png")),
  });
  assert.equal(fallback256, path.join("/fake/assets", "icons", "256x256.png"));

  // Verify Windows prefers icon.ico
  const winIcon = resolveBrandIconPath({ platform: "win32", assetsDir });
  assert.equal(winIcon, path.join(assetsDir, "icon.ico"));
  assert.ok(fs.existsSync(winIcon), "icon.ico must exist in desktop/assets/");
});

test("desktop/assets/icons contains valid PNG icons across required sizes", () => {
  const sizes = ["16x16", "24x24", "32x32", "48x48", "64x64", "128x128", "256x256", "512x512"];
  for (const size of sizes) {
    const iconPath = path.join(desktopRoot, "assets", "icons", `${size}.png`);
    assert.ok(fs.existsSync(iconPath), `Missing Linux icon ${size}.png`);
    const buf = fs.readFileSync(iconPath);
    // PNG magic header: 89 50 4E 47
    assert.equal(buf[0], 0x89);
    assert.equal(buf[1], 0x50);
    assert.equal(buf[2], 0x4e);
    assert.equal(buf[3], 0x47);
  }
});

async function launchRemotePanel(t, windowImageEmpty) {
  const dataDir = fs.mkdtempSync(path.join(tmpdir(), "onx-window-icons-"));
  t.after(() => fs.rmSync(dataDir, { recursive: true, force: true }));
  const windows = [];
  const identity = {};
  const ipcHandlers = new Map();
  const sessions = new Map();
  const noop = () => {};
  let startup;

  class TestWindow extends EventEmitter {
    constructor(options) {
      super();
      this.options = options;
      this.identity = { ...identity };
      this.webContents = Object.assign(new EventEmitter(), {
        mainFrame: { url: "" },
        getURL: () => this.webContents.mainFrame.url,
        setWindowOpenHandler: noop,
        send: noop,
      });
      windows.push(this);
    }

    async loadURL(url) {
      this.webContents.mainFrame.url = url;
      this.webContents.emit("did-finish-load");
    }

    loadFile(file) { return this.loadURL(pathToFileURL(file).href); }
    setIcon(image) { this.appliedIcon = image; }
    setMenuBarVisibility() {}
    isDestroyed() { return false; }
    isMinimized() { return false; }
    show() { this.visible = true; }
    hide() { this.visible = false; }
    focus() {}
  }

  const iconPath = path.join(desktopRoot, "assets", "icons", "512x512.png");
  const fakeElectron = {
    app: Object.assign(new EventEmitter(), {
      setName: (name) => { identity.name = name; },
      setDesktopName: (name) => { identity.desktopName = name; },
      getPath: () => dataDir,
      commandLine: { appendSwitch: noop },
      requestSingleInstanceLock: () => true,
      whenReady: () => ({ then: (initialize) => { startup = initialize(); } }),
    }),
    BrowserWindow: TestWindow,
    ipcMain: { handle: (channel, handler) => ipcHandlers.set(channel, handler) },
    Menu: { setApplicationMenu: noop, buildFromTemplate: noop },
    Tray: class extends EventEmitter {
      setToolTip() {}
      setContextMenu() {}
    },
    nativeImage: {
      createFromPath: (file) => ({
        file,
        isEmpty: () => windowImageEmpty && file === iconPath,
        resize: noop,
      }),
    },
    session: {
      fromPartition: (partition) => {
        if (!sessions.has(partition)) {
          sessions.set(partition, Object.assign(new EventEmitter(), {
            setPermissionRequestHandler: noop,
            setPermissionCheckHandler: noop,
          }));
        }
        return sessions.get(partition);
      },
    },
  };
  const mainPath = path.join(desktopRoot, "src", "main.js");
  const requireMainDependency = createRequire(mainPath);
  vm.runInNewContext(fs.readFileSync(mainPath, "utf8"), {
    __dirname: path.dirname(mainPath),
    process: { platform: "linux", argv: ["--chooser"], on: noop },
    setTimeout,
    URL,
    clearTimeout,
    require: (id) => {
      if (id === "electron") return fakeElectron;
      if (id === "./backendManager") {
        return {
          LocalBackendManager: class {
            hasLocalInstallation() { return false; }
            getSnapshot() { return null; }
            async stop() {}
          },
          probePanelEndpoint: async (url) => ({ ok: true, url }),
        };
      }
      return requireMainDependency(id);
    },
  }, { filename: mainPath });
  await startup;

  const [launcher] = windows;
  const { webContents } = launcher;
  const profile = { id: "saved-remote", name: "Example", url: "https://panel.example/" };
  upsertRemote(path.join(dataDir, "connections.json"), profile);
  await assert.rejects(
    ipcHandlers.get("desktop:connect-remote")(
      { sender: webContents, senderFrame: webContents.mainFrame },
      { ...profile, url: "https://other.example.org" },
    ),
    /Use Add Remote Panel/,
  );
  const result = await ipcHandlers.get("desktop:connect-remote")(
    { sender: webContents, senderFrame: webContents.mainFrame },
    profile,
  );
  const [, panel] = windows;
  assert.equal(result.committed, true);
  assert.equal(launcher.visible, false);
  assert.equal(panel.visible, true);
  assert.equal(launcher.options.webPreferences.partition, LAUNCHER_PARTITION);
  assert.equal(panel.options.webPreferences.partition, getRemotePartitionName(profile.id));
  return { windows, iconPath, dataDir, sessions };
}

test("Launcher and remote Panel share the packaged Linux identity and window icon", async (t) => {
  const { windows, iconPath } = await launchRemotePanel(t, false);
  const { desktopName, build } = require("../../package.json");
  const { entry } = build.linux.desktop;
  assert.equal(desktopName, "onx-manager.desktop");
  assert.equal(build.linux.syncDesktopName, true);
  assert.equal(entry.Name, "ONX Manager");
  assert.equal(entry.StartupWMClass, path.basename(desktopName, ".desktop"));
  assert.equal(entry.Icon, entry.StartupWMClass);
  for (const win of windows) {
    assert.deepEqual(win.identity, { name: entry.Name, desktopName });
    assert.equal(win.options.icon.file, iconPath);
    assert.equal(win.appliedIcon?.file, iconPath);
  }
});

test("an empty native image leaves the resolved constructor icon path in place", async (t) => {
  const { windows, iconPath } = await launchRemotePanel(t, true);
  for (const win of windows) {
    assert.equal(win.options.icon, iconPath);
    assert.equal(win.appliedIcon, undefined);
  }
});

test("only matching panel drag downloads save to the Desktop without overwriting", async (t) => {
  const { windows: [launcher, panel], dataDir, sessions } = await launchRemotePanel(t, false);
  const session = sessions.get(panel.options.webPreferences.partition);
  const url = "https://panel.example/api/v1/servers/a/files/download?path=a.txt&desktop_drag=1";
  const item = (target = url) => Object.assign(new EventEmitter(), {
    getURLChain: () => [target],
    getFilename: () => "a.txt",
    setSavePath(destination) { this.destination = destination; },
  });
  fs.writeFileSync(path.join(dataDir, "a.txt"), "original");
  const wrongSender = item();
  session.emit("will-download", {}, wrongSender, launcher.webContents);
  assert.equal(wrongSender.destination, undefined);
  const wrongOrigin = item(url.replace("panel.example", "elsewhere.example"));
  session.emit("will-download", {}, wrongOrigin, panel.webContents);
  assert.equal(wrongOrigin.destination, undefined);
  const dragged = item();
  session.emit("will-download", {}, dragged, panel.webContents);
  assert.equal(dragged.destination, path.join(dataDir, "a (1).txt"));
  const simultaneous = item();
  session.emit("will-download", {}, simultaneous, panel.webContents);
  assert.equal(simultaneous.destination, path.join(dataDir, "a (2).txt"));
  panel.emit("closed");
  assert.equal(session.listenerCount("will-download"), 0);
});

test("launcher.html uses Obsidian Graphite tokens, inline X-and-ring SVG, and single-row local actions", () => {
  const html = fs.readFileSync(path.join(desktopRoot, "src", "launcher.html"), "utf8");

  // Obsidian Graphite palette tokens
  assert.match(html, /--bg:\s*#08090e/);
  assert.match(html, /--card:\s*#11141f/);
  assert.match(html, /--elevated:\s*#171b29/);
  assert.match(html, /--accent:\s*#2563eb/);

  // Inline X-and-ring SVG instead of static PNG header image
  assert.doesNotMatch(html, /<img[^>]+icon\.png/);
  assert.match(html, /<svg[^>]+class="brand-mark"/);

  // Single-row local actions at desktop width + narrow-viewport wrap fallback
  assert.match(html, /\.local-actions\s*\{[^}]*flex-wrap:\s*nowrap/s);
  assert.match(html, /@media\s*\(max-width:\s*480px\)\s*\{\s*\.local-actions\s*\{\s*flex-wrap:\s*wrap/s);
  assert.match(html, /class="row local-actions"/);
  assert.match(html, /id="btn-restart-local"[^>]*>Restart<\/button>/);

  // Mandatory public Minecraft disclaimer
  assert.match(html, /Not an official Minecraft product/i);
});

test("launcher.html carries every skin, mode, and corner token set with a strict CSP", () => {
  const html = fs.readFileSync(path.join(desktopRoot, "src", "launcher.html"), "utf8");

  assert.match(html, /<html[^>]*data-mode="dark"[^>]*data-skin="graphite"[^>]*data-corners="rounded"/);
  for (const skin of ["graphite", "azure", "emerald", "amethyst", "amber", "crimson"]) {
    assert.match(html, new RegExp(`\\[data-skin="${skin}"\\]\\[data-mode="dark"\\]`), skin);
    assert.match(html, new RegExp(`\\[data-skin="${skin}"\\]\\[data-mode="light"\\]`), skin);
  }
  assert.match(html, /\[data-skin="azure"\]\[data-mode="dark"\][\s\S]*?--accent-primary:\s*#7faad1/);
  assert.match(html, /\[data-skin="graphite"\]\[data-mode="light"\][\s\S]*?--surface-page:\s*#f4f4f5/);
  assert.match(html, /\[data-skin="crimson"\]\[data-mode="light"\][\s\S]*?--accent-primary:\s*#a83e50/);
  assert.match(html, /\[data-corners="rounded"\][\s\S]*?--radius-card:\s*14px/);
  assert.match(html, /\[data-corners="sharp"\][\s\S]*?--radius-card:\s*3px/);
  assert.match(html, /\.card\s*\{[^}]*border-radius:\s*var\(--radius-card\)/s);

  assert.doesNotMatch(html, /<script(?![^>]*\bsrc=)[^>]*>/i, "no inline script blocks");
  assert.doesNotMatch(html, /\sonclick\s*=/i, "no inline click handlers");
});

test("launcher applyAppearance validates values and sets document attributes", () => {
  const { applyAppearance, normalizeAppearance } = require("../launcher.js");
  const attrs = new Map();
  const toggled = [];
  const fakeDoc = {
    documentElement: {
      setAttribute: (name, value) => attrs.set(name, value),
      dataset: {},
      classList: {
        toggle: (name, force) => toggled.push([name, force]),
      },
    },
  };

  assert.deepEqual(normalizeAppearance({ mode: "light", skin: "amber", corners: "sharp" }), {
    mode: "light",
    skin: "amber",
    corners: "sharp",
  });
  const applied = applyAppearance({ mode: "light", skin: "amber", corners: "sharp" }, fakeDoc);
  assert.deepEqual(applied, { mode: "light", skin: "amber", corners: "sharp" });
  assert.equal(attrs.get("data-mode"), "light");
  assert.equal(attrs.get("data-skin"), "amber");
  assert.equal(attrs.get("data-corners"), "sharp");
  assert.deepEqual(toggled, [["dark", false]]);

  const fallback = applyAppearance({ mode: "x", skin: "y", corners: "z" }, fakeDoc);
  assert.deepEqual(fallback, { mode: "dark", skin: "graphite", corners: "rounded" });
  assert.equal(attrs.get("data-skin"), "graphite");
});

test("launcher.html stacks local controls and saved panels above the collapsible form", () => {
  const html = fs.readFileSync(path.join(desktopRoot, "src", "launcher.html"), "utf8");
  const launcherJs = fs.readFileSync(path.join(desktopRoot, "src", "launcher.js"), "utf8");

  // Full-width rows leave room for remote actions.
  assert.match(html, /\.shell\s*\{[^}]*max-width:\s*860px/s);
  assert.match(html, /class="stack"/);
  assert.match(html, /\.stack\s*\{[^}]*display:\s*grid/s);
  assert.match(html, /\.stack\s*\{[^}]*grid-template-columns:\s*minmax\(0, 1fr\)/s);
  assert.match(html, /\.stack\s*\{[^}]*align-items:\s*start/s);

  // Local Panel title and live status pill share one header row
  assert.match(html, /class="card-head"[\s\S]*?<h2>Local Panel<\/h2>[\s\S]*?id="backend-status-text"/);

  // Saved panels render before the disclosure toggle and connect form
  const savedIndex = html.indexOf('id="saved-remotes-wrap"');
  const toggleIndex = html.indexOf('id="btn-toggle-add-remote"');
  const formIndex = html.indexOf('id="remote-form"');
  assert.ok(savedIndex > -1 && formIndex > -1, "saved list and remote form must both exist");
  assert.ok(savedIndex < formIndex, "saved remotes must appear above the remote form");
  assert.ok(toggleIndex > savedIndex && toggleIndex < formIndex, "toggle must sit between saved list and form");
  assert.match(html, /id="btn-toggle-add-remote"[^>]*aria-controls="remote-form"/);
  assert.match(html, /Add Remote Panel/);
  assert.match(html, /id="add-remote-chevron"/);

  // No saved panels: form stays open. Saved panels: form collapses behind the toggle.
  assert.match(launcherJs, /btnToggleAddRemote\.style\.display = "none"/);
  assert.match(launcherJs, /setAddRemoteFormOpen\(true\)/);
  assert.match(launcherJs, /setAddRemoteFormOpen\(false\)/);
  assert.match(launcherJs, /remoteForm\.style\.display = open \? "block" : "none"/);
  assert.match(launcherJs, /btnToggleAddRemote\.addEventListener\("click"/);
});

test("launcher cleanErrorMessage strips Electron IPC wrapper prefixes", () => {
  const { cleanErrorMessage } = require("../launcher.js");

  assert.equal(
    cleanErrorMessage(
      "Error invoking remote method 'desktop:connect-remote': Error: Could not reach https://example.com (host not found). Verify the URL and that ONX Manager is running.",
    ),
    "Could not reach https://example.com (host not found). Verify the URL and that ONX Manager is running.",
  );
  assert.equal(
    cleanErrorMessage("Error invoking remote method 'desktop:probe-remote': Probe failed."),
    "Probe failed.",
  );
  assert.equal(cleanErrorMessage("Error: Something broke"), "Something broke");
  assert.equal(cleanErrorMessage("Could not reach https://example.com."), "Could not reach https://example.com.");
  assert.equal(cleanErrorMessage(""), "");
  assert.equal(cleanErrorMessage(undefined), undefined);

  // The launcher source must route remote errors through the formatter
  const launcherJs = fs.readFileSync(path.join(desktopRoot, "src", "launcher.js"), "utf8");
  assert.match(launcherJs, /remoteStatus\.textContent = cleanErrorMessage\(text\)/);
});
