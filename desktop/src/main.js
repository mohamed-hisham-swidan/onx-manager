"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const {
  app,
  BrowserWindow,
  Menu,
  Tray,
  dialog,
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
const COOKIE_FLUSH_TIMEOUT_MS = 1500;
const AUTH_COOKIE_NAMES = new Set(["onx_access", "onx_refresh"]);

const coordinator = new ConnectionCoordinator();
const configuredSessions = new WeakSet();
const panelSessions = new Set();
const dragSavePaths = new Set();
let localCapabilityMediationInstalled = false;

let launcherWindow = null;
let panelWindow = null;
let tray = null;
let backendManager = null;
let isQuitting = false;
let shutdownPromise = null;
let hiddenByClose = false;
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
  let timer;
  try {
    if (!win || win.isDestroyed() || !win.webContents) return null;
    if (typeof win.webContents.executeJavaScript !== "function") return null;
    const serialized = await Promise.race([
      win.webContents.executeJavaScript(
        "JSON.stringify({mode:localStorage.getItem('onx_theme')," +
          "skin:localStorage.getItem('onx_skin')," +
          "corners:localStorage.getItem('onx_corner_style')})",
      ),
      new Promise((resolve) => { timer = setTimeout(resolve, 250); }),
    ]);
    if (typeof serialized !== "string") return null;
    const raw = JSON.parse(serialized);
    if (!raw || typeof raw !== "object") return null;
    if (raw.mode == null && raw.skin == null && raw.corners == null) return null;
    return setAppearance(getStorePath(), normalizeAppearance(raw));
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

function flushSessionCookies(ses) {
  if (!ses || !ses.cookies || typeof ses.cookies.flushStore !== "function") {
    return Promise.resolve();
  }
  return Promise.resolve()
    .then(() => ses.cookies.flushStore())
    .catch(() => {});
}

async function flushPanelCookieStores(timeoutMs = COOKIE_FLUSH_TIMEOUT_MS) {
  const targets = new Set(panelSessions);
  if (panelWindow && !panelWindow.isDestroyed() && panelWindow.webContents?.session) {
    targets.add(panelWindow.webContents.session);
  }
  if (targets.size === 0) return;
  let timer = null;
  try {
    await Promise.race([
      Promise.allSettled([...targets].map((ses) => flushSessionCookies(ses))),
      new Promise((resolve) => {
        timer = setTimeout(resolve, timeoutMs);
        if (typeof timer.unref === "function") timer.unref();
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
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
  if (panelSession) {
    panelSessions.add(ses);
    if (ses.webRequest && typeof ses.webRequest.onHeadersReceived === "function") {
      ses.webRequest.onHeadersReceived(onPanelHeadersReceived);
    }
    if (ses.cookies && typeof ses.cookies.on === "function" && typeof ses.cookies.flushStore === "function") {
      ses.cookies.on("changed", (_event, cookie) => {
        if (cookie && AUTH_COOKIE_NAMES.has(cookie.name)) {
          void flushSessionCookies(ses);
        }
      });
    }
  }
}

function configureLocalCapabilityMediation(ses) {
  if (!ses || localCapabilityMediationInstalled) return;
  localCapabilityMediationInstalled = true;

  ses.webRequest.onBeforeSendHeaders((details, callback) => {
    const requestHeaders = { ...(details.requestHeaders || {}) };
    for (const key of Object.keys(requestHeaders)) {
      if (key.toLowerCase() === LOCAL_CAPABILITY_HEADER.toLowerCase()) delete requestHeaders[key];
    }
    if (activeLocalOrigin && backendManager.ownsOrigin(activeLocalOrigin) &&
        shouldAttachLocalCapability(details.url, activeLocalOrigin)) {
      const token = readLocalCapabilityToken(backendManager.installDir);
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

function configurePopups(contents) {
  // Electron's popup details omit user activation. Consume one recent native input.
  let activatedUntil = 0;
  contents.on("before-mouse-event", (_event, input) => {
    if (input.type === "mouseUp") activatedUntil = Date.now() + 500;
  });
  contents.on("before-input-event", (_event, input) => {
    if (input.type === "keyDown" && input.key === "Enter") activatedUntil = Date.now() + 500;
  });
  contents.setWindowOpenHandler(({ url }) => {
    const activated = Date.now() < activatedUntil;
    activatedUntil = 0;
    if (activated && contents.isFocused() && isSafeExternalHttpUrl(url)) {
      dialog.showMessageBox(BrowserWindow.fromWebContents(contents), {
        type: "question",
        message: "Open this link in your browser?",
        detail: url,
        buttons: ["Cancel", "Open"],
        cancelId: 0,
        defaultId: 0,
      }).then(({ response }) => {
        if (response === 1) return shell.openExternal(url).catch(() => {});
      }).catch(() => {});
    }
    return { action: "deny" };
  });
}

function hideOnClose(win, event) {
  if (isQuitting || (!tray && !localPanelActive())) return;
  event.preventDefault();
  hiddenByClose = true;
  win.hide();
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

  configurePopups(launcherWindow.webContents);

  launcherWindow.webContents.on("will-navigate", (event, url) => {
    if (url !== LAUNCHER_FILE_URL) event.preventDefault();
  });

  launcherWindow.webContents.on("will-redirect", (event, url) => {
    if (url === LAUNCHER_FILE_URL) return;
    event.preventDefault();
  });

  launcherWindow.on("close", (event) => {
    hideOnClose(launcherWindow, event);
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
      const origin = new URL(url).origin;
      if (!backendManager.ownsOrigin(origin)) {
        resolve({ ok: false, error: "Local Panel is no longer running." });
        return;
      }
      configureLocalCapabilityMediation(panelSession);
      activeLocalOrigin = origin;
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

    const saveDragDownload = (event, item, sender) => {
      if (panelWindow !== candidateWin || sender !== candidateWin.webContents) return;
      const chain = item.getURLChain();
      if (chain.length !== 1 || !isSameOrigin(chain[0], url)) return;
      const target = new URL(chain[0]);
      if (!/^\/api\/v1\/servers\/[^/]+\/files\/download$/.test(target.pathname)) return;
      if (target.searchParams.get("desktop_drag") !== "1") return;

      const name = path.win32.basename(item.getFilename())
        .replace(/[<>:"/\\|?*\x00-\x1f]/g, "_").replace(/[. ]+$/, "");
      if (!item.hasUserGesture?.() || !name ||
          /\.(desktop|lnk|url|bat|cmd|exe|msi|ps1|sh|vbs|scr|com|appimage)$/i.test(name) ||
          /^(con|prn|aux|nul|com[1-9]|lpt[1-9]) *(?:\.|$)/i.test(name)) {
        event.preventDefault();
        return;
      }
      // Without setSavePath Electron presents the native Save As dialog.
      if (mode !== "local" || !backendManager.ownsOrigin(target.origin)) return;
      const { name: stem, ext } = path.parse(name);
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
      if (mode === "local") activeLocalOrigin = null;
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

    configurePopups(candidateWin.webContents);

    candidateWin.webContents.on("will-navigate", (event, navUrl) => {
      if (!isSameOrigin(navUrl, url)) event.preventDefault();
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
      if (mode === "local" && !backendManager.ownsOrigin(activeLocalOrigin)) {
        failLoad("Local Panel exited during page load.");
        return;
      }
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

  if (target.mode !== "local") activeLocalOrigin = null;

  const committedWin = panelWindow;
  committedWin.panelTarget = { mode: target.mode, profileId: target.profileId, partition: target.partition };
  committedWin.webContents.on(
    "did-fail-load",
    (_event, errorCode, errorDescription, validatedURL, isMainFrame) => {
      if (!isMainFrame || errorCode === -3 || isQuitting) return;
      if (committedWin !== panelWindow) return;
      if (target.mode === "local") activeLocalOrigin = null;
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
    hideOnClose(committedWin, event);
    if (!isQuitting) capturePanelAppearance(committedWin).catch(() => {});
  });

  committedWin.on("closed", () => {
    if (panelWindow === committedWin) {
      panelWindow = null;
    }
  });

  if (launcherWindow && !launcherWindow.isDestroyed()) {
    launcherWindow.hide();
  }
  if (!hiddenByClose && !committedWin.isDestroyed()) {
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
  hiddenByClose = false;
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
        label: "Switch Connection...",
        click: () => {
          openChooser();
        },
      },
      {
        label: "Stop Local Panel",
        click: () => stopLocalPanel().catch(() => broadcastStatus()),
      },
      { type: "separator" },
      {
        label: "Quit & Stop Local Panel",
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
      store: { remotes: store.remotes },
      appearance: normalizeAppearance(store.appearance),
      installDir: backendManager ? backendManager.installDir : null,
      platform: process.platform,
      remoteError: coordinator.lastRemoteError,
      migrationErrors: store.migrationErrors || [],
    });
  }
}

async function openChooser({ remoteError } = {}) {
  hiddenByClose = false;
  const { gen } = coordinator.openChooser({ remoteError });
  await capturePanelAppearance(panelWindow);
  if (!coordinator.isCurrent(gen) || isQuitting) return;
  const win = createLauncherWindow();
  if (panelWindow && !panelWindow.isDestroyed()) {
    panelWindow.hide();
  }
  if (win.webContents.getURL() !== LAUNCHER_FILE_URL) {
    await win.loadFile(LAUNCHER_HTML_PATH);
  }
  if (!hiddenByClose && coordinator.isCurrent(gen) && !win.isDestroyed()) {
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
  }
  broadcastStatus();
}

async function connectLocal() {
  if (isQuitting) return backendManager.getSnapshot();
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
      if (panelWindow?.panelTarget.mode === "local") {
        destroyWindowQuietly(panelWindow);
        panelWindow = null;
      }
      await backendManager.stop();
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
        const { entry } = upsertRemote(getStorePath(), {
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
  if (isQuitting) return backendManager.getSnapshot();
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
    const target = panelWindow?.panelTarget;
    if (target?.mode === "remote" && target.profileId === profileId && target.partition === partitionName) {
      destroyWindowQuietly(panelWindow);
      panelWindow = null;
      if (coordinator.getActiveTarget().mode === "remote") await openChooser();
    }
    const ses = session.fromPartition(partitionName);
    panelSessions.delete(ses);
    // Evict local partition cookies/storage on this machine (distinct from server-side logout).
    await ses.clearStorageData();
    await ses.clearAuthCache();
    await ses.clearCache();
  } catch {
    throw new Error("Could not clear the saved panel session. Close the panel and try again.");
  }
  return removeRemote(getStorePath(), profileId);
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
      packaged: app.isPackaged,
      onStatusChange: (snap) => {
        if (snap.status !== "running") activeLocalOrigin = null;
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

  const shutdown = () => {
    if (shutdownPromise) return shutdownPromise;
    isQuitting = true;
    coordinator.beginIntent("quit");
    shutdownPromise = Promise.resolve().then(async () => {
      try {
        await flushPanelCookieStores();
        if (backendManager) await backendManager.stop();
      } finally {
        app.exit(0);
      }
    });
    return shutdownPromise;
  };
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);

  app.on("before-quit", (event) => {
    if (!isQuitting && localPanelActive()) {
      event.preventDefault();
      hiddenByClose = true;
      for (const win of [panelWindow, launcherWindow]) {
        if (win && !win.isDestroyed()) win.hide();
      }
      return;
    }
    isQuitting = true;
    if (shutdownPromise || backendManager?.child || backendManager?._startingPromise ||
        backendManager?._stoppingPromise || backendManager?._reconcilerChild) {
      event.preventDefault();
      void shutdown();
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
