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

const { LAUNCHER_PARTITION, LOCAL_PARTITION, getRemotePartitionName, loadStore, upsertRemote } = require("../connectionsStore.js");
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

async function launchRemotePanel(t, windowImageEmpty, options = {}) {
  const mode = options.mode || "remote";
  const trayThrows = Boolean(options.trayThrows);
  const localPort = options.localPort || 48123;
  const localOrigin = `http://127.0.0.1:${localPort}`;
  const dataDir = fs.mkdtempSync(path.join(tmpdir(), "onx-window-icons-"));
  t.after(() => fs.rmSync(dataDir, { recursive: true, force: true }));
  const windows = [];
  const identity = {};
  const ipcHandlers = new Map();
  const sessions = new Map();
  const storageEvents = [];
  const externals = [];
  const shellControl = { reject: false };
  const dialogControl = { response: 1, reject: false, calls: [] };
  const trays = [];
  const trayTemplates = [];
  const processHandlers = {};
  const noop = () => {};
  let startup;

  // Synthetic capability token file for the real token reader; never printed.
  const localInstallDir = path.join(dataDir, "local-install");
  const capabilityDir = path.join(localInstallDir, "backend", "config", "local-authority");
  fs.mkdirSync(capabilityDir, { recursive: true });
  if (process.platform !== "win32") fs.chmodSync(capabilityDir, 0o700);
  const syntheticToken = `SYNTHETIC${"x".repeat(34)}`;
  const capabilityFile = path.join(capabilityDir, "capability");
  fs.writeFileSync(capabilityFile, `${syntheticToken}\n`, { encoding: "ascii", mode: 0o600 });
  if (process.platform !== "win32") fs.chmodSync(capabilityFile, 0o600);

  class TestWindow extends EventEmitter {
    constructor(options2) {
      super();
      this.options = options2;
      this.identity = { ...identity };
      this.destroyed = false;
      this.focused = false;
      this.showCalls = 0;
      this.focusCalls = 0;
      this.executeJavaScriptImpl = async () => undefined;
      this.webContents = Object.assign(new EventEmitter(), {
        mainFrame: { url: "" },
        sentMessages: [],
        getURL: () => this.webContents.mainFrame.url,
        setWindowOpenHandler: (handler) => {
          this.webContents.windowOpenHandler = handler;
        },
        isFocused: () => this.focused,
        executeJavaScript: (...args) => this.executeJavaScriptImpl(...args),
        send: (channel, payload) => {
          this.webContents.sentMessages.push([channel, payload]);
        },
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
    isDestroyed() { return this.destroyed; }
    isMinimized() { return false; }
    restore() { this.restored = true; }
    show() { this.visible = true; this.showCalls++; }
    hide() { this.visible = false; }
    focus() { this.focusCalls++; }
    destroy() {
      if (this.destroyed) return;
      this.destroyed = true;
      this.visible = false;
      this.emit("closed");
    }
  }
  TestWindow.fromWebContents = (contents) =>
    windows.find((win) => win.webContents === contents) || null;

  const iconPath = path.join(desktopRoot, "assets", "icons", "512x512.png");
  const backendInstances = [];
  class FakeLocalBackendManager {
    constructor(opts = {}) {
      this._opts = opts;
      this.status = "stopped";
      this.port = null;
      this.probeHost = "127.0.0.1";
      this.child = null;
      this.installDir = localInstallDir;
      this.startCalls = 0;
      this.stopCalls = 0;
      backendInstances.push(this);
    }

    hasLocalInstallation() { return mode === "local"; }

    getSnapshot() {
      return {
        status: this.status,
        port: this.port,
        url: this.port ? `http://127.0.0.1:${this.port}` : null,
        installDir: this.installDir,
        error: null,
      };
    }

    ownsOrigin(origin) {
      return Boolean(
        this.status === "running" && this.child && this.child.exitCode === null &&
        this.child.signalCode === null && this.port &&
        new URL(this.getSnapshot().url).origin === origin,
      );
    }

    async start() {
      this.startCalls++;
      this.status = "running";
      this.port = localPort;
      this.child = { pid: 4242, exitCode: null, signalCode: null };
      this._opts.onStatusChange?.(this.getSnapshot());
      return this.getSnapshot();
    }

    async stop() {
      this.stopCalls++;
      this.status = "stopped";
      this.child = null;
      this.port = null;
      this._opts.onStatusChange?.(this.getSnapshot());
      return this.getSnapshot();
    }

    async restart() {
      await this.stop();
      return this.start();
    }

    getLogs() { return []; }
  }

  const fakeElectron = {
    app: Object.assign(new EventEmitter(), {
      setName: (name) => { identity.name = name; },
      setDesktopName: (name) => { identity.desktopName = name; },
      getPath: () => dataDir,
      getVersion: () => "0.1.1",
      isPackaged: false,
      commandLine: { appendSwitch: noop },
      requestSingleInstanceLock: () => true,
      whenReady: () => ({ then: (initialize) => { startup = initialize(); } }),
      quit: noop,
      exit: noop,
    }),
    BrowserWindow: TestWindow,
    ipcMain: { handle: (channel, handler) => ipcHandlers.set(channel, handler) },
    Menu: { setApplicationMenu: noop, buildFromTemplate: (template) => template },
    Tray: class extends EventEmitter {
      constructor() {
        super();
        if (trayThrows) throw new Error("tray unavailable");
        trays.push(this);
      }

      setToolTip() {}

      setContextMenu(menu) {
        this.template = menu;
        trayTemplates.push(menu);
      }
    },
    dialog: {
      showMessageBox: async (win, opts) => {
        dialogControl.calls.push({ win, opts });
        if (dialogControl.reject) throw new Error("dialog unavailable");
        return { response: dialogControl.response };
      },
    },
    shell: {
      openExternal: async (url) => {
        externals.push(url);
        if (shellControl.reject) throw new Error("openExternal unavailable");
      },
    },
    nativeImage: {
      createFromPath: (file) => ({
        file,
        isEmpty: () => windowImageEmpty && file === iconPath,
        resize: noop,
      }),
      createEmpty: () => ({ isEmpty: () => true, resize: noop }),
    },
    session: {
      fromPartition: (partition) => {
        if (!sessions.has(partition)) {
          const ses = Object.assign(new EventEmitter(), {
            setPermissionRequestHandler: noop,
            setPermissionCheckHandler: noop,
            webRequest: {
              beforeSendHandler: null,
              headersReceivedHandler: null,
              onBeforeSendHeaders(handler) { this.beforeSendHandler = handler; },
              onHeadersReceived(handler) { this.headersReceivedHandler = handler; },
            },
            clearStorageData: async () => { storageEvents.push(`clearStorageData:${partition}`); },
            clearAuthCache: async () => { storageEvents.push(`clearAuthCache:${partition}`); },
            clearCache: async () => { storageEvents.push(`clearCache:${partition}`); },
          });
          sessions.set(partition, ses);
        }
        return sessions.get(partition);
      },
    },
  };
  const mainPath = path.join(desktopRoot, "src", "main.js");
  const requireMainDependency = createRequire(mainPath);
  const mainModule = { exports: {} };
  vm.runInNewContext(fs.readFileSync(mainPath, "utf8"), {
    __dirname: path.dirname(mainPath),
    console,
    process: {
      platform: "linux",
      argv: ["--chooser"],
      env: {},
      resourcesPath: dataDir,
      on: (event, handler) => { processHandlers[event] = handler; },
    },
    setTimeout,
    clearTimeout,
    setImmediate,
    clearImmediate,
    URL,
    Buffer,
    module: mainModule,
    require: (id) => {
      if (id === "electron") return fakeElectron;
      if (id === "./backendManager") {
        return {
          LocalBackendManager: FakeLocalBackendManager,
          probePanelEndpoint: async (url) => ({ ok: true, url }),
        };
      }
      return requireMainDependency(id);
    },
  }, { filename: mainPath });
  await startup;

  const [launcher] = windows;
  const { webContents } = launcher;
  const senderEvent = { sender: webContents, senderFrame: webContents.mainFrame };
  let panel;
  if (mode === "local") {
    const localResult = await ipcHandlers.get("desktop:connect-local")(senderEvent);
    [, panel] = windows;
    assert.equal(localResult.status, "running");
    assert.equal(launcher.visible, false);
    assert.equal(panel.visible, true);
    assert.equal(panel.options.webPreferences.partition, LOCAL_PARTITION);
  } else {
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
    [, panel] = windows;
    assert.equal(result.committed, true);
    assert.equal(launcher.visible, false);
    assert.equal(panel.visible, true);
    assert.equal(launcher.options.webPreferences.partition, LAUNCHER_PARTITION);
    assert.equal(panel.options.webPreferences.partition, getRemotePartitionName(profile.id));
  }
  const flush = async () => {
    await new Promise((resolve) => setImmediate(resolve));
    await new Promise((resolve) => setTimeout(resolve, 0));
    await new Promise((resolve) => setImmediate(resolve));
  };
  return {
    windows,
    iconPath,
    dataDir,
    sessions,
    ipcHandlers,
    backend: backendInstances[0],
    trays,
    trayTemplates,
    dialogControl,
    externals,
    shellControl,
    storageEvents,
    processHandlers,
    localInstallDir,
    localPort,
    localOrigin,
    mainExports: mainModule.exports,
    flush,
    syntheticToken,
  };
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

function makeDragItem({ target, filename = "a.txt", gesture = true }) {
  return Object.assign(new EventEmitter(), {
    getURLChain: () => (Array.isArray(target) ? target : [target]),
    getFilename: () => filename,
    ...(gesture === "missing" ? {} : { hasUserGesture: () => gesture }),
    setSavePath(destination) { this.destination = destination; },
  });
}

function makeDownloadEvent() {
  return {
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
  };
}

test("only matching local panel drag downloads save to the Desktop without overwriting", async (t) => {
  const { windows: [launcher, panel], dataDir, sessions, localOrigin } =
    await launchRemotePanel(t, false, { mode: "local" });
  const session = sessions.get(panel.options.webPreferences.partition);
  const url = `${localOrigin}/api/v1/servers/a/files/download?path=a.txt&desktop_drag=1`;
  fs.writeFileSync(path.join(dataDir, "a.txt"), "original");

  const wrongSender = makeDragItem({ target: url });
  const wrongSenderEvent = makeDownloadEvent();
  session.emit("will-download", wrongSenderEvent, wrongSender, launcher.webContents);
  assert.equal(wrongSender.destination, undefined);
  assert.equal(wrongSenderEvent.defaultPrevented, false);

  const wrongOrigin = makeDragItem({ target: url.replace("127.0.0.1", "elsewhere.example") });
  const wrongOriginEvent = makeDownloadEvent();
  session.emit("will-download", wrongOriginEvent, wrongOrigin, panel.webContents);
  assert.equal(wrongOrigin.destination, undefined);
  assert.equal(wrongOriginEvent.defaultPrevented, false);

  const dragged = makeDragItem({ target: url });
  const draggedEvent = makeDownloadEvent();
  session.emit("will-download", draggedEvent, dragged, panel.webContents);
  assert.equal(dragged.destination, path.join(dataDir, "a (1).txt"));
  assert.equal(draggedEvent.defaultPrevented, false);
  const simultaneous = makeDragItem({ target: url });
  session.emit("will-download", makeDownloadEvent(), simultaneous, panel.webContents);
  assert.equal(simultaneous.destination, path.join(dataDir, "a (2).txt"));
  panel.emit("closed");
  assert.equal(session.listenerCount("will-download"), 0);
});

test("remote panel drag download with gesture leaves native Save As untouched, without gesture or dangerous names is prevented", async (t) => {
  const { windows: [launcher, panel], sessions } = await launchRemotePanel(t, false);
  const session = sessions.get(panel.options.webPreferences.partition);
  const url = "https://panel.example/api/v1/servers/a/files/download?path=a.txt&desktop_drag=1";

  const remoteGesture = makeDragItem({ target: url, gesture: true });
  const remoteGestureEvent = makeDownloadEvent();
  session.emit("will-download", remoteGestureEvent, remoteGesture, panel.webContents);
  assert.equal(remoteGesture.destination, undefined, "remote must not silently setSavePath");
  assert.equal(remoteGestureEvent.defaultPrevented, false, "Electron native dialog handles it");

  for (const gesture of [false, "missing"]) {
    const item = makeDragItem({ target: url, gesture });
    const event = makeDownloadEvent();
    session.emit("will-download", event, item, panel.webContents);
    assert.equal(item.destination, undefined);
    assert.equal(event.defaultPrevented, true, `gesture=${String(gesture)} must preventDefault`);
  }

  const dangerous = makeDragItem({ target: url, filename: "evil.EXE", gesture: true });
  const dangerousEvent = makeDownloadEvent();
  session.emit("will-download", dangerousEvent, dangerous, panel.webContents);
  assert.equal(dangerous.destination, undefined);
  assert.equal(dangerousEvent.defaultPrevented, true);
  assert.equal(launcher.visible, false);
});

test("local panel drag download blocks missing gesture and every dangerous extension or device name", async (t) => {
  const { windows: [launcher, panel], dataDir, sessions, localOrigin } =
    await launchRemotePanel(t, false, { mode: "local" });
  const session = sessions.get(panel.options.webPreferences.partition);
  const url = `${localOrigin}/api/v1/servers/a/files/download?path=x&desktop_drag=1`;

  for (const gesture of [false, "missing"]) {
    const item = makeDragItem({ target: url, filename: "notes.txt", gesture });
    const event = makeDownloadEvent();
    session.emit("will-download", event, item, panel.webContents);
    assert.equal(item.destination, undefined);
    assert.equal(event.defaultPrevented, true, `gesture=${String(gesture)} must preventDefault`);
  }

  const dangerousExtensions = [
    "desktop", "lnk", "url", "bat", "cmd", "exe", "msi", "ps1", "sh", "vbs", "scr", "com", "appimage",
  ];
  const dangerousNames = [];
  for (const ext of dangerousExtensions) {
    dangerousNames.push(
      `payload.${ext}`,
      `payload.${ext.toUpperCase()}`,
      `PaYlOaD.${ext.split("").map((ch, i) => (i % 2 ? ch.toUpperCase() : ch)).join("")}`,
      `payload.${ext}.`,
      `payload.${ext}...`,
      `payload.${ext}   `,
      `.${ext}`,
    );
  }
  for (const device of ["CON", "PRN", "AUX", "NUL", "COM1", "COM5", "COM9", "LPT1", "LPT9"]) {
    dangerousNames.push(
      device,
      device.toLowerCase(),
      `${device}.txt`,
      `${device.toLowerCase()}.dat`,
      `${device}.`,
      `${device}   `,
      `${device} .txt`,
      `${device}...`,
    );
  }
  dangerousNames.push("CoN.TxT", "cOm1", "LpT9.ExE", "con.txt.", "aux.EXE   ");

  for (const filename of dangerousNames) {
    const item = makeDragItem({ target: url, filename, gesture: true });
    const event = makeDownloadEvent();
    session.emit("will-download", event, item, panel.webContents);
    assert.equal(item.destination, undefined, `${filename} must not setSavePath`);
    assert.equal(event.defaultPrevented, true, `${filename} must preventDefault`);
  }

  for (const filename of ["console.txt", "com10.txt", "auxiliary.txt", "archive.tar.gz"]) {
    const item = makeDragItem({ target: url, filename, gesture: true });
    const event = makeDownloadEvent();
    session.emit("will-download", event, item, panel.webContents);
    assert.equal(event.defaultPrevented, false, `${filename} is safe`);
    assert.equal(item.destination, path.join(dataDir, filename));
  }
  assert.equal(launcher.visible, false);
});

function invokeBeforeSendHeaders(session, url, requestHeaders) {
  let result;
  session.webRequest.beforeSendHandler({ url, requestHeaders }, (out) => {
    result = out.requestHeaders;
  });
  return result;
}

function capabilityKeys(headers) {
  return Object.keys(headers).filter(
    (key) => key.toLowerCase() === "x-onx-local-capability",
  );
}

test("webRequest listener strips mixed-case capability duplicates and adds token only for exact live owned local origin", async (t) => {
  const { sessions, localOrigin } = await launchRemotePanel(t, false, { mode: "local" });
  const session = sessions.get(LOCAL_PARTITION);
  assert.equal(typeof session.webRequest.beforeSendHandler, "function");
  const spoofed = {
    Accept: "application/json",
    "x-onx-local-capability": "spoofed-one",
    "X-ONX-LOCAL-CAPABILITY": "spoofed-two",
    "X-Onx-Local-Capability": "spoofed-three",
  };

  const exact = invokeBeforeSendHeaders(session, `${localOrigin}/api/v1/servers`, { ...spoofed });
  assert.deepEqual(capabilityKeys(exact), ["X-ONX-Local-Capability"]);
  assert.match(exact["X-ONX-Local-Capability"], /^[A-Za-z0-9_-]{43}$/);
  assert.notEqual(exact["X-ONX-Local-Capability"], "spoofed-one");
  assert.notEqual(exact["X-ONX-Local-Capability"], "spoofed-two");
  assert.notEqual(exact["X-ONX-Local-Capability"], "spoofed-three");
  assert.equal(exact.Accept, "application/json");

  const redirectedUrls = [
    "http://127.0.0.1:9999/api/v1/servers",
    `${localOrigin.replace("127.0.0.1", "localhost")}/api/v1/servers`,
    "https://panel.example/api/v1/servers",
    "http://127.0.0.1.evil.example/api/v1/servers",
    `${localOrigin}/../api/v1/servers`.replace("/../", "/../"),
  ];
  for (const url of redirectedUrls) {
    const headers = invokeBeforeSendHeaders(session, url, { ...spoofed });
    if (url.endsWith("/api/v1/servers") && new URL(url).origin === localOrigin) continue;
    assert.deepEqual(capabilityKeys(headers), [], `${url} must not receive capability`);
    assert.equal(headers.Accept, "application/json");
  }
});

test("capability mediation revokes when owned backend dies or crashes", async (t) => {
  const { sessions, backend, localOrigin } = await launchRemotePanel(t, false, { mode: "local" });
  const session = sessions.get(LOCAL_PARTITION);
  const url = `${localOrigin}/api/v1/servers`;
  const spoofed = { "x-ONX-local-CAPABILITY": "spoofed-value" };

  assert.equal(capabilityKeys(invokeBeforeSendHeaders(session, url, { ...spoofed })).length, 1);

  backend.child = null;
  assert.deepEqual(capabilityKeys(invokeBeforeSendHeaders(session, url, { ...spoofed })), []);

  backend.child = { pid: 4242, exitCode: null, signalCode: null };
  assert.equal(capabilityKeys(invokeBeforeSendHeaders(session, url, { ...spoofed })).length, 1);

  backend.status = "error";
  backend.child = null;
  backend.port = null;
  backend._opts.onStatusChange(backend.getSnapshot());
  assert.deepEqual(capabilityKeys(invokeBeforeSendHeaders(session, url, { ...spoofed })), []);

  backend.status = "running";
  backend.port = 48123;
  backend.child = { pid: 4242, exitCode: null, signalCode: null };
  assert.deepEqual(
    capabilityKeys(invokeBeforeSendHeaders(session, url, { ...spoofed })),
    [],
    "cleared active origin must stay revoked until a new local load",
  );
});

test("capability mediation revokes on explicit local stop and destroys hidden local panel", async (t) => {
  const harness = await launchRemotePanel(t, false, { mode: "local" });
  const { windows: [launcher, panel], sessions, backend, localOrigin } = harness;
  const session = sessions.get(LOCAL_PARTITION);
  const url = `${localOrigin}/api/v1/servers`;
  assert.equal(
    capabilityKeys(invokeBeforeSendHeaders(session, url, { "X-ONX-Local-Capability": "spoof" })).length,
    1,
  );

  await harness.ipcHandlers.get("desktop:stop-local")({
    sender: launcher.webContents,
    senderFrame: launcher.webContents.mainFrame,
  });
  await harness.flush();
  assert.equal(backend.status, "stopped");
  assert.equal(panel.destroyed, true, "local stop must destroy the local panel");
  assert.deepEqual(
    capabilityKeys(invokeBeforeSendHeaders(session, url, { "X-ONX-Local-Capability": "spoof" })),
    [],
  );
});

test("capability mediation revokes on committed local panel load failure", async (t) => {
  const harness = await launchRemotePanel(t, false, { mode: "local" });
  const { windows: [, panel], sessions, localOrigin } = harness;
  const session = sessions.get(LOCAL_PARTITION);
  const url = `${localOrigin}/api/v1/servers`;
  assert.equal(
    capabilityKeys(invokeBeforeSendHeaders(session, url, { "X-ONX-Local-Capability": "spoof" })).length,
    1,
  );

  panel.webContents.emit(
    "did-fail-load",
    {},
    -105,
    "ERR_NAME_NOT_RESOLVED",
    `${localOrigin}/`,
    true,
  );
  await harness.flush();
  assert.deepEqual(
    capabilityKeys(invokeBeforeSendHeaders(session, url, { "X-ONX-Local-Capability": "spoof" })),
    [],
  );
});

test("capturePanelAppearance recovers within 250ms and rejects poisoned or malformed JSON", async (t) => {
  const harness = await launchRemotePanel(t, false, { mode: "local" });
  const { windows: [, panel], dataDir, mainExports } = harness;
  assert.equal(typeof mainExports.capturePanelAppearance, "function");
  const storedAppearance = () => loadStore(path.join(dataDir, "connections.json")).appearance;
  const before = storedAppearance();

  panel.executeJavaScriptImpl = () => new Promise(() => {});
  let started = Date.now();
  assert.equal(await mainExports.capturePanelAppearance(panel), null);
  assert.ok(Date.now() - started < 2000, "hanging page JS must hit the 250ms recovery");
  assert.deepEqual(storedAppearance(), before);

  panel.executeJavaScriptImpl = () =>
    new Promise((resolve) =>
      setTimeout(() => resolve(JSON.stringify({ mode: "light" })), 600),
    );
  assert.equal(await mainExports.capturePanelAppearance(panel), null);
  assert.deepEqual(storedAppearance(), before);

  panel.executeJavaScriptImpl = async () => ({ mode: "light", skin: "azure" });
  assert.equal(await mainExports.capturePanelAppearance(panel), null);
  assert.deepEqual(storedAppearance(), before);

  panel.executeJavaScriptImpl = async () => "not-json{";
  assert.equal(await mainExports.capturePanelAppearance(panel), null);
  assert.deepEqual(storedAppearance(), before);

  panel.executeJavaScriptImpl = async () => "[1,2,3]";
  assert.equal(await mainExports.capturePanelAppearance(panel), null);
  assert.deepEqual(storedAppearance(), before);

  panel.executeJavaScriptImpl = async () =>
    '{"mode":"light","skin":"azure","corners":"sharp","__proto__":{"polluted":"yes"}}';
  const captured = await mainExports.capturePanelAppearance(panel);
  assert.deepEqual(captured.appearance, { mode: "light", skin: "azure", corners: "sharp" });
  assert.equal({}.polluted, undefined);
  assert.equal(Object.prototype.polluted, undefined);
  assert.deepEqual(storedAppearance(), captured.appearance);

  panel.executeJavaScriptImpl = async () => {
    throw new Error("page JS unavailable");
  };
  assert.equal(await mainExports.capturePanelAppearance(panel), null);
  assert.deepEqual(storedAppearance(), captured.appearance);
});

test("navigation and redirects never open externally; popups need native activation, focus, and dialog confirmation", async (t) => {
  const harness = await launchRemotePanel(t, false, { mode: "local" });
  const { windows: [launcher, panel], dialogControl, externals, shellControl, localOrigin, flush } = harness;
  const navEvent = () => ({
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
  });
  const launcherFileUrl = pathToFileURL(path.join(desktopRoot, "src", "launcher.html")).href;

  let event = navEvent();
  launcher.webContents.emit("will-navigate", event, "https://evil.example/phish");
  assert.equal(event.defaultPrevented, true);
  event = navEvent();
  launcher.webContents.emit("will-navigate", event, launcherFileUrl);
  assert.equal(event.defaultPrevented, false);
  event = navEvent();
  launcher.webContents.emit("will-redirect", event, "https://evil.example/phish");
  assert.equal(event.defaultPrevented, true);
  event = navEvent();
  launcher.webContents.emit("will-redirect", event, launcherFileUrl);
  assert.equal(event.defaultPrevented, false);

  event = navEvent();
  panel.webContents.emit("will-navigate", event, "https://evil.example/phish");
  assert.equal(event.defaultPrevented, true);
  event = navEvent();
  panel.webContents.emit("will-navigate", event, `${localOrigin}/servers`);
  assert.equal(event.defaultPrevented, false);
  event = navEvent();
  panel.webContents.emit("will-redirect", event, "https://evil.example/phish");
  assert.equal(event.defaultPrevented, true);
  event = navEvent();
  panel.webContents.emit("will-redirect", event, `${localOrigin}/servers`);
  assert.equal(event.defaultPrevented, false);
  assert.deepEqual(externals, []);

  assert.equal(typeof launcher.webContents.windowOpenHandler, "function");
  assert.equal(typeof panel.webContents.windowOpenHandler, "function");
  launcher.focused = true;
  panel.focused = true;

  let dialogCount = dialogControl.calls.length;
  assert.equal(
    launcher.webContents.windowOpenHandler({ url: "https://example.com/unactivated" }).action,
    "deny",
  );
  await flush();
  assert.equal(dialogControl.calls.length, dialogCount);
  assert.deepEqual(externals, []);

  launcher.webContents.emit("before-mouse-event", {}, { type: "mouseDown" });
  launcher.webContents.windowOpenHandler({ url: "https://example.com/mouse-down" });
  await flush();
  assert.equal(dialogControl.calls.length, dialogCount);
  assert.deepEqual(externals, []);

  launcher.webContents.emit("before-mouse-event", {}, { type: "mouseUp" });
  assert.equal(
    launcher.webContents.windowOpenHandler({ url: "https://example.com/confirmed" }).action,
    "deny",
  );
  await flush();
  assert.equal(dialogControl.calls.length, dialogCount + 1);
  assert.equal(dialogControl.calls.at(-1).win, launcher);
  assert.equal(dialogControl.calls.at(-1).opts.detail, "https://example.com/confirmed");
  assert.deepEqual(externals, ["https://example.com/confirmed"]);

  launcher.webContents.windowOpenHandler({ url: "https://example.com/consumed" });
  await flush();
  assert.equal(dialogControl.calls.length, dialogCount + 1);
  assert.deepEqual(externals, ["https://example.com/confirmed"]);

  launcher.focused = false;
  launcher.webContents.emit("before-mouse-event", {}, { type: "mouseUp" });
  launcher.webContents.windowOpenHandler({ url: "https://example.com/unfocused" });
  await flush();
  assert.equal(dialogControl.calls.length, dialogCount + 1);
  launcher.focused = true;

  panel.webContents.emit("before-input-event", {}, { type: "keyDown", key: "Enter" });
  panel.webContents.windowOpenHandler({ url: "https://example.com/panel-enter" });
  await flush();
  assert.equal(dialogControl.calls.at(-1).win, panel);
  assert.deepEqual(externals, ["https://example.com/confirmed", "https://example.com/panel-enter"]);

  dialogCount = dialogControl.calls.length;
  launcher.webContents.emit("before-mouse-event", {}, { type: "mouseUp" });
  launcher.webContents.windowOpenHandler({ url: "file:///etc/passwd" });
  launcher.webContents.emit("before-mouse-event", {}, { type: "mouseUp" });
  launcher.webContents.windowOpenHandler({ url: "javascript:alert(1)" });
  await flush();
  assert.equal(dialogControl.calls.length, dialogCount);

  dialogControl.response = 0;
  launcher.webContents.emit("before-mouse-event", {}, { type: "mouseUp" });
  launcher.webContents.windowOpenHandler({ url: "https://example.com/cancelled" });
  await flush();
  assert.equal(dialogControl.calls.length, dialogCount + 1);
  assert.equal(externals.includes("https://example.com/cancelled"), false);
  dialogControl.response = 1;

  dialogControl.reject = true;
  launcher.webContents.emit("before-mouse-event", {}, { type: "mouseUp" });
  launcher.webContents.windowOpenHandler({ url: "https://example.com/dialog-fails" });
  await flush();
  assert.equal(externals.includes("https://example.com/dialog-fails"), false);
  dialogControl.reject = false;

  shellControl.reject = true;
  launcher.webContents.emit("before-mouse-event", {}, { type: "mouseUp" });
  launcher.webContents.windowOpenHandler({ url: "https://example.com/shell-fails" });
  await flush();
  assert.equal(dialogControl.calls.at(-1).opts.detail, "https://example.com/shell-fails");
  shellControl.reject = false;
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

test("launcher resets remote form and refreshes saved remotes after save and status changes", async () => {
  class FakeClassList {
    constructor() { this._set = new Set(); }

    add(name) { this._set.add(name); }
    remove(name) { this._set.delete(name); }
    contains(name) { return this._set.has(name); }

    toggle(name, force) {
      const present = force === undefined ? !this._set.has(name) : Boolean(force);
      if (present) this._set.add(name);
      else this._set.delete(name);
      return present;
    }
  }

  class FakeElement {
    constructor(tagName = "div") {
      this.tagName = tagName.toUpperCase();
      this.children = [];
      this.style = {};
      this.classList = new FakeClassList();
      this._textContent = "";
      this.value = "";
      this.checked = false;
      this.disabled = false;
      this.readOnly = false;
      this.dataset = {};
      this.resetCalls = 0;
      this._listeners = new Map();
      this._attrs = new Map();
    }

    get textContent() { return this._textContent; }
    set textContent(value) {
      this._textContent = String(value);
      this.children = [];
    }

    set innerHTML(value) {
      this._innerHTML = value;
      if (value === "") this.children = [];
    }

    get innerHTML() { return this._innerHTML || ""; }

    appendChild(child) {
      this.children.push(child);
      return child;
    }

    append(...children) {
      for (const child of children) this.appendChild(child);
    }

    addEventListener(type, handler) {
      if (!this._listeners.has(type)) this._listeners.set(type, []);
      this._listeners.get(type).push(handler);
    }

    async dispatch(type, event = {}) {
      const results = [];
      for (const handler of this._listeners.get(type) || []) {
        results.push(handler(event));
      }
      await Promise.all(results);
    }

    setAttribute(name, value) { this._attrs.set(name, String(value)); }
    getAttribute(name) { return this._attrs.get(name) ?? null; }
    removeAttribute(name) { this._attrs.delete(name); }
    focus() { this.focused = true; }
    select() {}

    reset() {
      this.resetCalls++;
      for (const input of this._resetInputs || []) input.value = "";
    }
  }

  const elementIds = [
    "backend-dot", "backend-status-text", "local-setup-card", "local-setup-cmd",
    "btn-copy-setup-cmd", "local-splash", "local-error", "backend-logs",
    "btn-connect-local", "btn-stop-local", "btn-restart-local", "btn-toggle-logs",
    "chk-auto-start-local", "remote-form", "remote-name", "remote-url",
    "remote-status", "btn-test-remote", "btn-connect-remote",
    "saved-remotes-wrap", "saved-remotes", "btn-toggle-add-remote", "add-remote-chevron",
  ];
  const byId = new Map(elementIds.map((id) => [id, new FakeElement(id === "remote-form" ? "form" : "div")]));
  const remoteForm = byId.get("remote-form");
  const remoteNameInput = byId.get("remote-name");
  const remoteUrlInput = byId.get("remote-url");
  remoteForm._resetInputs = [remoteNameInput, remoteUrlInput];
  const fakeDocument = {
    documentElement: new FakeElement("html"),
    body: new FakeElement("body"),
    getElementById: (id) => byId.get(id) || null,
    createElement: (tag) => new FakeElement(tag),
    createTextNode: (text) => ({ textContent: String(text) }),
  };

  const savedRemote = { id: "r1", name: "Example", url: "https://example.com" };
  const api = {
    _statusCallback: null,
    lastConnect: null,
    async getState() {
      return {
        store: { remotes: [] },
        hasLocalInstall: true,
        platform: "linux",
        autoStartLocal: true,
        backend: { status: "stopped", port: null, error: null },
        appearance: { mode: "dark", skin: "graphite", corners: "rounded" },
      };
    },
    onStatusChange(callback) { this._statusCallback = callback; },
    async connectRemote(profile) {
      this.lastConnect = profile;
      return {
        committed: true,
        store: {
          remotes: [
            { id: profile.id || savedRemote.id, name: profile.name, url: profile.url },
          ],
        },
      };
    },
    async probeRemote() { return { ok: true }; },
    async connectLocal() {},
    async stopLocal() {},
    async restartBackend() {},
    async setAutoStartLocal() {},
    async deleteRemote() { return { remotes: [] }; },
    async getBackendLogs() { return []; },
  };

  const launcherPath = path.join(desktopRoot, "src", "launcher.js");
  vm.runInNewContext(fs.readFileSync(launcherPath, "utf8"), {
    window: { onxDesktop: api },
    document: fakeDocument,
    console,
    setTimeout,
    clearTimeout,
    URL,
    module: { exports: {} },
  }, { filename: launcherPath });
  await new Promise((resolve) => setImmediate(resolve));
  await new Promise((resolve) => setImmediate(resolve));

  const savedWrap = byId.get("saved-remotes-wrap");
  const savedList = byId.get("saved-remotes");
  const btnConnectRemote = byId.get("btn-connect-remote");
  const remoteStatus = byId.get("remote-status");
  const collectText = (element) =>
    [element._textContent || "", ...element.children.map(collectText)].join(" ");
  const findButton = (label) => {
    const queue = [...savedList.children];
    while (queue.length) {
      const current = queue.shift();
      if (current.tagName === "BUTTON" && current.textContent === label) return current;
      queue.push(...current.children);
    }
    return null;
  };

  assert.equal(savedWrap.style.display, "none");

  remoteNameInput.value = "Example";
  remoteUrlInput.value = "https://example.com";
  await remoteForm.dispatch("submit", { preventDefault() {} });
  assert.equal(remoteForm.resetCalls >= 1, true);
  assert.equal(remoteNameInput.value, "");
  assert.equal(remoteUrlInput.value, "");
  assert.equal(remoteUrlInput.readOnly, false);
  assert.equal(btnConnectRemote.textContent, "Connect & Save");
  assert.equal(remoteStatus.style.display, "none");
  assert.equal(savedWrap.style.display, "block");
  assert.equal(savedList.children.length, 1);
  assert.match(collectText(savedList), /Example/);
  assert.match(collectText(savedList), /https:\/\/example\.com/);

  const editButton = findButton("Edit");
  assert.ok(editButton, "saved remote must expose an Edit button");
  await editButton.dispatch("click", {});
  assert.equal(remoteNameInput.value, "Example");
  assert.equal(remoteUrlInput.value, "https://example.com");
  assert.equal(remoteUrlInput.readOnly, true);
  assert.equal(btnConnectRemote.textContent, "Save & Connect");

  const replacement = { id: "r2", name: "Other Panel", url: "https://other.example" };
  api._statusCallback({
    store: { remotes: [replacement] },
    target: { mode: "remote", url: replacement.url },
    hasLocalInstall: true,
    platform: "linux",
    backend: { status: "running", port: 8000, error: null },
  });
  assert.equal(remoteNameInput.value, "", "status for a committed remote must reset the edit form");
  assert.equal(remoteUrlInput.value, "");
  assert.equal(remoteUrlInput.readOnly, false);
  assert.equal(btnConnectRemote.textContent, "Connect & Save");
  assert.equal(savedList.children.length, 1);
  assert.match(collectText(savedList), /Other Panel/);
  assert.doesNotMatch(collectText(savedList), /Example/);

  const secondEdit = findButton("Edit");
  assert.ok(secondEdit);
  await secondEdit.dispatch("click", {});
  assert.equal(remoteNameInput.value, "Other Panel");
  api._statusCallback({
    store: { remotes: [] },
    target: { mode: "launcher", url: null },
    hasLocalInstall: true,
    platform: "linux",
    backend: { status: "stopped", port: null, error: null },
  });
  assert.equal(remoteNameInput.value, "", "status without the edited remote must reset the form");
  assert.equal(btnConnectRemote.textContent, "Connect & Save");
  assert.equal(savedWrap.style.display, "none");
  assert.equal(savedList.children.length, 0);
});
