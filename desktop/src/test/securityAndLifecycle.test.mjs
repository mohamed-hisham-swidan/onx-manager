import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";
import vm from "node:vm";

import backendManagerModule from "../backendManager.js";
import connectionsStoreModule from "../connectionsStore.js";
import coordinatorModule from "../connectionCoordinator.js";
import securityPolicyModule from "../securityPolicy.js";

const { LocalBackendManager } = backendManagerModule;
const { getRemotePartitionName, loadStore, upsertRemote } = connectionsStoreModule;
const { ConnectionCoordinator } = coordinatorModule;
const {
  isAllowedPermission,
  readLocalCapabilityToken,
  shouldAttachLocalCapability,
  validateLauncherSender,
  validatePanelSender,
} = securityPolicyModule;

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_DIR = path.resolve(__dirname, "..");

test("launcher.html enforces hardened CSP, has no inline handlers, and accepts schemeless remote URLs", () => {
  const html = fs.readFileSync(path.join(SRC_DIR, "launcher.html"), "utf8");
  assert.match(html, /default-src 'self'/);
  assert.match(html, /object-src 'none'/);
  assert.match(html, /base-uri 'none'/);
  assert.match(html, /form-action 'none'/);
  assert.match(html, /id="remote-url"[^>]*type="text"/);
  assert.doesNotMatch(html, /\son[a-z]+\s*=/i, "launcher.html must not contain inline event handlers");
  assert.doesNotMatch(html, /<script(?![^>]*\bsrc=)[^>]*>/i, "launcher.html must not contain inline <script> blocks");
  assert.match(html, /\.alert\.info/);
  assert.match(html, /id="local-setup-card"/);
  assert.match(html, /class="setup-cmd-box"/);
  assert.match(html, /id="btn-copy-setup-cmd"/);
  assert.match(html, /id="btn-stop-local"/);
  assert.match(html, /id="chk-auto-start-local"/);
  assert.match(html, /Start Local Panel automatically/);
  assert.match(html, /Install Local Panel \(one-time setup\)/);
  // Keep both cards in a single column so saved origins have the full width.
  assert.match(html, /\.stack\s*\{[^}]*display:\s*grid;/);
  assert.match(html, /\.stack\s*\{[^}]*grid-template-columns:\s*minmax\(0, 1fr\);/);
  assert.match(html, /\.shell\s*\{[^}]*max-width:\s*860px;/);
  assert.match(html, /id="btn-toggle-add-remote"/);
  assert.doesNotMatch(html, /\bRestart Backend\b/i);
  assert.doesNotMatch(html, /\blocal backend\b/i);
});

test("main.js enforces strict launcher vs panel IPC allowlists, navigation/redirect guards, and permission handlers", () => {
  const mainJs = fs.readFileSync(path.join(SRC_DIR, "main.js"), "utf8");
  const preloadJs = fs.readFileSync(path.join(SRC_DIR, "preload.js"), "utf8");
  const panelPreloadJs = fs.readFileSync(path.join(SRC_DIR, "panelPreload.js"), "utf8");

  assert.match(mainJs, /function assertLauncherSender\(event\)/);
  assert.match(mainJs, /function assertPanelSender\(event\)/);
  assert.match(mainJs, /webContents\.on\("will-navigate"/);
  assert.match(mainJs, /webContents\.on\("will-redirect"/);
  assert.match(mainJs, /setPermissionRequestHandler/);
  assert.match(mainJs, /setPermissionCheckHandler/);
  assert.match(mainJs, /clearStorageData/);
  assert.match(mainJs, /clearAuthCache/);
  assert.match(mainJs, /process\.on\("SIGINT"/);
  assert.match(mainJs, /process\.on\("SIGTERM"/);
  assert.doesNotMatch(mainJs, /certificate-error|ignore-certificate-errors|rejectUnauthorized:\s*false/);

  const expectedLauncherChannels = [
    "desktop:get-state",
    "desktop:connect-local",
    "desktop:connect-remote",
    "desktop:probe-remote",
    "desktop:delete-remote",
    "desktop:restart-backend",
    "desktop:stop-local",
    "desktop:set-auto-start-local",
    "desktop:open-launcher",
    "desktop:get-backend-logs",
  ];
  const expectedAllChannels = [...expectedLauncherChannels, "desktop:panel-switch-connection"];
  const actualChannels = [...mainJs.matchAll(/ipcMain\.handle\("(desktop:[^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(
    actualChannels,
    expectedAllChannels,
    "IPC channel allowlist must match the audited desktop:* channels exactly",
  );

  const preloadChannels = [...preloadJs.matchAll(/ipcRenderer\.invoke\("(desktop:[^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(preloadChannels, expectedLauncherChannels);

  const panelPreloadChannels = [...panelPreloadJs.matchAll(/ipcRenderer\.invoke\("(desktop:[^"]+)"/g)].map(
    (m) => m[1],
  );
  assert.deepEqual(panelPreloadChannels, ["desktop:panel-switch-connection"]);

  const launcherGuards = [...mainJs.matchAll(/assertLauncherSender\(evt\)/g)];
  assert.equal(launcherGuards.length, expectedLauncherChannels.length);

  const panelGuards = [...mainJs.matchAll(/assertPanelSender\(evt\)/g)];
  assert.equal(panelGuards.length, 1);

  // desktop:status-change must only ever be sent to launcherWindow, never panelWindow
  assert.match(mainJs, /launcherWindow\.webContents\.send\("desktop:status-change"/);
  assert.doesNotMatch(mainJs, /panelWindow\.webContents\.send\("desktop:status-change"/);
});

test("validateLauncherSender and validatePanelSender strictly enforce window, mainFrame, and origin boundaries", () => {
  const launcherFileUrl = "file:///app/desktop/src/launcher.html";
  const launcherMainFrame = { url: launcherFileUrl };
  const launcherSubFrame = { url: launcherFileUrl };
  const launcherWindow = {
    isDestroyed: () => false,
    webContents: { mainFrame: launcherMainFrame },
  };

  assert.doesNotThrow(() =>
    validateLauncherSender(
      { sender: launcherWindow.webContents, senderFrame: launcherMainFrame },
      { launcherWindow, launcherFileUrl },
    ),
  );

  // Subframe must be rejected even with matching URL
  assert.throws(
    () =>
      validateLauncherSender(
        { sender: launcherWindow.webContents, senderFrame: launcherSubFrame },
        { launcherWindow, launcherFileUrl },
      ),
    /main frame/i,
  );

  // Missing senderFrame must be rejected (no fallback to webContents.getURL())
  assert.throws(
    () =>
      validateLauncherSender(
        {
          sender: { ...launcherWindow.webContents, getURL: () => launcherFileUrl },
          senderFrame: null,
        },
        { launcherWindow, launcherFileUrl },
      ),
    /Unauthorized IPC caller/i,
  );

  // Panel sender validation
  const panelMainFrame = { url: "https://vps.example.com/servers" };
  const panelWindow = {
    isDestroyed: () => false,
    webContents: { mainFrame: panelMainFrame },
  };
  assert.doesNotThrow(() =>
    validatePanelSender(
      { sender: panelWindow.webContents, senderFrame: panelMainFrame },
      {
        panelWindow,
        activeTarget: { mode: "remote", url: "https://vps.example.com" },
      },
    ),
  );

  // Cross-origin panel frame must be rejected
  const foreignFrame = { url: "https://evil.example.com/" };
  const foreignPanelWindow = {
    isDestroyed: () => false,
    webContents: { mainFrame: foreignFrame },
  };
  assert.throws(
    () =>
      validatePanelSender(
        { sender: foreignPanelWindow.webContents, senderFrame: foreignFrame },
        {
          panelWindow: foreignPanelWindow,
          activeTarget: { mode: "remote", url: "https://vps.example.com" },
        },
      ),
    /origin mismatch/i,
  );
});

test("permission policy denies sensitive device permissions and allows only safe clipboard write", () => {
  assert.equal(isAllowedPermission("clipboard-sanitized-write"), true);
  assert.equal(isAllowedPermission("media"), false);
  assert.equal(isAllowedPermission("geolocation"), false);
  assert.equal(isAllowedPermission("notifications"), false);
  assert.equal(isAllowedPermission("usb"), false);
  assert.equal(isAllowedPermission("display-capture"), false);
});

test("local capability mediation attaches only to exact loopback origin and validates token file permissions", () => {
  assert.equal(
    shouldAttachLocalCapability("http://127.0.0.1:8000/api/v1/servers", "http://127.0.0.1:8000"),
    true,
  );
  assert.equal(
    shouldAttachLocalCapability("http://127.0.0.1:9000/api/v1/servers", "http://127.0.0.1:8000"),
    false,
  );
  assert.equal(
    shouldAttachLocalCapability("https://vps.example.com/api/v1/servers", "http://127.0.0.1:8000"),
    false,
  );
  assert.equal(
    shouldAttachLocalCapability("https://vps.example.com/api/v1/servers", "https://vps.example.com"),
    false,
  );

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-cap-test-"));
  try {
    const capDir = path.join(tmpDir, "backend", "config", "local-authority");
    fs.mkdirSync(capDir, { recursive: true });
    if (process.platform !== "win32") {
      fs.chmodSync(capDir, 0o700);
    }
    const validToken = "A".repeat(43);
    const capFile = path.join(capDir, "capability");
    fs.writeFileSync(capFile, `${validToken}\n`, { encoding: "ascii", mode: 0o600 });
    if (process.platform !== "win32") {
      fs.chmodSync(capFile, 0o600);
    }
    assert.equal(readLocalCapabilityToken(tmpDir), validToken);

    // Unsafe permissions must be rejected on POSIX
    if (process.platform !== "win32") {
      fs.chmodSync(capFile, 0o644);
      assert.equal(readLocalCapabilityToken(tmpDir), null);
    }
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("ConnectionCoordinator fences late local startup when chooser is opened", async () => {
  const coord = new ConnectionCoordinator();
  let resolveStart;
  const startPromise = new Promise((r) => {
    resolveStart = r;
  });

  let loaded = false;
  let committed = false;
  const connectPromise = coord.connectLocal({
    startBackend: () => startPromise,
    loadPanel: async () => {
      loaded = true;
      return { ok: true };
    },
    commitPanel: async () => {
      committed = true;
    },
    persistActiveLocal: () => {},
  });

  // User opens chooser before local backend finishes starting
  coord.openChooser();
  resolveStart({ status: "running", url: "http://127.0.0.1:8000" });

  const result = await connectPromise;
  assert.equal(result.committed, false);
  assert.equal(result.cancelled, true);
  assert.equal(loaded, false);
  assert.equal(committed, false);
  assert.equal(coord.getActiveTarget().mode, "launcher");
});

test("ConnectionCoordinator cancels superseded remote A when remote B connects, and preserves incumbent on failure", async () => {
  const coord = new ConnectionCoordinator();
  let resolveProbeA;
  let abortedA = false;
  let persisted = [];
  let stoppedLocalCount = 0;

  const promiseA = coord.connectRemote(
    { name: "VPS A", url: "https://a.example.com" },
    {
      probeRemote: (_url, { signal }) =>
        new Promise((resolve) => {
          signal.addEventListener("abort", () => {
            abortedA = true;
          });
          resolveProbeA = resolve;
        }),
      loadPanel: async () => ({ ok: true }),
      commitPanel: async () => {},
      persistRemote: (p) => {
        persisted.push(p);
        return { store: {}, entry: p };
      },
      stopLocalBackend: async () => {
        stoppedLocalCount += 1;
      },
    },
  );

  // Immediately start connecting to VPS B, superseding A
  const promiseB = coord.connectRemote(
    { name: "VPS B", url: "https://b.example.com" },
    {
      probeRemote: async () => ({ ok: true, url: "https://b.example.com" }),
      loadPanel: async () => ({ ok: true }),
      commitPanel: async () => {},
      persistRemote: (p) => {
        persisted.push(p);
        return { store: {}, entry: p };
      },
      stopLocalBackend: async () => {
        stoppedLocalCount += 1;
      },
    },
  );

  // Late resolution of A must be discarded
  resolveProbeA({ ok: true, url: "https://a.example.com" });

  const [resA, resB] = await Promise.all([promiseA, promiseB]);
  assert.equal(abortedA, true);
  assert.equal(resA.committed, false);
  assert.equal(resA.cancelled, true);
  assert.equal(resB.committed, true);
  assert.equal(persisted.length, 1);
  assert.equal(persisted[0].url, "https://b.example.com");
  // Connecting to a remote panel never stops the local panel.
  assert.equal(stoppedLocalCount, 0);
  assert.equal(coord.getActiveTarget().url, "https://b.example.com");

  // Failed candidate C must NOT persist or stop incumbent
  await assert.rejects(
    () =>
      coord.connectRemote(
        { name: "Bad VPS", url: "https://bad.example.com" },
        {
          probeRemote: async () => ({ ok: true, url: "https://bad.example.com" }),
          loadPanel: async () => ({ ok: false, error: "TLS handshake failed" }),
          commitPanel: async () => {},
          persistRemote: (p) => {
            persisted.push(p);
            return { store: {}, entry: p };
          },
          stopLocalBackend: async () => {
            stoppedLocalCount += 1;
          },
        },
      ),
    /TLS handshake failed/,
  );
  assert.equal(persisted.length, 1);
  assert.equal(stoppedLocalCount, 0);
  assert.equal(coord.getActiveTarget().url, "https://b.example.com");
});

test("LocalBackendManager snapshot honors custom probeHost and aborts cleanly on stop", async () => {
  const mgr = new LocalBackendManager({ installDir: path.resolve(SRC_DIR, "..", "..") });
  mgr.port = 8123;
  mgr.probeHost = "192.168.1.50";
  assert.equal(mgr.getSnapshot().url, "http://192.168.1.50:8123");

  await mgr.stop();
  assert.equal(mgr._aborted, true);
  assert.equal(mgr.status, "stopped");
});

test("LocalBackendManager configures 12s graceful shutdown window and detached POSIX group", () => {
  const bmJs = fs.readFileSync(path.join(SRC_DIR, "backendManager.js"), "utf8");
  assert.match(bmJs, /spawnOpts\.detached\s*=\s*true/);
  assert.match(bmJs, /process\.kill\(-proc\.pid,\s*sig\)/);
  assert.match(bmJs, /12000/);
  assert.match(bmJs, /"--loop",\s*"asyncio"/);
});

test("launcher.js Linux Copy Command includes --mode=local while preserving Windows install.ps1", () => {
  const launcherJs = fs.readFileSync(path.join(SRC_DIR, "launcher.js"), "utf8");
  assert.match(
    launcherJs,
    /raw\.githubusercontent\.com\/mohamed-hisham-swidan\/onx-manager\/master\/install\.sh \| bash -s -- --mode=local/,
  );
  assert.match(launcherJs, /archive\/refs\/heads\/master\.zip/);
  assert.match(launcherJs, /install\.ps1/);
  assert.match(launcherJs, /navigator\.clipboard/);
  assert.match(launcherJs, /api\.stopLocal/);
  assert.match(launcherJs, /api\.setAutoStartLocal/);
  assert.doesNotMatch(launcherJs, /Starting local backend/i);
  assert.doesNotMatch(launcherJs, /Backend crashed unexpectedly/i);
});

test("connectRemote leaves the local panel running by default", async () => {
  const counter = { stops: 0 };
  const coord = new ConnectionCoordinator();
  const result = await coord.connectRemote(
    { name: "VPS", url: "https://vps.example.com" },
    {
      probeRemote: async () => ({ ok: true, url: "https://vps.example.com" }),
      loadPanel: async () => ({ ok: true }),
      commitPanel: async () => {},
      persistRemote: (p) => ({ store: {}, entry: p }),
      // Even if a caller passes a stop hook, remote connect must not use it.
      stopLocalBackend: async () => {
        counter.stops += 1;
      },
    },
  );
  assert.equal(result.committed, true);
  assert.equal(counter.stops, 0);
  assert.equal(coord.getActiveTarget().mode, "remote");
});

test("failed remote connection preserves incumbent and chooser remains the recovery path", async () => {
  const coord = new ConnectionCoordinator();
  let persisted = 0;
  let stops = 0;
  await assert.rejects(
    () =>
      coord.connectRemote(
        { name: "Down VPS", url: "https://down.example.com" },
        {
          probeRemote: async () => ({
            ok: false,
            error: "Could not reach https://down.example.com (ECONNREFUSED).",
          }),
          loadPanel: async () => ({ ok: true }),
          commitPanel: async () => {},
          persistRemote: (p) => {
            persisted += 1;
            return { store: {}, entry: p };
          },
          stopLocalBackend: async () => {
            stops += 1;
          },
        },
      ),
    /ECONNREFUSED/,
  );
  assert.equal(persisted, 0);
  assert.equal(stops, 0);
  coord.openChooser({ remoteError: "Could not reach remote panel." });
  assert.equal(coord.getActiveTarget().mode, "launcher");
  assert.match(coord.lastRemoteError, /Could not reach remote panel/);
});

test("launcher keeps local panel independent: no stop warning or keep-running toggle", () => {
  const html = fs.readFileSync(path.join(SRC_DIR, "launcher.html"), "utf8");
  const launcherJs = fs.readFileSync(path.join(SRC_DIR, "launcher.js"), "utf8");
  const mainJs = fs.readFileSync(path.join(SRC_DIR, "main.js"), "utf8");
  const coordinatorJs = fs.readFileSync(path.join(SRC_DIR, "connectionCoordinator.js"), "utf8");
  assert.doesNotMatch(html, /Connecting to a remote server will stop the local panel/);
  assert.doesNotMatch(html, /id="local-running-notice"/);
  assert.doesNotMatch(html, /id="chk-keep-local-running"/);
  assert.doesNotMatch(html, /Keep local panel running in background/);
  assert.doesNotMatch(launcherJs, /updateLocalRunningNotice|shouldKeepLocalRunning|keepLocalRunning/);
  assert.doesNotMatch(mainJs, /keepLocalRunning/);
  assert.doesNotMatch(coordinatorJs, /stopLocalBackend|keptLocalRunning/);
  // The explicit Stop control on the Local Panel card remains available.
  assert.match(html, /id="btn-stop-local"/);
  // Delayed-stop shutdown behaviour is asserted behaviourally in the fake
  // Electron lifecycle tests below (shared stop across before-quit/signals).
});

test("committed remote panel load failure surfaces the chooser with a remote error", () => {
  const mainJs = fs.readFileSync(path.join(SRC_DIR, "main.js"), "utf8");
  assert.match(mainJs, /Could not reach remote panel/);
  assert.match(mainJs, /openChooser\(\{ remoteError \}\)/);
  assert.match(mainJs, /"desktop:panel-switch-connection"/);
});

test("panel session fallback headers add CSP only when an HTML response lacks one", () => {
  const noop = () => {};
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-main-headers-"));
  try {
    const fakeElectron = {
      app: Object.assign(new EventEmitter(), {
        setName: noop,
        setDesktopName: noop,
        getName: () => "ONX Manager",
        getPath: () => dataDir,
        getVersion: () => "0.1.1",
        commandLine: { appendSwitch: noop },
        requestSingleInstanceLock: () => true,
        whenReady: () => ({ then: noop }),
        quit: noop,
        exit: noop,
      }),
      BrowserWindow: class {},
      ipcMain: { handle: noop },
      Menu: { setApplicationMenu: noop, buildFromTemplate: noop },
      Tray: class {},
      nativeImage: { createFromPath: () => ({ isEmpty: () => true }) },
      session: { fromPartition: () => ({}) },
      shell: { openExternal: noop },
    };
    const mainPath = path.join(SRC_DIR, "main.js");
    const requireMain = createRequire(mainPath);
    const mod = { exports: {} };
    vm.runInNewContext(
      fs.readFileSync(mainPath, "utf8"),
      {
        __dirname: SRC_DIR,
        process: { platform: "linux", argv: [], on: noop },
        setTimeout,
        clearTimeout,
        URL,
        module: mod,
        require: (id) => (id === "electron" ? fakeElectron : requireMain(id)),
      },
      { filename: mainPath },
    );
    const helpers = mod.exports;
    assert.equal(typeof helpers.withPanelFallbackSecurityHeaders, "function");
    assert.equal(typeof helpers.onPanelHeadersReceived, "function");

    const added = helpers.withPanelFallbackSecurityHeaders({
      url: "https://panel.example.com/",
      responseHeaders: { "Content-Type": ["text/html; charset=utf-8"] },
    });
    const fallbackCsp = added["Content-Security-Policy"][0];
    assert.match(fallbackCsp, /default-src 'self'/);
    assert.match(fallbackCsp, /object-src 'none'/);
    assert.match(fallbackCsp, /frame-ancestors 'none'/);
    assert.match(fallbackCsp, /connect-src 'self' ws: wss:/);
    assert.match(fallbackCsp, /img-src 'self' data: blob: https:/);
    assert.equal([...added["X-Content-Type-Options"]].join(","), "nosniff");

    const existing = {
      "content-security-policy": ["default-src 'none'"],
      "Content-Type": ["text/html; charset=utf-8"],
    };
    const preserved = helpers.withPanelFallbackSecurityHeaders({
      url: "https://panel.example.com/",
      responseHeaders: existing,
    });
    assert.equal([...preserved["content-security-policy"]].join(","), "default-src 'none'");
    assert.equal(preserved["X-Content-Type-Options"], undefined);

    const json = helpers.withPanelFallbackSecurityHeaders({
      url: "https://panel.example.com/api/v1/status",
      responseHeaders: { "Content-Type": ["application/json"] },
    });
    assert.equal(json["Content-Security-Policy"], undefined);

    let callbackHeaders = null;
    helpers.onPanelHeadersReceived(
      {
        url: "https://panel.example.com/servers",
        responseHeaders: { "content-type": "text/html" },
      },
      ({ responseHeaders }) => {
        callbackHeaders = responseHeaders;
      },
    );
    assert.match(callbackHeaders["Content-Security-Policy"][0], /default-src 'self'/);

    const mainJs = fs.readFileSync(mainPath, "utf8");
    assert.match(mainJs, /onHeadersReceived/);
    assert.match(mainJs, /configureSessionSecurity\(panelSession, true\)/);
    assert.match(mainJs, /localStorage\.getItem\('onx_theme'\)/);
    assert.match(mainJs, /localStorage\.getItem\('onx_skin'\)/);
    assert.match(mainJs, /localStorage\.getItem\('onx_corner_style'\)/);
    assert.match(mainJs, /appearance: normalizeAppearance\(store\.appearance\)/);
  } finally {
    fs.rmSync(dataDir, { recursive: true, force: true });
  }
});

test("standalone packaged builds check /opt/onx-manager and respect autoStartLocal and --chooser", () => {
  const bmJs = fs.readFileSync(path.join(SRC_DIR, "backendManager.js"), "utf8");
  const mainJs = fs.readFileSync(path.join(SRC_DIR, "main.js"), "utf8");
  assert.match(bmJs, /\/opt\/onx-manager/);
  assert.match(mainJs, /!app\.isPackaged \|\| backendManager\.hasLocalInstallation\(\)/);
  assert.match(mainJs, /store\.autoStartLocal !== false/);
  assert.match(mainJs, /process\.argv\.includes\("--chooser"\)/);
  assert.match(mainJs, /new ConnectionCoordinator\(\)/);
  assert.match(mainJs, /function stopLocalPanel/);
});

// --- UI lifecycle supervisor (fake Electron VM) ---

function makeBeforeQuitEvent() {
  return {
    defaultPrevented: false,
    preventDefault() {
      this.defaultPrevented = true;
    },
  };
}

function flushMainLifecycle() {
  return new Promise((resolve) => setImmediate(resolve));
}

async function loadMainLifecycleHarness({ trayThrows = false } = {}) {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-main-life-"));
  const windows = [];
  const trayTemplates = [];
  const trays = [];
  const ipc = new Map();
  const sessions = new Map();
  const events = [];
  const processHandlers = {};
  const quitCalls = [];
  const exitCalls = [];
  const backends = [];
  class FakeBackendManager extends LocalBackendManager {
    constructor(options) {
      super({ ...options, installDir: dataDir });
      this.startCalls = 0;
      this.stopCalls = 0;
      backends.push(this);
    }
    hasLocalInstallation() { return true; }
    own(status) {
      this.status = status;
      this.port = 48123;
      this.child = { pid: 4242, exitCode: null, signalCode: null };
      return this.child;
    }
    async start() {
      this.startCalls++;
      this.own("running");
      return this.getSnapshot();
    }
    async stop() {
      this.stopCalls++;
      this.status = "stopped";
      this.child = null;
      this.port = null;
    }
  }

  class FakeBrowserWindow extends EventEmitter {
    constructor(options) {
      super();
      this.options = options;
      this.destroyed = false;
      this.focused = false;
      this.showCalls = 0;
      this.focusCalls = 0;
      this.webContents = Object.assign(new EventEmitter(), {
        mainFrame: { url: "" },
        getURL: () => this.webContents.mainFrame.url,
        send() {},
        setWindowOpenHandler: (handler) => {
          this.webContents.windowOpenHandler = handler;
        },
        isFocused: () => this.focused,
        executeJavaScript: async () => undefined,
        reload() {},
        reloadIgnoringCache() {},
        toggleDevTools() {},
      });
      windows.push(this);
    }
    async loadURL(url) {
      this.webContents.mainFrame.url = url;
      this.webContents.emit("did-finish-load");
    }
    async loadFile(filePath) { this.webContents.mainFrame.url = pathToFileURL(filePath).href; }
    isDestroyed() { return Boolean(this.destroyed); }
    isMinimized() { return false; }
    restore() { this.restored = true; }
    show() { this.visible = true; this.showCalls++; }
    hide() { this.visible = false; }
    focus() { this.focusCalls++; }
    setMenuBarVisibility() {}
    setIcon() {}
    destroy() {
      if (this.destroyed) return;
      this.destroyed = true;
      this.visible = false;
      events.push(`destroy:${windows.indexOf(this)}`);
      this.emit("closed");
    }
  }
  FakeBrowserWindow.fromWebContents = (contents) =>
    windows.find((win) => win.webContents === contents) || null;

  const fakeSession = {
    fromPartition: (partition) => {
      if (!sessions.has(partition)) {
        const cookies = Object.assign(new EventEmitter(), {
          flushCalls: 0,
          flushStore: async () => {
            cookies.flushCalls += 1;
            events.push(`flush:${partition}:cookies`);
          },
        });
        sessions.set(partition, Object.assign(new EventEmitter(), {
          partition,
          cookies,
          setPermissionRequestHandler() {},
          setPermissionCheckHandler() {},
          webRequest: {
            beforeSendHandler: null,
            headersReceivedHandler: null,
            onBeforeSendHeaders(handler) { this.beforeSendHandler = handler; },
            onHeadersReceived(handler) { this.headersReceivedHandler = handler; },
          },
          clearStorageData: async () => { events.push(`clear:${partition}:storage`); },
          clearAuthCache: async () => { events.push(`clear:${partition}:auth`); },
          clearCache: async () => { events.push(`clear:${partition}:cache`); },
        }));
      }
      return sessions.get(partition);
    },
  };
  class FakeTray extends EventEmitter {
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
  }
  const fakeImage = { isEmpty: () => true };
  const fakeApp = Object.assign(new EventEmitter(), {
    setName() {},
    setDesktopName() {},
    getName: () => "ONX Manager",
    getVersion: () => "0.1.1",
    getAppPath: () => SRC_DIR,
    getPath: () => dataDir,
    isPackaged: false,
    commandLine: { appendSwitch() {} },
    requestSingleInstanceLock: () => true,
    whenReady: () => Promise.resolve(),
    quit: () => quitCalls.push(1),
    exit: (code) => exitCalls.push(code),
  });
  const fakeElectron = {
    app: fakeApp,
    BrowserWindow: FakeBrowserWindow,
    Menu: { setApplicationMenu() {}, buildFromTemplate: (template) => template },
    Tray: FakeTray,
    ipcMain: { handle: (channel, handler) => ipc.set(channel, handler) },
    nativeImage: { createFromPath: () => fakeImage, createEmpty: () => fakeImage },
    session: fakeSession,
    dialog: { showMessageBox: async () => ({ response: 1 }) },
    shell: { openExternal: async () => {} },
  };
  const fakeProcess = {
    platform: "linux",
    argv: ["electron", "--chooser"],
    env: {},
    resourcesPath: dataDir,
    on: (event, handler) => { processHandlers[event] = handler; },
  };

  const mainPath = path.join(SRC_DIR, "main.js");
  const requireMain = createRequire(mainPath);
  const mod = { exports: {} };
  vm.runInNewContext(
    fs.readFileSync(mainPath, "utf8"),
    {
      __dirname: SRC_DIR,
      process: fakeProcess,
      console: { log: console.log, error: console.error, warn: () => {} },
      Buffer,
      URL,
      setTimeout,
      clearTimeout,
      module: mod,
      require: (id) =>
        id === "electron"
          ? fakeElectron
          : id.startsWith("./backendManager")
            ? {
                LocalBackendManager: FakeBackendManager,
                probePanelEndpoint: async (url) => ({ ok: true, url }),
              }
            : requireMain(id),
    },
    { filename: mainPath },
  );
  await flushMainLifecycle();

  return {
    app: fakeApp,
    windows,
    ipc,
    sessions,
    events,
    dataDir,
    processHandlers,
    quitCalls,
    exitCalls,
    backend: () => backends[0],
    tray: () => trays[0],
    trayItems: () => trayTemplates.flat(),
    dispose() {
      fs.rmSync(dataDir, { recursive: true, force: true });
    },
  };
}

async function flushLifecycleMany(times = 5) {
  for (let i = 0; i < times; i++) {
    await flushMainLifecycle();
  }
}

function emitWindowClose(win) {
  const event = makeBeforeQuitEvent();
  win.emit("close", event);
  if (!event.defaultPrevented && !win.isDestroyed()) {
    win.destroy();
  }
  return event;
}

function launcherSenderEvent(harness) {
  const launcher = harness.windows[0];
  return { sender: launcher.webContents, senderFrame: launcher.webContents.mainFrame };
}

async function connectLocalPanelViaIpc(harness) {
  const launcher = harness.windows[0];
  const snapshot = await harness.ipc.get("desktop:connect-local")(launcherSenderEvent(harness));
  await flushLifecycleMany(3);
  const panel = harness.windows.at(-1);
  assert.equal(snapshot.status, "running");
  assert.equal(panel.panelTarget?.mode, "local");
  assert.equal(launcher.visible, false);
  return { launcher, panel, snapshot };
}

async function connectRemotePanelViaIpc(harness, profile) {
  upsertRemote(path.join(harness.dataDir, "connections.json"), profile);
  const result = await harness.ipc.get("desktop:connect-remote")(
    launcherSenderEvent(harness),
    profile,
  );
  await flushLifecycleMany(3);
  const panel = harness.windows.at(-1);
  assert.equal(result.committed, true);
  assert.equal(panel.panelTarget?.mode, "remote");
  assert.equal(panel.panelTarget?.profileId, profile.id);
  return { panel, result };
}

test("supervisor survives window-all-closed and implicit before-quit while backend running/starting, even without tray", async () => {
  const harness = await loadMainLifecycleHarness({ trayThrows: true });
  try {
    const backend = harness.backend();
    assert.ok(backend, "whenReady must create the backend supervisor even when tray creation fails");
    assert.ok(harness.windows.length >= 1, "launcher must be created even when tray creation fails");

    const child = { pid: 4242, exitCode: null, kill() {}, once() {} };
    for (const status of ["running", "starting"]) {
      backend.status = status;
      backend.child = child;
      backend.port = 48123;
      backend._startingPromise = status === "starting" ? Promise.resolve() : null;
      backend._reconcilerChild = null;
      const quitBefore = harness.quitCalls.length;
      const stopBefore = backend.stopCalls;

      const close = makeBeforeQuitEvent();
      const launcher = harness.windows[0];
      launcher.show();
      launcher.emit("close", close);
      assert.equal(close.defaultPrevented, true);
      assert.equal(launcher.visible, false);
      harness.app.emit("window-all-closed");
      await flushMainLifecycle();
      assert.equal(harness.quitCalls.length, quitBefore, `window-all-closed must not quit while ${status}`);
      assert.equal(backend.stopCalls, stopBefore, `window-all-closed must not stop backend while ${status}`);
      assert.equal(backend.child, child, `owned child must be preserved while ${status}`);
      assert.equal(backend.status, status);

      const quitEvent = makeBeforeQuitEvent();
      harness.app.emit("before-quit", quitEvent);
      await flushMainLifecycle();
      assert.equal(quitEvent.defaultPrevented, true, `implicit before-quit must be prevented while ${status}`);
      assert.equal(backend.stopCalls, stopBefore, `implicit before-quit must not stop backend while ${status}`);
      assert.equal(backend.child, child, `owned child must survive implicit before-quit while ${status}`);
      assert.deepEqual(harness.exitCalls, []);
    }

    // Nothing owned and no tray: closing the launcher truly closes it.
    backend.status = "stopped";
    backend.child = null;
    backend.port = null;
    backend._startingPromise = null;
    const stoppedClose = emitWindowClose(harness.windows[0]);
    assert.equal(stoppedClose.defaultPrevented, false);
    assert.equal(harness.windows[0].destroyed, true);

    // Nothing owned: normal non-macOS quit behaviour is preserved.
    const quitBefore = harness.quitCalls.length;
    harness.app.emit("window-all-closed");
    await flushMainLifecycle();
    assert.equal(harness.quitCalls.length, quitBefore + 1);
  } finally {
    harness.dispose();
  }
});

test("second-instance and activate restore existing window or open chooser without extra backend start", async () => {
  const harness = await loadMainLifecycleHarness();
  try {
    const backend = harness.backend();
    assert.ok(backend);
    assert.equal(backend.startCalls, 0, "ready path must not auto-start with --chooser");
    const child = backend.own("running");

    const launcher = harness.windows[0];
    assert.ok(launcher, "launcher window must exist after ready");
    const showBefore = launcher.showCalls;
    const focusBefore = launcher.focusCalls;
    const windowCount = harness.windows.length;

    harness.app.emit("second-instance", {}, [], "");
    await flushMainLifecycle();
    assert.equal(harness.windows.length, windowCount, "second-instance must reuse existing window");
    assert.ok(launcher.showCalls > showBefore, "second-instance must show existing window");
    assert.ok(launcher.focusCalls > focusBefore, "second-instance must focus existing window");
    assert.equal(backend.startCalls, 0, "second-instance must not start backend again");
    assert.equal(backend.child, child);
    assert.equal(backend.status, "running");

    launcher.destroy();
    launcher.emit("closed");
    await flushMainLifecycle();
    const countAfterClose = harness.windows.length;
    harness.app.emit("second-instance", {}, [], "");
    await flushMainLifecycle();
    assert.equal(harness.windows.length, countAfterClose + 1, "second-instance with no window must open chooser");
    assert.ok(harness.windows.at(-1).showCalls >= 1, "chooser opened by second-instance must be shown");
    assert.equal(backend.startCalls, 0, "opening chooser must not start backend again");

    const chooser = harness.windows.at(-1);
    chooser.destroy();
    chooser.emit("closed");
    await flushMainLifecycle();
    const countBeforeActivate = harness.windows.length;
    harness.app.emit("activate");
    await flushMainLifecycle();
    assert.equal(harness.windows.length, countBeforeActivate + 1, "activate with no window must open chooser");
    assert.ok(harness.windows.at(-1).showCalls >= 1, "chooser opened by activate must be shown");
    assert.equal(backend.startCalls, 0, "activate must not start backend again");
    assert.equal(backend.child, child);
  } finally {
    harness.dispose();
  }
});

test("explicit stopLocalPanel IPC, separate tray Stop Local Panel, and Quit & Stop Local Panel with idempotent post-exit signals", async () => {
  const harness = await loadMainLifecycleHarness();
  try {
    const backend = harness.backend();
    assert.ok(backend);
    const trayItems = harness.trayItems();
    assert.deepEqual(
      trayItems.filter((item) => item.label).map((item) => item.label),
      ["Open ONX Manager", "Switch Connection...", "Stop Local Panel", "Quit & Stop Local Panel"],
    );

    // Explicit stopLocalPanel (launcher Stop Panel button -> desktop:stop-local).
    backend.own("running");
    const launcher = harness.windows[0];
    const stopLocalHandler = harness.ipc.get("desktop:stop-local");
    assert.equal(typeof stopLocalHandler, "function");
    const stoppedSnap = await stopLocalHandler({
      sender: launcher.webContents,
      senderFrame: launcher.webContents.mainFrame,
    });
    await flushMainLifecycle();
    assert.equal(stoppedSnap.status, "stopped", "explicit stopLocalPanel must stop backend");
    assert.equal(backend.stopCalls, 1);
    assert.equal(harness.quitCalls.length, 0, "stopLocalPanel must not quit the supervisor");
    assert.deepEqual(harness.exitCalls, []);

    // Tray Stop Local Panel is a separate stop-only action.
    backend.own("running");
    const stopItem = trayItems.find((item) => item.label === "Stop Local Panel");
    assert.ok(stopItem, "tray must expose a separate Stop Local Panel item");
    await stopItem.click();
    await flushLifecycleMany();
    assert.equal(backend.stopCalls, 2, "tray Stop Local Panel must stop the backend");
    assert.equal(backend.status, "stopped");
    assert.equal(harness.quitCalls.length, 0, "tray Stop must not quit the supervisor");
    assert.deepEqual(harness.exitCalls, []);

    // Tray Quit & Stop Local Panel is the combined quit shutdown path.
    backend.own("running");
    const quitItem = trayItems.find((item) => item.label === "Quit & Stop Local Panel");
    assert.ok(quitItem, "tray must expose Quit & Stop Local Panel item");
    await quitItem.click();
    assert.equal(harness.quitCalls.length, 1, "tray Quit must request app quit");
    harness.app.emit("before-quit", makeBeforeQuitEvent());
    await flushLifecycleMany();
    assert.equal(backend.stopCalls, 3, "explicit tray Quit before-quit must stop backend");
    assert.equal(backend.status, "stopped");
    assert.deepEqual(harness.exitCalls, [0], "explicit Quit shutdown must exit(0) once after stopping");

    // One app cannot quit twice: further signals/before-quit are idempotent.
    harness.processHandlers.SIGTERM();
    harness.processHandlers.SIGINT();
    harness.app.emit("before-quit", makeBeforeQuitEvent());
    await flushLifecycleMany();
    assert.equal(backend.stopCalls, 3, "post-exit signals must not stop again");
    assert.deepEqual(harness.exitCalls, [0], "post-exit signals must not exit again");
  } finally {
    harness.dispose();
  }
});

test("delayed backend stop is shared across before-quit, SIGTERM, and SIGINT with a single exit", async () => {
  const harness = await loadMainLifecycleHarness();
  try {
    const backend = harness.backend();
    assert.ok(backend);
    backend.own("running");
    let stopCalls = 0;
    let releaseStop;
    const stopGate = new Promise((resolve) => {
      releaseStop = resolve;
    });
    backend.stop = async () => {
      stopCalls++;
      await stopGate;
      backend.status = "stopped";
      backend.child = null;
      backend.port = null;
    };

    const quitItem = harness.trayItems().find((item) => item.label === "Quit & Stop Local Panel");
    assert.ok(quitItem);
    await quitItem.click();
    const quitEvent = makeBeforeQuitEvent();
    harness.app.emit("before-quit", quitEvent);
    await flushLifecycleMany(3);
    assert.equal(quitEvent.defaultPrevented, true);
    assert.equal(stopCalls, 1, "before-quit must start the single delayed stop");
    assert.deepEqual(harness.exitCalls, [], "exit must wait for the delayed stop");

    assert.equal(typeof harness.processHandlers.SIGTERM, "function");
    assert.equal(typeof harness.processHandlers.SIGINT, "function");
    harness.processHandlers.SIGTERM();
    harness.processHandlers.SIGINT();
    harness.app.emit("before-quit", makeBeforeQuitEvent());
    await flushLifecycleMany(3);
    assert.equal(stopCalls, 1, "concurrent signals must share the in-flight stop");
    assert.deepEqual(harness.exitCalls, []);

    releaseStop();
    await flushLifecycleMany();
    assert.equal(stopCalls, 1);
    assert.equal(backend.status, "stopped");
    assert.deepEqual(harness.exitCalls, [0]);
  } finally {
    harness.dispose();
  }
});

test("SIGTERM on a fresh supervisor stops backend once and later signals are idempotent", async () => {
  const harness = await loadMainLifecycleHarness();
  try {
    const backend = harness.backend();
    assert.ok(backend);
    backend.own("running");
    assert.equal(typeof harness.processHandlers.SIGTERM, "function", "SIGTERM handler must be registered");
    harness.processHandlers.SIGTERM();
    await flushLifecycleMany();
    assert.equal(backend.stopCalls, 1, "SIGTERM must stop backend");
    assert.equal(backend.status, "stopped");
    assert.deepEqual(harness.exitCalls, [0], "SIGTERM shutdown must exit(0) once");

    harness.processHandlers.SIGINT();
    harness.processHandlers.SIGTERM();
    harness.app.emit("before-quit", makeBeforeQuitEvent());
    await flushLifecycleMany();
    assert.equal(backend.stopCalls, 1, "signals after exit must not stop again on the same app");
    assert.deepEqual(harness.exitCalls, [0]);
  } finally {
    harness.dispose();
  }
});

test("ConnectionCoordinator stale stopLocal does not clobber a newer connectLocal", async () => {
  const coord = new ConnectionCoordinator();
  const runningSnapshot = { status: "running", url: "http://127.0.0.1:8000" };
  const establishLocal = () =>
    coord.connectLocal({
      startBackend: async () => runningSnapshot,
      loadPanel: async () => ({ ok: true }),
      commitPanel: async () => {},
      persistActiveLocal: () => {},
    });
  await establishLocal();
  assert.equal(coord.getActiveTarget().mode, "local");

  let resolveStop;
  let showChooserCalls = 0;
  let broadcasts = 0;
  const stopPromise = coord.stopLocal({
    stopBackend: () =>
      new Promise((resolve) => {
        resolveStop = resolve;
      }),
    showChooser: async () => {
      showChooserCalls++;
    },
    onBroadcast: () => {
      broadcasts++;
    },
  });

  const newer = await establishLocal();
  assert.equal(newer.committed, true);
  resolveStop();
  await stopPromise;
  assert.equal(coord.getActiveTarget().mode, "local", "stale stop must not clear the newer target");
  assert.equal(showChooserCalls, 0, "stale stop must not show the chooser");
  assert.equal(broadcasts, 0, "stale stop must not broadcast");

  const coord2 = new ConnectionCoordinator();
  let resolveStart;
  let loaded = false;
  const connectPromise = coord2.connectLocal({
    startBackend: () =>
      new Promise((resolve) => {
        resolveStart = resolve;
      }),
    loadPanel: async () => {
      loaded = true;
      return { ok: true };
    },
    commitPanel: async () => {},
    persistActiveLocal: () => {},
  });
  await coord2.stopLocal({
    stopBackend: async () => {},
    showChooser: async () => {},
    onBroadcast: () => {},
  });
  resolveStart(runningSnapshot);
  const superseded = await connectPromise;
  assert.equal(superseded.committed, false);
  assert.equal(superseded.cancelled, true);
  assert.equal(loaded, false);
  assert.equal(coord2.getActiveTarget().mode, "launcher");
});

test("local panel X hides without destroying, tray click restores with focus, and Switch keeps backend running", async () => {
  const harness = await loadMainLifecycleHarness();
  try {
    const backend = harness.backend();
    const { panel } = await connectLocalPanelViaIpc(harness);
    const child = backend.child;
    assert.equal(backend.startCalls, 1);

    const closeEvent = emitWindowClose(panel);
    assert.equal(closeEvent.defaultPrevented, true);
    assert.equal(panel.visible, false);
    assert.equal(panel.destroyed, false);
    assert.equal(backend.status, "running");
    assert.equal(backend.child, child);
    assert.equal(backend.stopCalls, 0);

    const focusBeforeTrayClick = panel.focusCalls;
    harness.tray().emit("click");
    await flushLifecycleMany(3);
    assert.equal(panel.visible, true, "tray click must restore the hidden local panel");
    assert.ok(panel.focusCalls > focusBeforeTrayClick);
    assert.equal(backend.startCalls, 1, "tray click must not restart the backend");
    assert.equal(backend.child, child);

    emitWindowClose(panel);
    assert.equal(panel.visible, false);
    const openItem = harness.trayItems().find((item) => item.label === "Open ONX Manager");
    assert.ok(openItem);
    await openItem.click();
    await flushLifecycleMany(3);
    assert.equal(panel.visible, true, "tray Open item must restore the hidden panel");
    assert.equal(backend.startCalls, 1);
    assert.equal(backend.child, child);

    emitWindowClose(panel);
    const switchItem = harness.trayItems().find((item) => item.label === "Switch Connection...");
    assert.ok(switchItem);
    switchItem.click();
    await flushLifecycleMany();
    const launcher = harness.windows[0];
    assert.equal(launcher.visible, true, "Switch Connection must show the launcher");
    assert.equal(panel.visible, false);
    assert.equal(panel.destroyed, false, "Switch must hide, not destroy, the local panel");
    assert.equal(backend.status, "running", "Switch must keep the local backend running");
    assert.equal(backend.child, child);
    assert.equal(backend.startCalls, 1);
    assert.equal(backend.stopCalls, 0);
  } finally {
    harness.dispose();
  }
});

test("without a tray, relaunch and activate restore hidden windows and stopped windows truly close", async () => {
  const harness = await loadMainLifecycleHarness({ trayThrows: true });
  try {
    const backend = harness.backend();
    const { launcher, panel } = await connectLocalPanelViaIpc(harness);
    const child = backend.child;
    assert.equal(backend.startCalls, 1);

    let closeEvent = emitWindowClose(panel);
    assert.equal(closeEvent.defaultPrevented, true, "running local panel X must hide even without tray");
    assert.equal(panel.destroyed, false);
    closeEvent = emitWindowClose(launcher);
    assert.equal(closeEvent.defaultPrevented, true, "running launcher X must hide even without tray");
    assert.equal(launcher.destroyed, false);

    const focusBeforeActivate = panel.focusCalls;
    harness.app.emit("activate");
    await flushLifecycleMany(3);
    assert.equal(panel.visible, true, "activate must restore the hidden panel without a tray");
    assert.ok(panel.focusCalls > focusBeforeActivate);
    assert.equal(backend.startCalls, 1, "activate must not restart the backend");
    assert.equal(backend.child, child);

    emitWindowClose(panel);
    assert.equal(panel.visible, false);
    const focusBeforeSecondInstance = panel.focusCalls;
    harness.app.emit("second-instance", {}, [], "");
    await flushLifecycleMany(3);
    assert.equal(panel.visible, true, "relaunch/second-instance must restore without a tray");
    assert.ok(panel.focusCalls > focusBeforeSecondInstance);
    assert.equal(backend.startCalls, 1, "second-instance must not restart the backend");
    assert.equal(backend.child, child);

    backend.status = "stopped";
    backend.child = null;
    backend.port = null;
    backend._startingPromise = null;
    assert.equal(emitWindowClose(panel).defaultPrevented, false);
    assert.equal(panel.destroyed, true, "stopped panel X without tray must truly close");
    assert.equal(emitWindowClose(launcher).defaultPrevented, false);
    assert.equal(launcher.destroyed, true, "stopped launcher X without tray must truly close");

    const windowCount = harness.windows.length;
    harness.app.emit("activate");
    await flushLifecycleMany();
    assert.equal(harness.windows.length, windowCount + 1, "activate with no window must open a chooser");
    assert.equal(harness.windows.at(-1).visible, true);
    assert.equal(backend.startCalls, 1, "fallback chooser must not start the backend");
    assert.equal(backend.status, "stopped");
  } finally {
    harness.dispose();
  }
});

test("explicit tray Stop Local Panel destroys a hidden local panel and stops backend without quitting", async () => {
  const harness = await loadMainLifecycleHarness();
  try {
    const backend = harness.backend();
    const { launcher, panel } = await connectLocalPanelViaIpc(harness);
    emitWindowClose(panel);
    assert.equal(panel.visible, false);
    assert.equal(panel.destroyed, false);
    assert.equal(backend.status, "running");

    const stopItem = harness.trayItems().find((item) => item.label === "Stop Local Panel");
    assert.ok(stopItem);
    await stopItem.click();
    await flushLifecycleMany();
    assert.equal(panel.destroyed, true, "stop must destroy the hidden local panel, not merely hide it");
    assert.equal(backend.status, "stopped");
    assert.equal(backend.stopCalls, 1);
    assert.equal(harness.quitCalls.length, 0);
    assert.deepEqual(harness.exitCalls, []);
    assert.equal(launcher.visible, true, "stop of the active local panel must show the chooser");
  } finally {
    harness.dispose();
  }
});

test("deleting the active remote destroys its panel before clearing partition storage and keeps local backend", async () => {
  const harness = await loadMainLifecycleHarness();
  try {
    const backend = harness.backend();
    backend.own("running");
    const child = backend.child;
    const profile = { id: "remote-delete-me", name: "Delete Panel", url: "https://panel.example/" };
    const { panel } = await connectRemotePanelViaIpc(harness, profile);
    assert.equal(panel.panelTarget.partition, getRemotePartitionName(profile.id));
    assert.equal(backend.stopCalls, 0, "remote connect must not stop the local backend");

    harness.events.length = 0;
    const launcher = harness.windows[0];
    const result = await harness.ipc.get("desktop:delete-remote")(launcherSenderEvent(harness), profile.id);
    await flushLifecycleMany();

    assert.equal(panel.destroyed, true, "active remote panel must be destroyed on delete");
    const partition = getRemotePartitionName(profile.id);
    const destroyIndex = harness.events.findIndex((entry) => entry.startsWith("destroy:"));
    const storageIndex = harness.events.indexOf(`clear:${partition}:storage`);
    const authIndex = harness.events.indexOf(`clear:${partition}:auth`);
    const cacheIndex = harness.events.indexOf(`clear:${partition}:cache`);
    assert.ok(destroyIndex >= 0, `panel destroy event missing: ${harness.events.join(",")}`);
    assert.ok(storageIndex >= 0 && authIndex >= 0 && cacheIndex >= 0);
    assert.ok(destroyIndex < storageIndex, "panel must be destroyed before storage is cleared");
    assert.ok(storageIndex < authIndex && authIndex < cacheIndex);
    assert.equal(result.remotes.some((remote) => remote.id === profile.id), false);
    assert.equal(
      loadStore(path.join(harness.dataDir, "connections.json")).remotes.some(
        (remote) => remote.id === profile.id,
      ),
      false,
    );
    assert.equal(backend.status, "running", "remote delete must not stop the local backend");
    assert.equal(backend.child, child);
    assert.equal(backend.stopCalls, 0);
    assert.equal(launcher.visible, true, "deleting the active remote must open the chooser");
  } finally {
    harness.dispose();
  }
});

test("launcher Stop Panel button is labelled Stop Panel and wires to api.stopLocal", () => {
  const html = fs.readFileSync(path.join(SRC_DIR, "launcher.html"), "utf8");
  const launcherJs = fs.readFileSync(path.join(SRC_DIR, "launcher.js"), "utf8");
  assert.match(html, /id="btn-stop-local"[^>]*>\s*Stop\s+Panel\s*</);
  assert.match(launcherJs, /api\.stopLocal\(\)/);
  assert.match(launcherJs, /updateStopButtonVisibility\(backend\.status\)/);
});

test("app.quit / Ctrl+Q when local panel is stopped closes windows instead of trapping them in the tray", async () => {
  const harness = await loadMainLifecycleHarness();
  try {
    const backend = harness.backend();
    assert.ok(harness.tray(), "tray must be active for this regression test");
    assert.equal(backend.status, "stopped");

    const profile = { id: "remote-quit-test", name: "Quit Remote", url: "https://quit.example/" };
    const { panel } = await connectRemotePanelViaIpc(harness, profile);
    const launcher = harness.windows[0];

    // Window X still hides to tray while not quitting.
    const xClose = emitWindowClose(panel);
    assert.equal(xClose.defaultPrevented, true);
    assert.equal(panel.destroyed, false);
    assert.equal(panel.visible, false);

    // Ctrl+Q / OS quit emits before-quit, then closes all windows; none may preventDefault.
    const keyEvent = makeBeforeQuitEvent();
    panel.webContents.emit("before-input-event", keyEvent, {
      type: "keyDown",
      control: true,
      key: "q",
    });
    assert.equal(keyEvent.defaultPrevented, true);
    assert.equal(harness.quitCalls.length, 1);

    const beforeQuit = makeBeforeQuitEvent();
    harness.app.emit("before-quit", beforeQuit);
    assert.equal(beforeQuit.defaultPrevented, false);

    const panelQuitClose = emitWindowClose(panel);
    const launcherQuitClose = emitWindowClose(launcher);
    assert.equal(panelQuitClose.defaultPrevented, false, "quit must not be cancelled by tray hide-on-close");
    assert.equal(launcherQuitClose.defaultPrevented, false, "quit must not be cancelled by tray hide-on-close");
    assert.equal(panel.destroyed, true);
    assert.equal(launcher.destroyed, true);
  } finally {
    harness.dispose();
  }
});

test("panel sessions flush auth cookies on change and before shutdown exit(0)", async () => {
  const harness = await loadMainLifecycleHarness();
  try {
    await connectLocalPanelViaIpc(harness);
    const localSession = harness.sessions.get("persist:local");
    assert.ok(localSession, "local panel session must exist");

    localSession.cookies.emit("changed", {}, { name: "unrelated_cookie" });
    await flushMainLifecycle();
    assert.equal(localSession.cookies.flushCalls, 0, "non-auth cookies must not trigger immediate flush");

    localSession.cookies.emit("changed", {}, { name: "onx_refresh" });
    localSession.cookies.emit("changed", {}, { name: "onx_access" });
    await flushMainLifecycle();
    assert.equal(localSession.cookies.flushCalls, 2, "auth cookie updates must flush immediately to disk");

    const flushesBeforeQuit = localSession.cookies.flushCalls;
    const quitItem = harness.trayItems().find((item) => item.label === "Quit & Stop Local Panel");
    assert.ok(quitItem);
    await quitItem.click();
    harness.app.emit("before-quit", makeBeforeQuitEvent());
    await flushLifecycleMany();

    assert.equal(
      localSession.cookies.flushCalls,
      flushesBeforeQuit + 1,
      "shutdown must flush panel cookie stores before app.exit(0)",
    );
    assert.deepEqual(harness.exitCalls, [0]);
  } finally {
    harness.dispose();
  }
});
