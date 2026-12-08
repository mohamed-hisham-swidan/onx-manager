"use strict";

const { contextBridge, ipcRenderer } = require("electron");

/**
 * Minimal sandboxed preload exposed strictly to ONX panel windows (local or remote).
 * Exposes ZERO launcher controls, backend lifecycle APIs, log readers, remote CRUD,
 * filesystem access, or credential brokerage.
 */
contextBridge.exposeInMainWorld("onxDesktop", {
  isDesktop: true,
  platform: process.platform,
  switchConnection: () => ipcRenderer.invoke("desktop:panel-switch-connection"),
});
