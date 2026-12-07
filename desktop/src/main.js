"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { app, BrowserWindow, Menu, Tray, ipcMain, nativeImage, shell } = require("electron");

const { LocalBackendManager, probePanelEndpoint } = require("./backendManager");
const { buildContextMenuTemplate } = require("./contextMenu");
const {
  loadStore,
  removeRemote,
  setActiveTarget,
  setAutoStartLocal,
  upsertRemote,
} = require("./connectionsStore");

// Disable unused heavy background features to keep memory footprint lean.
app.commandLine.appendSwitch("disable-features", "HardwareMediaKeyHandling");

const LAUNCHER_HTML_PATH = path.join(__dirname, "launcher.html");
const LAUNCHER_FILE_URL = pathToFileURL(LAUNCHER_HTML_PATH).href;

let mainWindow = null;
let tray = null;
let backendManager = null;
let isQuitting = false;
let isLoadingLauncher = false;
let lastRemoteError = null;
let localConnectSeq = 0;
let activeTarget = { mode: "launcher", url: null, label: "Connection Launcher" };

function getStorePath() {
  return path.join(app.getPath("userData"), "connections.json");
}

function getBrandIconPath(relativePath = null) {
  const target = relativePath || (process.platform === "win32" ? "icon.ico" : "icon.png");
  const candidateDirs = [];
  if (app.isPackaged && process.resourcesPath) {
    candidateDirs.push(path.join(process.resourcesPath, "app.asar.unpacked", "assets"));
  }
  candidateDirs.push(path.resolve(__dirname, "..", "assets"));

  for (const assetsDir of candidateDirs) {
    const preferred = path.join(assetsDir, target);
    if (fs.existsSync(preferred)) {
      return preferred;
    }
  }
  return path.join(candidateDirs[candidateDirs.length - 1], "icon.png");
}

function createWindow() {
  const iconPath = getBrandIconPath();
  const windowIcon = nativeImage.createFromPath(iconPath);
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 820,
    minWidth: 960,
    minHeight: 640,
    title: "ONX Manager",
    icon: windowIcon.isEmpty() ? iconPath : windowIcon,
    autoHideMenuBar: true,
    backgroundColor: "#0b0e14",
    show: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
      backgroundThrottling: true,
    },
  });

  mainWindow.setMenuBarVisibility(false);
  if (typeof mainWindow.removeMenu === "function") {
    mainWindow.removeMenu();
  }

  mainWindow.once("ready-to-show", () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.show();
    }
  });

  mainWindow.webContents.on("context-menu", (_event, params) => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    const template = buildContextMenuTemplate(params);
    if (template.length === 0) return;
    Menu.buildFromTemplate(template).popup({ window: mainWindow });
  });

  mainWindow.webContents.on("before-input-event", (event, input) => {
    if (input.type !== "keyDown") return;
    const mod = input.control || input.meta;
    const key = String(input.key || "").toLowerCase();
    if (mod && input.shift && key === "k") {
      event.preventDefault();
      loadLauncherScreen();
    } else if ((mod && input.shift && key === "r") || key === "f5") {
      event.preventDefault();
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.reloadIgnoringCache();
      }
    } else if (mod && !input.shift && key === "r") {
      event.preventDefault();
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.reload();
      }
    } else if (key === "f12" || (mod && input.shift && key === "i")) {
      event.preventDefault();
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.toggleDevTools();
      }
    } else if (mod && key === "q") {
      event.preventDefault();
      isQuitting = true;
      app.quit();
    }
  });

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith("http://") || url.startsWith("https://")) {
      shell.openExternal(url);
    }
    return { action: "deny" };
  });

  mainWindow.webContents.on("will-navigate", (event, url) => {
    if (url === LAUNCHER_FILE_URL) return;
    if (activeTarget.url) {
      try {
        const expected = new URL(activeTarget.url);
        const target = new URL(url);
        if (target.origin === expected.origin) return;
      } catch {
        // Fall through and block invalid URLs
      }
    }
    event.preventDefault();
    if (url.startsWith("http://") || url.startsWith("https://")) {
      shell.openExternal(url);
    }
  });

  mainWindow.webContents.on("did-fail-load", (_event, errorCode, errorDescription, validatedURL, isMainFrame) => {
    if (!isMainFrame || errorCode === -3 || isQuitting || isLoadingLauncher) return;
    if (activeTarget.mode !== "local" && activeTarget.mode !== "remote") return;
    if (!validatedURL || validatedURL === LAUNCHER_FILE_URL) return;
    let matchesActiveOrigin = false;
    if (activeTarget.url) {
      try {
        matchesActiveOrigin = new URL(validatedURL).origin === new URL(activeTarget.url).origin;
      } catch {
        matchesActiveOrigin = false;
      }
    }
    if (!matchesActiveOrigin) return;
    if (activeTarget.mode === "remote") {
      const targetUrl = activeTarget.url || validatedURL;
      const reason = errorDescription || `error code ${errorCode}`;
      lastRemoteError = `Could not reach remote panel (${targetUrl}): ${reason}. Verify the server is running and reachable, or choose another panel.`;
    }
    loadLauncherScreen().catch(() => {
      // Best-effort fallback to launcher UI
    });
  });

  mainWindow.on("close", (event) => {
    if (!isQuitting && tray) {
      event.preventDefault();
      mainWindow.hide();
    }
  });

  mainWindow.on("closed", () => {
    mainWindow = null;
  });

  return mainWindow;
}

function buildTray() {
  const trayPath =
    process.platform === "linux"
      ? getBrandIconPath(path.join("icons", "32x32.png"))
      : getBrandIconPath();
  let icon = nativeImage.createFromPath(trayPath);
  if (icon.isEmpty()) {
    icon = nativeImage.createEmpty();
  } else {
    icon = icon.resize({ width: 32, height: 32, quality: "best" });
  }
  tray = new Tray(icon);
  tray.setToolTip("ONX Manager");
  tray.setContextMenu(
    Menu.buildFromTemplate([
      {
        label: "Open ONX Manager",
        click: () => {
          if (mainWindow && !mainWindow.isDestroyed()) {
            mainWindow.show();
            mainWindow.focus();
          }
        },
      },
      {
        label: "Switch Connection (Local / Remote)...",
        click: () => {
          if (mainWindow && !mainWindow.isDestroyed()) {
            mainWindow.show();
            mainWindow.focus();
          }
          loadLauncherScreen();
        },
      },
      {
        label: "Restart Local Panel",
        click: () => restartLocalBackend(),
      },
      { type: "separator" },
      {
        label: "Quit ONX Manager",
        click: () => {
          isQuitting = true;
          app.quit();
        },
      },
    ]),
  );
  tray.on("click", () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.show();
      mainWindow.focus();
    }
  });
}

function broadcastStatus() {
  if (mainWindow && !mainWindow.isDestroyed()) {
    const hasLocalInstall = backendManager ? backendManager.hasLocalInstallation() : false;
    const store = loadStore(getStorePath());
    mainWindow.webContents.send("desktop:status-change", {
      backend: backendManager ? backendManager.getSnapshot() : null,
      target: activeTarget,
      hasLocalInstall,
      autoStartLocal: store.autoStartLocal !== false,
      installDir: backendManager ? backendManager.installDir : null,
      platform: process.platform,
      remoteError: lastRemoteError,
    });
  }
}

async function loadLauncherScreen() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  const currentUrl = mainWindow.webContents.getURL();
  activeTarget = { mode: "launcher", url: null, label: "Connection Launcher" };
  if (currentUrl === LAUNCHER_FILE_URL || isLoadingLauncher) {
    broadcastStatus();
    return;
  }
  isLoadingLauncher = true;
  try {
    await mainWindow.loadFile(path.join(__dirname, "launcher.html"));
  } finally {
    isLoadingLauncher = false;
  }
  broadcastStatus();
}

async function connectLocal() {
  const seq = ++localConnectSeq;
  const snap = await backendManager.start();
  if (seq !== localConnectSeq || backendManager._aborted || snap.status !== "running" || !snap.url) {
    broadcastStatus();
    return backendManager.getSnapshot();
  }
  lastRemoteError = null;
  setActiveTarget(getStorePath(), "local", null);
  activeTarget = { mode: "local", url: snap.url, label: "Local Panel" };
  if (mainWindow && !mainWindow.isDestroyed() && snap.url) {
    await mainWindow.loadURL(snap.url);
  }
  broadcastStatus();
  return snap;
}

async function stopLocalPanel() {
  localConnectSeq += 1;
  await backendManager.stop();
  if (activeTarget.mode === "local") {
    await loadLauncherScreen();
  } else {
    broadcastStatus();
  }
  return backendManager.getSnapshot();
}

async function connectRemote({ id, name, url }) {
  // Cancel any in-flight Local Panel startup immediately so it cannot hijack navigation.
  localConnectSeq += 1;
  const probe = await probePanelEndpoint(url);
  if (!probe.ok) {
    throw new Error(probe.error || "Unable to reach remote ONX Manager panel.");
  }
  const { store, entry } = upsertRemote(getStorePath(), { id, name, url: probe.url });
  setActiveTarget(getStorePath(), "remote", entry.id);
  lastRemoteError = null;
  // Stop Local Panel when connecting remotely to minimize RAM/CPU footprint.
  await backendManager.stop();
  activeTarget = { mode: "remote", url: entry.url, label: entry.name };
  if (mainWindow && !mainWindow.isDestroyed()) {
    await mainWindow.loadURL(entry.url);
  }
  broadcastStatus();
  return { entry, store, probe };
}

async function restartLocalBackend() {
  const seq = ++localConnectSeq;
  const snap = await backendManager.restart();
  if (seq !== localConnectSeq || backendManager._aborted || snap.status !== "running" || !snap.url) {
    broadcastStatus();
    return backendManager.getSnapshot();
  }
  if (
    (activeTarget.mode === "local" || activeTarget.mode === "launcher") &&
    mainWindow &&
    !mainWindow.isDestroyed() &&
    snap.url
  ) {
    activeTarget = { mode: "local", url: snap.url, label: "Local Panel" };
    await mainWindow.loadURL(snap.url);
  }
  broadcastStatus();
  return snap;
}

function assertLauncherSender(event) {
  const senderUrl = event?.senderFrame?.url || event?.sender?.getURL?.() || "";
  if (senderUrl !== LAUNCHER_FILE_URL) {
    throw new Error("Unauthorized IPC caller: desktop bridge is restricted to the local launcher.");
  }
}

function registerIpc() {
  ipcMain.handle("desktop:get-state", (evt) => {
    assertLauncherSender(evt);
    const hasLocalInstall = backendManager.hasLocalInstallation();
    return {
      store: loadStore(getStorePath()),
      backend: backendManager.getSnapshot(),
      target: activeTarget,
      version: app.getVersion(),
      hasLocalInstall,
      installDir: backendManager.installDir,
      platform: process.platform,
      remoteError: lastRemoteError,
    };
  });

  ipcMain.handle("desktop:connect-local", (evt) => {
    assertLauncherSender(evt);
    return connectLocal();
  });
  ipcMain.handle("desktop:connect-remote", (evt, payload) => {
    assertLauncherSender(evt);
    return connectRemote(payload);
  });
  ipcMain.handle("desktop:probe-remote", (evt, url) => {
    assertLauncherSender(evt);
    return probePanelEndpoint(url);
  });
  ipcMain.handle("desktop:delete-remote", (evt, id) => {
    assertLauncherSender(evt);
    return removeRemote(getStorePath(), id);
  });
  ipcMain.handle("desktop:restart-backend", (evt) => {
    assertLauncherSender(evt);
    return restartLocalBackend();
  });
  ipcMain.handle("desktop:stop-local", (evt) => {
    assertLauncherSender(evt);
    return stopLocalPanel();
  });
  ipcMain.handle("desktop:set-auto-start-local", (evt, enabled) => {
    assertLauncherSender(evt);
    const updated = setAutoStartLocal(getStorePath(), Boolean(enabled));
    broadcastStatus();
    return updated;
  });
  ipcMain.handle("desktop:open-launcher", (evt) => {
    assertLauncherSender(evt);
    return loadLauncherScreen();
  });
  ipcMain.handle("desktop:get-backend-logs", (evt) => {
    assertLauncherSender(evt);
    return backendManager.getLogs();
  });
}

const gotSingleInstanceLock = app.requestSingleInstanceLock();
if (!gotSingleInstanceLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.show();
      mainWindow.focus();
    }
  });

  app.whenReady().then(async () => {
    if (process.platform === "linux" && typeof app.setDesktopName === "function") {
      app.setDesktopName("onx-manager.desktop");
    }
    backendManager = new LocalBackendManager({
      onStatusChange: (snap) => {
        if (
          !isQuitting &&
          activeTarget.mode === "local" &&
          snap &&
          snap.status === "error"
        ) {
          loadLauncherScreen().catch(() => {
            broadcastStatus();
          });
          return;
        }
        broadcastStatus();
      },
    });
    registerIpc();
    Menu.setApplicationMenu(null);
    buildTray();
    createWindow();

    await loadLauncherScreen();

    // Auto-start default Local Panel unless user disabled auto-start, explicitly
    // opened the switcher, or a standalone packaged build has no Local Panel installed yet.
    const store = loadStore(getStorePath());
    const shouldAutoStartLocal =
      store.lastMode === "local" &&
      store.autoStartLocal !== false &&
      !process.argv.includes("--chooser") &&
      (!app.isPackaged || backendManager.hasLocalInstallation());
    if (shouldAutoStartLocal) {
      connectLocal().catch(() => {
        // Error state + logs remain visible in launcher.html
        broadcastStatus();
      });
    }
  });

  const handleProcessSignal = () => {
    isQuitting = true;
    if (backendManager) {
      backendManager.stop().finally(() => app.exit(0));
    } else {
      app.exit(0);
    }
  };
  process.on("SIGINT", handleProcessSignal);
  process.on("SIGTERM", handleProcessSignal);

  app.on("before-quit", async (event) => {
    if (
      backendManager &&
      (backendManager.child || backendManager._startingPromise || backendManager._reconcilerChild)
    ) {
      event.preventDefault();
      isQuitting = true;
      try {
        await backendManager.stop();
      } finally {
        app.exit(0);
      }
    }
  });

  app.on("window-all-closed", () => {
    if (process.platform !== "darwin") {
      isQuitting = true;
      app.quit();
    }
  });
}
