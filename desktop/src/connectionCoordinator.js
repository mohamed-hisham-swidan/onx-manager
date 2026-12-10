"use strict";

const crypto = require("node:crypto");
const { LOCAL_PARTITION, getRemotePartitionName } = require("./connectionsStore");

/**
 * Single monotonic connection intent coordinator.
 *
 * Governs all navigation/connection intents:
 * - Opening the chooser (tray, shortcut, in-panel Switch Connection)
 * - Starting/restarting/stopping the Local Panel
 * - Connecting to a Remote Panel
 *
 * Every intent increments a monotonic generation and aborts any in-flight
 * AbortController so superseded startups, probes, or loads can NEVER persist
 * state, stop an incumbent, or hijack the visible window.
 */
class ConnectionCoordinator {
  constructor() {
    this.generation = 0;
    this.activeController = null;
    this.activeTarget = {
      mode: "launcher",
      url: null,
      label: "Connection Launcher",
      profileId: null,
      partition: null,
    };
    this.lastRemoteError = null;
  }

  getActiveTarget() {
    return { ...this.activeTarget };
  }

  isCurrent(gen) {
    return gen === this.generation;
  }

  beginIntent(kind) {
    this.generation += 1;
    if (this.activeController) {
      try {
        this.activeController.abort(new Error(`Superseded by ${kind}`));
      } catch {
        // Ignore abort listener errors
      }
    }
    const controller = new AbortController();
    this.activeController = controller;
    return { gen: this.generation, signal: controller.signal, kind };
  }

  openChooser({ remoteError } = {}) {
    const { gen } = this.beginIntent("chooser");
    if (remoteError !== undefined) {
      this.lastRemoteError = remoteError;
    }
    this.activeTarget = {
      mode: "launcher",
      url: null,
      label: "Connection Launcher",
      profileId: null,
      partition: null,
    };
    return { gen };
  }

  async connectLocal({ startBackend, loadPanel, commitPanel, persistActiveLocal, onBroadcast }) {
    const { gen, signal } = this.beginIntent("local");
    const snap = await startBackend({ signal, gen });
    if (!this.isCurrent(gen) || signal.aborted || !snap || snap.status !== "running" || !snap.url) {
      if (onBroadcast) onBroadcast();
      return { committed: false, cancelled: !this.isCurrent(gen) || signal.aborted, snapshot: snap };
    }

    const candidate = await loadPanel({
      mode: "local",
      url: snap.url,
      label: "Local Panel",
      profileId: null,
      partition: LOCAL_PARTITION,
      signal,
      gen,
    });

    if (!this.isCurrent(gen) || signal.aborted) {
      if (candidate && typeof candidate.discard === "function") {
        candidate.discard();
      }
      if (onBroadcast) onBroadcast();
      return { committed: false, cancelled: true, snapshot: snap };
    }

    if (!candidate || !candidate.ok) {
      if (candidate && typeof candidate.discard === "function") {
        candidate.discard();
      }
      if (onBroadcast) onBroadcast();
      throw new Error((candidate && candidate.error) || "Failed to load Local Panel.");
    }

    this.lastRemoteError = null;
    if (persistActiveLocal) persistActiveLocal();
    this.activeTarget = {
      mode: "local",
      url: snap.url,
      label: "Local Panel",
      profileId: null,
      partition: LOCAL_PARTITION,
    };
    if (commitPanel) {
      await commitPanel(candidate, this.activeTarget);
    }
    if (onBroadcast) onBroadcast();
    return { committed: true, cancelled: false, snapshot: snap };
  }

  async restartLocal({ restartBackend, loadPanel, commitPanel, persistActiveLocal, onBroadcast }) {
    const { gen, signal } = this.beginIntent("restart-local");
    const snap = await restartBackend({ signal, gen });
    if (!this.isCurrent(gen) || signal.aborted || !snap || snap.status !== "running" || !snap.url) {
      if (onBroadcast) onBroadcast();
      return { committed: false, cancelled: !this.isCurrent(gen) || signal.aborted, snapshot: snap };
    }

    const candidate = await loadPanel({
      mode: "local",
      url: snap.url,
      label: "Local Panel",
      profileId: null,
      partition: LOCAL_PARTITION,
      signal,
      gen,
    });

    if (!this.isCurrent(gen) || signal.aborted) {
      if (candidate && typeof candidate.discard === "function") {
        candidate.discard();
      }
      if (onBroadcast) onBroadcast();
      return { committed: false, cancelled: true, snapshot: snap };
    }

    if (!candidate || !candidate.ok) {
      if (candidate && typeof candidate.discard === "function") {
        candidate.discard();
      }
      if (onBroadcast) onBroadcast();
      throw new Error((candidate && candidate.error) || "Failed to load restarted Local Panel.");
    }

    this.lastRemoteError = null;
    if (persistActiveLocal) persistActiveLocal();
    this.activeTarget = {
      mode: "local",
      url: snap.url,
      label: "Local Panel",
      profileId: null,
      partition: LOCAL_PARTITION,
    };
    if (commitPanel) {
      await commitPanel(candidate, this.activeTarget);
    }
    if (onBroadcast) onBroadcast();
    return { committed: true, cancelled: false, snapshot: snap };
  }

  async stopLocal({ stopBackend, showChooser, onBroadcast }) {
    this.beginIntent("stop-local");
    await stopBackend();
    if (this.activeTarget.mode === "local") {
      this.activeTarget = {
        mode: "launcher",
        url: null,
        label: "Connection Launcher",
        profileId: null,
        partition: null,
      };
      if (showChooser) {
        await showChooser();
      }
    }
    if (onBroadcast) onBroadcast();
  }

  async connectRemote(
    { id, name, url, keepLocalRunning },
    { probeRemote, loadPanel, commitPanel, persistRemote, stopLocalBackend, onBroadcast },
  ) {
    const { gen, signal } = this.beginIntent("remote");
    const probe = await probeRemote(url, { signal });
    if (!this.isCurrent(gen) || signal.aborted) {
      return { committed: false, cancelled: true, probe };
    }
    if (!probe || !probe.ok) {
      // Do NOT persist or stop incumbent on probe failure.
      throw new Error((probe && probe.error) || "Unable to reach remote ONX Manager panel.");
    }

    const profileId = id ? String(id) : crypto.randomUUID();
    const partition = getRemotePartitionName(profileId);
    const displayLabel = (name && String(name).trim()) || new URL(probe.url).host;

    const candidate = await loadPanel({
      mode: "remote",
      url: probe.url,
      label: displayLabel,
      profileId,
      partition,
      signal,
      gen,
    });

    if (!this.isCurrent(gen) || signal.aborted) {
      if (candidate && typeof candidate.discard === "function") {
        candidate.discard();
      }
      return { committed: false, cancelled: true, probe };
    }

    if (!candidate || !candidate.ok) {
      if (candidate && typeof candidate.discard === "function") {
        candidate.discard();
      }
      // Do NOT persist or stop incumbent when candidate renderer load fails.
      throw new Error((candidate && candidate.error) || "Failed to load remote ONX Manager panel.");
    }

    // Commit ONLY after probe AND validated main-frame load succeed under the current generation.
    const { store, entry } = persistRemote({ id: profileId, name: displayLabel, url: probe.url });
    this.lastRemoteError = null;
    this.activeTarget = {
      mode: "remote",
      url: entry.url,
      label: entry.name,
      profileId: entry.id,
      partition,
    };

    if (commitPanel) {
      await commitPanel(candidate, this.activeTarget);
    }

    // Stop Local Panel process after successful remote handoff unless the user
    // explicitly asked to keep it running in the background (for example a
    // tunnel hosted by the local panel). App quit still stops it via the
    // main-process quit handler. Minecraft servers remain unaffected.
    const keptLocalRunning = Boolean(keepLocalRunning);
    if (stopLocalBackend && !keptLocalRunning) {
      await stopLocalBackend();
    }

    if (onBroadcast) onBroadcast();
    return { committed: true, cancelled: false, entry, store, probe, keptLocalRunning };
  }
}

module.exports = {
  ConnectionCoordinator,
};
