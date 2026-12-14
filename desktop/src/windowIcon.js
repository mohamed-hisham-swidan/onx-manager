"use strict";

const fs = require("node:fs");
const path = require("node:path");

const LINUX_DESKTOP_NAME = "onx-manager.desktop";
const APP_DISPLAY_NAME = "ONX Manager";

/**
 * Resolve the best available window/tray icon path across dev and packaged builds.
 * On Linux, prefers high-resolution PNGs from assets/icons/ (512x512 -> 256x256 -> icon.png).
 * On Windows, prefers icon.ico.
 */
function resolveBrandIconPath({
  relativePath = null,
  platform = process.platform,
  isPackaged = false,
  resourcesPath = process.resourcesPath,
  assetsDir = path.resolve(__dirname, "..", "assets"),
  existsSync = fs.existsSync,
} = {}) {
  const candidateTargets = relativePath
    ? [relativePath]
    : platform === "win32"
      ? ["icon.ico", "icon.png"]
      : [
          path.join("icons", "512x512.png"),
          path.join("icons", "256x256.png"),
          "icon.png",
        ];

  const candidateDirs = [];
  if (isPackaged && resourcesPath) {
    candidateDirs.push(path.join(resourcesPath, "app.asar.unpacked", "assets"));
  }
  candidateDirs.push(assetsDir);

  for (const dir of candidateDirs) {
    for (const target of candidateTargets) {
      const fullPath = path.join(dir, target);
      if (existsSync(fullPath)) {
        return fullPath;
      }
    }
  }

  return path.join(candidateDirs[candidateDirs.length - 1], "icon.png");
}

/**
 * Electron uses the desktop name without ".desktop" for its Wayland app ID
 * and X11 WM_CLASS. Keep it aligned with the packaged launcher entry so KDE
 * can group both windows and find the installed icon independently of setIcon.
 */
function configureDesktopIdentity(electronApp, platform = process.platform) {
  if (!electronApp) return;
  if (typeof electronApp.setName === "function") {
    electronApp.setName(APP_DISPLAY_NAME);
  }
  if (platform === "linux" && typeof electronApp.setDesktopName === "function") {
    electronApp.setDesktopName(LINUX_DESKTOP_NAME);
  }
}

module.exports = {
  APP_DISPLAY_NAME,
  LINUX_DESKTOP_NAME,
  configureDesktopIdentity,
  resolveBrandIconPath,
};
