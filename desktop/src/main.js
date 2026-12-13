"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const {
  app,
  BrowserWindow,
  Menu,
  Tray,
  ipcMain,
  nativeImage,
  session,
  shell,
} = require("electron");

const { LocalBackendManager, probePanelEndpoint } = require("./backendManager");
const { ConnectionCoordinator } = require("./connectionCoordinator");
const { buildContextMenuTemplate } = require("./contextMenu");
const {
  LAUNCHER_PARTITION,
  LOCAL_PARTITION,
  getRemotePartitionName,
  loadStore,
  normalizeAppearance,
  normalizePanelUrl,
  removeRemote,
  setActiveTarget,
  setAppearance,
  setAutoStartLocal,
  upsertRemote,
} = require("./connectionsStore");
const {
  LOCAL_CAPABILITY_HEADER,
  isAllowedPermission,
  isSameOrigin,
  isSafeExternalHttpUrl,
  readLocalCapabilityToken,
  shouldAttachLocalCapability,
  validateLauncherSender,
  validatePanelSender,
} = require("./securityPolicy");
const {
  APP_DISPLAY_NAME,
  configureDesktopIdentity,
  resolveBrandIconPath,
} = require("./windowIcon");

// Set the shared desktop identity before Electron creates any native windows.
configureDesktopIdentity(app, process.platform);

// Disable unused heavy background features to keep memory footprint lean.
app.commandLine.appendSwitch("disable-features", "HardwareMediaKeyHandling");

const LAUNCHER_HTML_PATH = path.join(__dirname, "launcher.html");
const LAUNCHER_FILE_URL = pathToFileURL(LAUNCHER_HTML_PATH).href;
const PANEL_LOAD_TIMEOUT_MS = 20000;

const coordinator = new ConnectionCoordinator();
const configuredSessions = new WeakSet();
const dragSavePaths = new Set();
let localCapabilityMediationInstalled = false;

let launcherWindow = null;
let panelWindow = null;
let tray = null;
let backendManager = null;
let isQuitting = false;
let activeLocalOrigin = null;

function getStorePath() {
  return path.join(app.getPath("userData"), "connections.json");
}

function getBrandIconPath(relativePath = null) {
  return resolveBrandIconPath({
    relativePath,
    platform: process.platform,
    isPackaged: app.isPackaged,
    resourcesPath: process.resourcesPath,
    assetsDir: path.resolve(__dirname, "..", "assets"),
    existsSync: fs.existsSync,
  });
}

function getWindowIcon() {
  const iconPath = getBrandIconPath();
  const windowIcon = nativeImage.createFromPath(iconPath);
  return windowIcon.isEmpty() ? iconPath : windowIcon;
}

function applyWindowIcon(win, icon) {
  if (typeof icon !== "string" && typeof win.setIcon === "function") {
    win.setIcon(icon);
  }
}

const PANEL_FALLBACK_CSP =
  "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; " +
  "img-src 'self' data: blob: https:; font-src 'self' data:; connect-src 'self' ws: wss:; " +
  "object-src 'none'; base-uri 'self'; frame-ancestors 'none'";

function headerValue(headers, lowerName) {
  if (!headers || typeof headers !== "object") return undefined;
  for (const key of Object.keys(headers)) {
    if (key.toLowerCase() === lowerName) {
      const value = headers[key];
      return Array.isArray(value) ? value.join(", ") : String(value);
    }
  }
  return undefined;
}

function hasResponseHeader(headers, lowerName) {
  return headerValue(headers, lowerName) !== undefined;
}

function isPanelHtmlResponse(details) {
  const contentType = headerValue(details && details.responseHeaders, "content-type");
  if (contentType !== undefined) {
    return contentType.toLowerCase().includes("text/html");
  }
  try {
    const pathname = new URL(details.url).pathname;
    return pathname === "/" || /\.html?$/i.test(pathname);
  } catch {
    return false;
  }
}

function withPanelFallbackSecurityHeaders(details) {
  const responseHeaders = { ...((details && details.responseHeaders) || {}) };
  if (hasResponseHeader(responseHeaders, "content-security-policy")) {
    return responseHeaders;
  }
  if (!details || !isPanelHtmlResponse(details)) {
    return responseHeaders;
  }
  responseHeaders["Content-Security-Policy"] = [PANEL_FALLBACK_CSP];
  if (!hasResponseHeader(responseHeaders, "x-content-type-options")) {
    responseHeaders["X-Content-Type-Options"] = ["nosniff"];
  }
  return responseHeaders;
}

function onPanelHeadersReceived(details, callback) {
  try {
    callback({ responseHeaders: withPanelFallbackSecurityHeaders(details) });
  } catch {
    callback({ responseHeaders: (details && details.responseHeaders) || {} });
  }
}

async function capturePanelAppearance(win) {
  try {
    if (!win || win.isDestroyed() || !win.webContents) return null;
    if (typeof win.webContents.executeJavaScript !== "function") return null;
    const raw = await win.webContents.executeJavaScript(
      "(function(){try{return {mode:localStorage.getItem('onx_theme')," +
        "skin:localStorage.getItem('onx_skin')," +
        "corners:localStorage.getItem('onx_corner_style')}}catch(e){return null}})()",
    );
    if (!raw || typeof raw !== "object") return null;
    if (raw.mode == null && raw.skin == null && raw.corners == null) return null;
    return setAppearance(getStorePath(), normalizeAppearance(raw));
  } catch {
    return null;
  }
}

function configureSessionSecurity(ses, panelSession = false) {
  if (!ses || configuredSessions.has(ses)) return;
  configuredSessions.add(ses);

  ses.setPermissionRequestHandler((_webContents, permission, callback) => {
    callback(isAllowedPermission(permission));
  });
  ses.setPermissionCheckHandler((_webContents, permission) => {
    return isAllowedPermission(permission);
  });
  if (panelSession && ses.webRequest && typeof ses.webRequest.onHeadersReceived === "function") {
    ses.webRequest.onHeadersReceived(onPanelHeadersReceived);
  }
}

function configureLocalCapabilityMediation(ses) {
  if (!ses || localCapabilityMediationInstalled) return;
  localCapabilityMediationInstalled = true;

  ses.webRequest.onBeforeSendHeaders((details, callback) => {
    const requestHeaders = { ...(details.requestHeaders || {}) };
    if (activeLocalOrigin && shouldAttachLocalCapability(details.url, activeLocalOrigin)) {
      const token = backendManager ? readLocalCapabilityToken(backendManager.installDir) : null;
      if (token) {
        requestHeaders[LOCAL_CAPABILITY_HEADER] = token;
      }
    }
    callback({ requestHeaders });
  });
}

function destroyWindowQuietly(win) {
  if (!win || win.isDestroyed()) return;
  try {
    win.removeAllListeners("close");
    win.destroy();
  } catch {
    // Ignore destroy races
  }
}

function attachSharedWindowShortcuts(win) {
  win.webContents.on("context-menu", (_event, params) => {
    if (win.isDestroyed()) return;
    const template = buildContextMenuTemplate(params);
    if (template.length === 0) return;
    Menu.buildFromTemplate(template).popup({ window: win });
  });

  win.webContents.on("before-input-event", (event, input) => {
    if (input.type !== "keyDown") return;
    const mod = input.control || input.meta;
    const key = String(input.key || "").toLowerCase();
    if (mod && input.shift && key === "k") {
      event.preventDefault();
      openChooser();
    } else if ((mod && input.shift && key === "r") || key === "f5") {
      event.preventDefault();
      if (!win.isDestroyed()) {
        win.webContents.reloadIgnoringCache();
      }
    } else if (mod && !input.shift && key === "r") {
      event.preventDefault();
      if (!win.isDestroyed()) {
        win.webContents.reload();
      }
    } else if (key === "f12" || (mod && input.shift && key === "i")) {
      event.preventDefault();
      if (!win.isDestroyed()) {
        win.webContents.toggleDevTools();
      }
    } else if (mod && key === "q") {
      event.preventDefault();
      app.quit();
    }
  });
}

function createLauncherWindow() {
  if (launcherWindow && !launcherWindow.isDestroyed()) {
    return launcherWindow;
  }

  const launcherSession = session.fromPartition(LAUNCHER_PARTITION);
  configureSessionSecurity(launcherSession);
  const icon = getWindowIcon();

  launcherWindow = new BrowserWindow({
    width: 1280,
    height: 820,
    minWidth: 960,
    minHeight: 640,
    title: APP_DISPLAY_NAME,
    icon,
    autoHideMenuBar: true,
    backgroundColor: "#08090e",
    show: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      partition: LAUNCHER_PARTITION,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
      backgroundThrottling: true,
    },
  });

  launcherWindow.setMenuBarVisibility(false);
  if (typeof launcherWindow.removeMenu === "function") {
    launcherWindow.removeMenu();
  }
  applyWindowIcon(launcherWindow, icon);

  attachSharedWindowShortcuts(launcherWindow);

  launcherWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (isSafeExternalHttpUrl(url)) {
      shell.openExternal(url);
    }
    return { action: "deny" };
  });

  launcherWindow.webContents.on("will-navigate", (event, url) => {
    if (url === LAUNCHER_FILE_URL) return;
    event.preventDefault();
    if (isSafeExternalHttpUrl(url)) {
      shell.openExternal(url);
    }
  });

  launcherWindow.webContents.on("will-redirect", (event, url) => {
    if (url === LAUNCHER_FILE_URL) return;
    event.preventDefault();
  });

  launcherWindow.on("close", (event) => {
    if (!isQuitting && (tray || localPanelActive())) {
      event.preventDefault();
      launcherWindow.hide();
    }
  });

  launcherWindow.on("closed", () => {
    launcherWindow = null;
  });

  return launcherWindow;
}

function loadCandidatePanelWindow({ mode, url, label, partition, signal, gen }) {
  return new Promise((resolve) => {
    if (signal && signal.aborted) {
      resolve({ ok: false, error: "Connection was cancelled." });
      return;
    }

    const panelSession = session.fromPartition(partition);
    configureSessionSecurity(panelSession, true);
    if (partition === LOCAL_PARTITION) {
      configureLocalCapabilityMediation(panelSession);
      activeLocalOrigin = new URL(url).origin;
    }

    const icon = getWindowIcon();

    const candidateWin = new BrowserWindow({
      width: 1280,
      height: 820,
      minWidth: 960,
      minHeight: 640,
      title: label ? `${APP_DISPLAY_NAME} — ${label}` : APP_DISPLAY_NAME,
      icon,
      autoHideMenuBar: true,
      backgroundColor: "#08090e",
      show: false,
      webPreferences: {
        preload: path.join(__dirname, "panelPreload.js"),
        partition,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        spellcheck: false,
        backgroundThrottling: true,
      },
    });

    const saveDragDownload = (_event, item, sender) => {
      if (panelWindow !== candidateWin || sender !== candidateWin.webContents) return;
      const chain = item.getURLChain();
      if (chain.length !== 1 || !isSameOrigin(chain[0], url)) return;
      const target = new URL(chain[0]);
      if (!/^\/api\/v1\/servers\/[^/]+\/files\/download$/.test(target.pathname)) return;
      if (target.searchParams.get("desktop_drag") !== "1") return;

      const name = path.win32.basename(item.getFilename())
        .replace(/[<>:"/\\|?*\x00-\x1f]/g, "_").replace(/[. ]+$/, "");
      const { name: stem, ext } = path.parse(name || "download");
      const desktop = app.getPath("desktop");
      let destination = path.join(desktop, `${stem}${ext}`);
      for (let i = 1; fs.existsSync(destination) || dragSavePaths.has(destination); i++) {
        destination = path.join(desktop, `${stem} (${i})${ext}`);
      }
      dragSavePaths.add(destination);
      item.once("done", () => dragSavePaths.delete(destination));
      item.setSavePath(destination);
    };
    panelSession.on("will-download", saveDragDownload);
    candidateWin.once("closed", () => panelSession.removeListener("will-download", saveDragDownload));

    candidateWin.setMenuBarVisibility(false);
    if (typeof candidateWin.removeMenu === "function") {
      candidateWin.removeMenu();
    }
    applyWindowIcon(candidateWin, icon);

    attachSharedWindowShortcuts(candidateWin);

    let settled = false;
    let redirectBlockedReason = null;
    let loadTimer = null;

    const cleanup = () => {
      if (loadTimer) {
        clearTimeout(loadTimer);
        loadTimer = null;
      }
      if (signal) {
        signal.removeEventListener("abort", onAbort);
      }
    };

    const failLoad = (errorMsg) => {
      if (settled) return;
      settled = true;
      cleanup();
      destroyWindowQuietly(candidateWin);
      resolve({ ok: false, error: errorMsg });
    };

    const onAbort = () => {
      failLoad("Connection was cancelled.");
    };

    if (signal) {
      signal.addEventListener("abort", onAbort, { once: true });
    }

    loadTimer = setTimeout(() => {
      failLoad(`Timed out loading panel at ${url}.`);
    }, PANEL_LOAD_TIMEOUT_MS);
    loadTimer.unref();

    candidateWin.webContents.setWindowOpenHandler(({ url: openUrl }) => {
      if (isSafeExternalHttpUrl(openUrl)) {
        shell.openExternal(openUrl);
      }
      return { action: "deny" };
    });

    candidateWin.webContents.on("will-navigate", (event, navUrl) => {
      if (isSameOrigin(navUrl, url)) return;
      event.preventDefault();
      if (isSafeExternalHttpUrl(navUrl)) {
        shell.openExternal(navUrl);
      }
    });

    candidateWin.webContents.on("will-redirect", (event, redirectUrl) => {
      if (isSameOrigin(redirectUrl, url)) return;
      event.preventDefault();
      redirectBlockedReason = `Panel redirected to an untrusted origin (${redirectUrl}). Cross-origin redirects are blocked.`;
      if (!settled) {
        failLoad(redirectBlockedReason);
      }
    });

    const onInitialFail = (_event, errorCode, errorDescription, _validatedURL, isMainFrame) => {
      if (!isMainFrame || settled) return;
      if (errorCode === -3 && !redirectBlockedReason) return;
      const reason = redirectBlockedReason || errorDescription || `error code ${errorCode}`;
      failLoad(
        mode === "remote"
          ? `Could not load remote panel (${url}): ${reason}.`
          : `Could not load Local Panel (${url}): ${reason}.`,
      );
    };

    const onInitialFinish = () => {
      if (settled) return;
      if (!coordinator.isCurrent(gen) || (signal && signal.aborted)) {
        failLoad("Connection was cancelled.");
        return;
      }
      const loadedUrl = candidateWin.webContents.getURL();
      if (redirectBlockedReason || !isSameOrigin(loadedUrl, url)) {
        failLoad(
          redirectBlockedReason ||
            `Loaded document origin (${loadedUrl || "unknown"}) did not match expected panel origin (${url}).`,
        );
        return;
      }
      settled = true;
      cleanup();
      candidateWin.webContents.removeListener("did-fail-load", onInitialFail);
      candidateWin.webContents.removeListener("did-finish-load", onInitialFinish);
      resolve({
        ok: true,
        window: candidateWin,
        discard: () => destroyWindowQuietly(candidateWin),
      });
    };

    candidateWin.webContents.on("did-fail-load", onInitialFail);
    candidateWin.webContents.on("did-finish-load", onInitialFinish);

    candidateWin.loadURL(url).catch((err) => {
      if (!settled) {
        const msg = redirectBlockedReason || (err instanceof Error ? err.message : String(err));
        failLoad(`Could not load panel (${url}): ${msg}`);
      }
    });
  });
}

async function commitPanelWindow(candidate, target) {
  const previousPanel = panelWindow;
  panelWindow = candidate.window;

  if (target.mode === "local" && target.url) {
    activeLocalOrigin = new URL(target.url).origin;
  } else {
    activeLocalOrigin = null;
  }

  const committedWin = panelWindow;
  committedWin.webContents.on(
    "did-fail-load",
    (_event, errorCode, errorDescription, validatedURL, isMainFrame) => {
      if (!isMainFrame || errorCode === -3 || isQuitting) return;
      if (committedWin !== panelWindow) return;
      const current = coordinator.getActiveTarget();
      if (current.mode !== "local" && current.mode !== "remote") return;
      if (!validatedURL || !isSameOrigin(validatedURL, current.url)) return;
      let remoteError = null;
      if (current.mode === "remote") {
        const reason = errorDescription || `error code ${errorCode}`;
        remoteError = `Could not reach remote panel (${current.url}): ${reason}. Verify the server is running and reachable, or choose another panel.`;
      }
      openChooser({ remoteError }).catch(() => {
        broadcastStatus();
      });
    },
  );

  committedWin.webContents.on("did-finish-load", () => {
    capturePanelAppearance(committedWin)
      .then(() => broadcastStatus())
      .catch(() => {});
  });
  capturePanelAppearance(committedWin).catch(() => {});

  committedWin.on("close", (event) => {
    if (!isQuitting && (tray || localPanelActive())) {
      event.preventDefault();
      capturePanelAppearance(committedWin).catch(() => {});
      committedWin.hide();
    }
  });

  committedWin.on("closed", () => {
    if (panelWindow === committedWin) {
      panelWindow = null;
    }
  });

  if (launcherWindow && !launcherWindow.isDestroyed()) {
    launcherWindow.hide();
  }
  if (!committedWin.isDestroyed()) {
    committedWin.show();
    committedWin.focus();
  }
  if (previousPanel && previousPanel !== committedWin) {
    destroyWindowQuietly(previousPanel);
  }
}

function localPanelActive() {
  return backendManager?.status === "running" || backendManager?.status === "starting";
}

function restoreManager() {
  if (!backendManager || isQuitting) return;
  const target = coordinator.getActiveTarget();
  const win = target.mode !== "launcher" && panelWindow && !panelWindow.isDestroyed()
    ? panelWindow : launcherWindow;
  if (!win || win.isDestroyed()) {
    void openChooser();
    return;
  }
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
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
        click: restoreManager,
      },
      {
        label: "Switch Connection (Local / Remote)...",
        click: () => {
          openChooser();
        },
      },
      {
        label: "Restart Local Panel",
        click: () => {
          restartLocalBackend().catch(() => {
            broadcastStatus();
          });
        },
      },
      { type: "separator" },
      {
        label: "Stop Local Panel and Quit",
        click: () => {
          isQuitting = true;
          app.quit();
        },
      },
    ]),
  );
  tray.on("click", restoreManager);
}

/**
 * Push status updates strictly to the isolated launcher window — NEVER to panel windows.
 */
function broadcastStatus() {
  if (launcherWindow && !launcherWindow.isDestroyed()) {
    const hasLocalInstall = backendManager ? backendManager.hasLocalInstallation() : false;
    const store = loadStore(getStorePath());
    launcherWindow.webContents.send("desktop:status-change", {
      backend: backendManager ? backendManager.getSnapshot() : null,
      target: coordinator.getActiveTarget(),
      hasLocalInstall,
      autoStartLocal: store.autoStartLocal !== false,
      appearance: normalizeAppearance(store.appearance),
      installDir: backendManager ? backendManager.installDir : null,
      platform: process.platform,
      remoteError: coordinator.lastRemoteError,
      migrationErrors: store.migrationErrors || [],
    });
  }
}

async function openChooser({ remoteError } = {}) {
  await capturePanelAppearance(panelWindow);
  coordinator.openChooser({ remoteError });
  const win = createLauncherWindow();
  if (panelWindow && !panelWindow.isDestroyed()) {
    panelWindow.hide();
  }
  if (win.webContents.getURL() !== LAUNCHER_FILE_URL) {
    await win.loadFile(LAUNCHER_HTML_PATH);
  }
  if (!win.isDestroyed()) {
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
  }
  broadcastStatus();
}

async function connectLocal() {
  const result = await coordinator.connectLocal({
    startBackend: () => backendManager.start(),
    loadPanel: (opts) => loadCandidatePanelWindow(opts),
    commitPanel: (candidate, target) => commitPanelWindow(candidate, target),
    persistActiveLocal: () => setActiveTarget(getStorePath(), "local", null),
    onBroadcast: () => broadcastStatus(),
  });
  return result.snapshot || backendManager.getSnapshot();
}

async function stopLocalPanel() {
  await coordinator.stopLocal({
    stopBackend: async () => {
      activeLocalOrigin = null;
      await backendManager.stop();
      if (panelWindow && !panelWindow.isDestroyed()) {
        const current = coordinator.getActiveTarget();
        if (current.mode === "local" || current.partition === LOCAL_PARTITION) {
          destroyWindowQuietly(panelWindow);
          panelWindow = null;
        }
      }
    },
    showChooser: () => openChooser(),
    onBroadcast: () => broadcastStatus(),
  });
  return backendManager.getSnapshot();
}

async function connectRemote({ id, name, url }) {
  if (id) {
    const saved = loadStore(getStorePath()).remotes.find((entry) => entry.id === id);
    if (!saved || saved.url !== normalizePanelUrl(url)) {
      throw new Error("Use Add Remote Panel for a different address.");
    }
  }
  const result = await coordinator.connectRemote(
    { id, name, url },
    {
      probeRemote: (targetUrl, opts) => probePanelEndpoint(targetUrl, opts),
      loadPanel: (opts) => loadCandidatePanelWindow(opts),
      commitPanel: (candidate, target) => commitPanelWindow(candidate, target),
      persistRemote: ({ id: profileId, name: displayName, url: normalizedUrl }) => {
        const { store, entry } = upsertRemote(getStorePath(), {
          id: profileId,
          name: displayName,
          url: normalizedUrl,
        });
        setActiveTarget(getStorePath(), "remote", entry.id);
        return { store: loadStore(getStorePath()), entry };
      },
      onBroadcast: () => broadcastStatus(),
    },
  );
  return result;
}

async function restartLocalBackend() {
  const result = await coordinator.restartLocal({
    restartBackend: () => backendManager.restart(),
    loadPanel: (opts) => loadCandidatePanelWindow(opts),
    commitPanel: (candidate, target) => commitPanelWindow(candidate, target),
    persistActiveLocal: () => setActiveTarget(getStorePath(), "local", null),
    onBroadcast: () => broadcastStatus(),
  });
  return result.snapshot || backendManager.getSnapshot();
}

async function deleteRemoteProfile(profileId) {
  try {
    const partitionName = getRemotePartitionName(String(profileId));
    const ses = session.fromPartition(partitionName);
    // Evict local partition cookies/storage on this machine (distinct from server-side logout).
    await ses.clearStorageData();
    await ses.clearAuthCache();
    await ses.clearCache();
  } catch {
    throw new Error("Could not clear the saved panel session. Close the panel and try again.");
  }
  const updated = removeRemote(getStorePath(), profileId);
  const current = coordinator.getActiveTarget();
  if (current.mode === "remote" && current.profileId === profileId && panelWindow) {
    destroyWindowQuietly(panelWindow);
    panelWindow = null;
    await openChooser();
  }
  return updated;
}

function assertLauncherSender(event) {
  validateLauncherSender(event, {
    launcherWindow,
    launcherFileUrl: LAUNCHER_FILE_URL,
  });
}

function assertPanelSender(event) {
  validatePanelSender(event, {
    panelWindow,
    activeTarget: coordinator.getActiveTarget(),
  });
}

function registerIpc() {
  ipcMain.handle("desktop:get-state", (evt) => {
    assertLauncherSender(evt);
    const hasLocalInstall = backendManager.hasLocalInstallation();
    const store = loadStore(getStorePath());
    return {
      store,
      appearance: normalizeAppearance(store.appearance),
      backend: backendManager.getSnapshot(),
      target: coordinator.getActiveTarget(),
      version: app.getVersion(),
      hasLocalInstall,
      installDir: backendManager.installDir,
      platform: process.platform,
      remoteError: coordinator.lastRemoteError,
      migrationErrors: store.migrationErrors || [],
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
    // Test Connection is strictly read-only: never persists or stops incumbent.
    return probePanelEndpoint(url);
  });
  ipcMain.handle("desktop:delete-remote", (evt, id) => {
    assertLauncherSender(evt);
    return deleteRemoteProfile(id);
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
    return openChooser();
  });
  ipcMain.handle("desktop:get-backend-logs", (evt) => {
    assertLauncherSender(evt);
    return backendManager.getLogs();
  });

  // Narrow no-argument panel bridge channel for Switch Connection control.
  ipcMain.handle("desktop:panel-switch-connection", (evt) => {
    assertPanelSender(evt);
    return openChooser();
  });
}

const gotSingleInstanceLock = app.requestSingleInstanceLock();
if (!gotSingleInstanceLock) {
  app.quit();
} else {
  app.on("second-instance", restoreManager);
  app.on("activate", restoreManager);

  app.whenReady().then(async () => {
    backendManager = new LocalBackendManager({
      onStatusChange: (snap) => {
        const current = coordinator.getActiveTarget();
        if (!isQuitting && current.mode === "local" && snap && snap.status === "error") {
          openChooser().catch(() => {
            broadcastStatus();
          });
          return;
        }
        broadcastStatus();
      },
    });
    registerIpc();
    Menu.setApplicationMenu(null);
    try {
      buildTray();
    } catch (error) {
      // Some Linux desktops have no tray. Relaunch still reaches this supervisor.
      console.warn("System tray unavailable:", error.message);
    }
    createLauncherWindow();

    await openChooser();

    // Auto-start default Local Panel unless user disabled auto-start, explicitly
    // opened the switcher (--chooser), or a standalone packaged build has no Local Panel installed yet.
    // Never auto-open a remote connection on startup.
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
    // Keep ownership of the child and its pipes; never adopt a process by port alone.
    if (!isQuitting && localPanelActive()) {
      event.preventDefault();
      for (const win of [panelWindow, launcherWindow]) {
        if (win && !win.isDestroyed()) win.hide();
      }
      return;
    }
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
    if (!localPanelActive() && process.platform !== "darwin") {
      isQuitting = true;
      app.quit();
    }
  });
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    PANEL_FALLBACK_CSP,
    configureSessionSecurity,
    capturePanelAppearance,
    onPanelHeadersReceived,
    withPanelFallbackSecurityHeaders,
  };
}
