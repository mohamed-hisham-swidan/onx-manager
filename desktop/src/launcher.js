"use strict";

function cleanErrorMessage(message) {
  if (typeof message !== "string") return message;
  let cleaned = message.trim();
  // Strip the Electron IPC wrapper, e.g.
  // "Error invoking remote method 'desktop:connect-remote': Error: Could not reach ..."
  cleaned = cleaned.replace(
    /^Error invoking remote method '[^']+':\s*(?:Error:\s*)?/i,
    "",
  );
  cleaned = cleaned.replace(/^Error:\s*/, "");
  return cleaned;
}

const APPEARANCE_MODES = ["dark", "light"];
const APPEARANCE_SKINS = ["graphite", "azure", "emerald", "amethyst", "amber", "crimson"];
const APPEARANCE_CORNERS = ["rounded", "sharp"];
const DEFAULT_APPEARANCE = { mode: "dark", skin: "graphite", corners: "rounded" };

function normalizeAppearance(raw) {
  const source = raw && typeof raw === "object" ? raw : {};
  return {
    mode: APPEARANCE_MODES.includes(source.mode) ? source.mode : DEFAULT_APPEARANCE.mode,
    skin: APPEARANCE_SKINS.includes(source.skin) ? source.skin : DEFAULT_APPEARANCE.skin,
    corners: APPEARANCE_CORNERS.includes(source.corners)
      ? source.corners
      : DEFAULT_APPEARANCE.corners,
  };
}

function applyAppearance(appearance, doc) {
  const normalized = normalizeAppearance(appearance);
  const target = doc || (typeof document !== "undefined" ? document : null);
  const root = target && target.documentElement ? target.documentElement : null;
  if (!root) return normalized;
  if (typeof root.setAttribute === "function") {
    root.setAttribute("data-mode", normalized.mode);
    root.setAttribute("data-skin", normalized.skin);
    root.setAttribute("data-corners", normalized.corners);
  }
  if (root.dataset) {
    root.dataset.mode = normalized.mode;
    root.dataset.skin = normalized.skin;
    root.dataset.corners = normalized.corners;
  }
  if (root.classList && typeof root.classList.toggle === "function") {
    root.classList.toggle("dark", normalized.mode === "dark");
  }
  return normalized;
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { cleanErrorMessage, normalizeAppearance, applyAppearance, DEFAULT_APPEARANCE };
}

(function initLauncher() {
  const api = typeof window !== "undefined" ? window.onxDesktop : undefined;
  if (!api) return;

  const backendDot = document.getElementById("backend-dot");
  const backendStatusText = document.getElementById("backend-status-text");
  const localSetupCard = document.getElementById("local-setup-card");
  const localSetupCmd = document.getElementById("local-setup-cmd");
  const btnCopySetupCmd = document.getElementById("btn-copy-setup-cmd");
  const localSplash = document.getElementById("local-splash");
  const localError = document.getElementById("local-error");
  const backendLogs = document.getElementById("backend-logs");
  const btnConnectLocal = document.getElementById("btn-connect-local");
  const btnStopLocal = document.getElementById("btn-stop-local");
  const btnRestartLocal = document.getElementById("btn-restart-local");
  const btnToggleLogs = document.getElementById("btn-toggle-logs");
  const chkAutoStartLocal = document.getElementById("chk-auto-start-local");

  const remoteForm = document.getElementById("remote-form");
  const remoteNameInput = document.getElementById("remote-name");
  const remoteUrlInput = document.getElementById("remote-url");
  const remoteStatus = document.getElementById("remote-status");
  const btnTestRemote = document.getElementById("btn-test-remote");
  const btnConnectRemote = document.getElementById("btn-connect-remote");
  const savedRemotesWrap = document.getElementById("saved-remotes-wrap");
  const savedRemotesList = document.getElementById("saved-remotes");
  const btnToggleAddRemote = document.getElementById("btn-toggle-add-remote");
  const addRemoteChevron = document.getElementById("add-remote-chevron");

  let hasLocalInstall = true;
  let currentPlatform = "linux";
  let setupCommand = "";
  let copyResetTimer = null;
  let lastDisplayedRemoteError = null;
  let testProbeSeq = 0;
  let editingId = null;

  function resetRemoteForm() {
    editingId = null;
    remoteForm.reset();
    remoteUrlInput.readOnly = false;
    remoteUrlInput.removeAttribute("title");
    btnConnectRemote.textContent = "Connect & Save";
    remoteStatus.style.display = "none";
    ++testProbeSeq;
    btnTestRemote.disabled = false;
  }

  remoteUrlInput.addEventListener("input", () => {
    ++testProbeSeq;
    btnTestRemote.disabled = false;
    remoteStatus.style.display = "none";
  });

  function getZeroGitInstallCommand(platform) {
    if (platform === "win32") {
      return 'Invoke-WebRequest -Uri "https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/heads/master.zip" -OutFile "onx-manager.zip"; Expand-Archive -Path "onx-manager.zip" -DestinationPath "." -Force; cd onx-manager-master; powershell -ExecutionPolicy Bypass -File .\\install.ps1';
    }
    return "curl -fsSL https://raw.githubusercontent.com/mohamed-hisham-swidan/onx-manager/master/install.sh | bash -s -- --mode=local";
  }

  function isMissingVenvError(message) {
    return typeof message === "string" && /virtualenv not found/i.test(message);
  }

  function renderLocalSetupCard(installed, platform) {
    if (!localSetupCard || !localSetupCmd) return;
    if (installed === false) {
      setupCommand = getZeroGitInstallCommand(platform);
      localSetupCmd.textContent = setupCommand;
      localSetupCard.classList.add("open");
    } else {
      setupCommand = "";
      localSetupCmd.textContent = "";
      localSetupCard.classList.remove("open");
    }
  }

  function updateStopButtonVisibility(status) {
    if (!btnStopLocal) return;
    const canStop = status === "starting" || status === "running";
    btnStopLocal.style.display = canStop ? "inline-flex" : "none";
  }

  function renderBackendStatus(backend) {
    if (!backend) return;

    if (
      hasLocalInstall === false &&
      (backend.status === "stopped" || isMissingVenvError(backend.error))
    ) {
      backendDot.className = "dot";
      backendStatusText.textContent = "Local Panel not installed";
      updateStopButtonVisibility("stopped");
      if (localSplash) {
        localSplash.style.display = "none";
      }
      localError.style.display = "none";
      localError.textContent = "";
      return;
    }

    backendDot.className = `dot ${backend.status}`;
    updateStopButtonVisibility(backend.status);
    if (backend.status === "running") {
      backendStatusText.textContent = `Running on 127.0.0.1:${backend.port}`;
      if (localSplash) {
        localSplash.style.display = "none";
      }
    } else if (backend.status === "starting") {
      backendStatusText.textContent = "Starting Local Panel...";
      if (localSplash) {
        localSplash.style.display = "block";
        localSplash.textContent =
          "Launching Local Panel and preparing your dashboard...";
      }
    } else if (backend.status === "error") {
      backendStatusText.textContent =
        backend.error && backend.error.includes("exited unexpectedly")
          ? "Local Panel crashed unexpectedly"
          : "Local Panel failed to start";
      if (localSplash) {
        localSplash.style.display = "none";
      }
    } else {
      backendStatusText.textContent = "Local Panel stopped";
      if (localSplash) {
        localSplash.style.display = "none";
      }
    }

    if (backend.error) {
      localError.style.display = "block";
      localError.textContent = cleanErrorMessage(backend.error);
    } else {
      localError.style.display = "none";
      localError.textContent = "";
    }
  }

  function showRemoteMessage(text, kind) {
    remoteStatus.style.display = "block";
    remoteStatus.className = `alert ${kind || ""}`;
    remoteStatus.textContent = cleanErrorMessage(text);
  }

  function setAddRemoteFormOpen(open) {
    remoteForm.style.display = open ? "block" : "none";
    if (btnToggleAddRemote) {
      btnToggleAddRemote.setAttribute("aria-expanded", String(open));
    }
    if (addRemoteChevron) {
      addRemoteChevron.textContent = open ? "▾" : "▸";
    }
  }

  if (btnToggleAddRemote) {
    btnToggleAddRemote.addEventListener("click", () => {
      const open = remoteForm.style.display === "none" || editingId !== null;
      resetRemoteForm();
      setAddRemoteFormOpen(open);
      if (open) remoteNameInput.focus();
    });
  }

  async function connectRemote(profile) {
    const result = await api.connectRemote(profile);
    if (result?.committed) {
      resetRemoteForm();
      renderSavedRemotes(result.store.remotes);
    }
  }

  function renderSavedRemotes(remotes) {
    if (!Array.isArray(remotes) || remotes.length === 0) {
      savedRemotesWrap.style.display = "none";
      savedRemotesList.innerHTML = "";
      if (btnToggleAddRemote) {
        btnToggleAddRemote.style.display = "none";
      }
      setAddRemoteFormOpen(true);
      return;
    }
    savedRemotesWrap.style.display = "block";
    if (btnToggleAddRemote) {
      btnToggleAddRemote.style.display = "inline-flex";
    }
    setAddRemoteFormOpen(false);
    savedRemotesList.innerHTML = "";
    for (const item of remotes) {
      const row = document.createElement("div");
      row.className = "saved-item";

      const meta = document.createElement("div");
      meta.className = "saved-meta";
      const nameEl = document.createElement("div");
      nameEl.className = "saved-name";
    nameEl.textContent = `Remote · ${item.name}`;
      const urlEl = document.createElement("div");
      urlEl.className = "saved-url";
      urlEl.textContent = item.url;
      meta.appendChild(nameEl);
      meta.appendChild(urlEl);
    const feedback = document.createElement("div");
    feedback.setAttribute("role", "status");
    meta.appendChild(feedback);

      const actions = document.createElement("div");
      actions.className = "row";
      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.textContent = "Connect";
    openBtn.className = "primary";
      openBtn.addEventListener("click", async () => {
      openBtn.disabled = true;
      feedback.className = "";
      feedback.textContent = `Connecting to ${item.name}…`;
        try {
          await connectRemote({
            id: item.id,
            name: item.name,
            url: item.url,
          });
        } catch (err) {
        feedback.className = "error";
        feedback.textContent = err.message || "Failed to connect";
      } finally {
        openBtn.disabled = false;
        }
      });

      const testBtn = document.createElement("button");
      testBtn.type = "button";
      testBtn.className = "ghost";
      testBtn.textContent = "Test";
      testBtn.addEventListener("click", async () => {
        testBtn.disabled = true;
      feedback.className = "";
      feedback.textContent = `Checking ${item.name}…`;
        try {
          const result = await api.probeRemote(item.url);
        feedback.className = result.ok ? "ok" : "error";
        feedback.textContent = result.ok ? `${item.name} is reachable` : result.error;
        } catch {
        feedback.className = "error";
        feedback.textContent = "Could not test this panel.";
        } finally {
          testBtn.disabled = false;
        }
      });
      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.textContent = "Edit";
      editBtn.addEventListener("click", () => {
        resetRemoteForm();
        editingId = item.id;
        remoteNameInput.value = item.name;
        remoteUrlInput.value = item.url;
        remoteUrlInput.readOnly = true;
        remoteUrlInput.title = "Use Add Remote Panel for a different address.";
        btnConnectRemote.textContent = "Save & Connect";
        setAddRemoteFormOpen(true);
        remoteNameInput.focus();
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.textContent = "Remove";
      delBtn.addEventListener("click", async () => {
        delBtn.disabled = true;
        try {
          const updated = await api.deleteRemote(item.id);
          resetRemoteForm();
          renderSavedRemotes(updated.remotes);
        } catch {
        feedback.className = "error";
        feedback.textContent = "Could not remove the panel. Close its session and try again.";
          delBtn.disabled = false;
        }
      });

      delBtn.className = "ghost remove";
    actions.append(openBtn, testBtn, editBtn, delBtn);
      row.appendChild(meta);
      row.appendChild(actions);
      savedRemotesList.appendChild(row);
    }
  }

  if (btnCopySetupCmd) {
    btnCopySetupCmd.addEventListener("click", async () => {
      if (!setupCommand) return;
      let copied = false;
      try {
        if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
          await navigator.clipboard.writeText(setupCommand);
          copied = true;
        }
      } catch {
        copied = false;
      }
      if (!copied) {
        try {
          const textarea = document.createElement("textarea");
          textarea.value = setupCommand;
          textarea.setAttribute("readonly", "");
          textarea.style.position = "fixed";
          textarea.style.opacity = "0";
          document.body.appendChild(textarea);
          textarea.select();
          copied = document.execCommand("copy");
          document.body.removeChild(textarea);
        } catch {
          copied = false;
        }
      }
      if (copyResetTimer) clearTimeout(copyResetTimer);
      btnCopySetupCmd.textContent = copied ? "Copied!" : "Copy failed — select manually";
      copyResetTimer = setTimeout(() => {
        btnCopySetupCmd.textContent = "Copy Command";
        copyResetTimer = null;
      }, 2000);
    });
  }

  btnConnectLocal.addEventListener("click", async () => {
    btnConnectLocal.disabled = true;
    try {
      await api.connectLocal();
    } catch (err) {
      const msg = cleanErrorMessage(err.message || "Failed to start Local Panel.");
      if (hasLocalInstall === false && isMissingVenvError(msg)) {
        renderLocalSetupCard(false, currentPlatform);
        localError.style.display = "none";
        localError.textContent = "";
      } else {
        localError.style.display = "block";
        localError.textContent = msg;
      }
    } finally {
      btnConnectLocal.disabled = false;
    }
  });

  if (btnStopLocal) {
    btnStopLocal.addEventListener("click", async () => {
      btnStopLocal.disabled = true;
      try {
        await api.stopLocal();
      } catch (err) {
        localError.style.display = "block";
        localError.textContent = cleanErrorMessage(err.message || "Failed to stop Local Panel.");
      } finally {
        btnStopLocal.disabled = false;
      }
    });
  }

  btnRestartLocal.addEventListener("click", async () => {
    btnRestartLocal.disabled = true;
    try {
      await api.restartBackend();
    } catch (err) {
      const msg = cleanErrorMessage(err.message || "Failed to restart Local Panel.");
      if (hasLocalInstall === false && isMissingVenvError(msg)) {
        renderLocalSetupCard(false, currentPlatform);
        localError.style.display = "none";
        localError.textContent = "";
      } else {
        localError.style.display = "block";
        localError.textContent = msg;
      }
    } finally {
      btnRestartLocal.disabled = false;
    }
  });

  if (chkAutoStartLocal) {
    chkAutoStartLocal.addEventListener("change", async () => {
      const desired = Boolean(chkAutoStartLocal.checked);
      chkAutoStartLocal.disabled = true;
      try {
        const updated = await api.setAutoStartLocal(desired);
        if (updated && typeof updated.autoStartLocal === "boolean") {
          chkAutoStartLocal.checked = updated.autoStartLocal;
        }
      } catch {
        chkAutoStartLocal.checked = !desired;
      } finally {
        chkAutoStartLocal.disabled = false;
      }
    });
  }

  btnToggleLogs.addEventListener("click", async () => {
    const isOpen = backendLogs.classList.toggle("open");
    btnToggleLogs.setAttribute("aria-expanded", String(isOpen));
    if (isOpen) {
      try {
        const lines = await api.getBackendLogs();
        backendLogs.textContent = lines.length ? lines.join("\n") : "No output yet.";
      } catch {
        backendLogs.textContent = "Logs unavailable. Close and reopen to try again.";
      }
    }
  });

  btnTestRemote.addEventListener("click", async () => {
    const url = remoteUrlInput.value.trim();
    if (!url) {
      showRemoteMessage("Enter a remote panel URL first.", "error");
      return;
    }
    const seq = ++testProbeSeq;
    btnTestRemote.disabled = true;
    showRemoteMessage("Checking remote ONX panel...");
    try {
      const res = await api.probeRemote(url);
      if (seq !== testProbeSeq) return;
      if (res.ok) {
        const authLabel =
          res.authMode === "local_zero_login"
            ? "Passwordless Local"
            : res.authMode === "jwt" || res.authMode === "cookie_session"
              ? "Session Login"
              : null;
        const meta = [
          res.version ? `v${res.version}` : null,
          res.deploymentProfile ? `${res.deploymentProfile.toUpperCase()} profile` : null,
          authLabel,
        ]
          .filter(Boolean)
          .join(" · ");
        showRemoteMessage(`Reachable (${meta || "ONX Panel OK"})`, "ok");
      } else {
        showRemoteMessage(res.error || "Remote panel did not respond as ONX Manager.", "error");
      }
    } catch (err) {
      if (seq !== testProbeSeq) return;
      showRemoteMessage(err.message || "Probe failed.", "error");
    } finally {
      if (seq === testProbeSeq) {
        btnTestRemote.disabled = false;
      }
    }
  });

  remoteForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const url = remoteUrlInput.value.trim();
    const name = remoteNameInput.value.trim();
    if (!url) return;
    btnConnectRemote.disabled = true;
    showRemoteMessage("Connecting to panel…");
    try {
      await connectRemote({ id: editingId || undefined, name, url });
    } catch (err) {
      showRemoteMessage(err.message || "Failed to connect to remote panel.", "error");
    } finally {
      btnConnectRemote.disabled = false;
    }
  });

  function applyStatePayload(payload) {
    if (!payload) return;
    if (payload.store?.remotes) {
      if (editingId && (payload.target?.mode === "remote" ||
          !payload.store.remotes.some((remote) => remote.id === editingId))) resetRemoteForm();
      renderSavedRemotes(payload.store.remotes);
    }
    if (payload.appearance) {
      applyAppearance(payload.appearance);
    } else if (payload.store?.appearance) {
      applyAppearance(payload.store.appearance);
    }
    if (typeof payload.hasLocalInstall === "boolean") {
      hasLocalInstall = payload.hasLocalInstall;
    }
    if (payload.platform) {
      currentPlatform = payload.platform;
    }
    if (chkAutoStartLocal) {
      const pref =
        typeof payload.autoStartLocal === "boolean"
          ? payload.autoStartLocal
          : typeof payload.store?.autoStartLocal === "boolean"
            ? payload.store.autoStartLocal
            : null;
      if (pref !== null) {
        chkAutoStartLocal.checked = pref;
      }
    }
    renderLocalSetupCard(hasLocalInstall, currentPlatform);
    if (payload.backend) {
      renderBackendStatus(payload.backend);
    }
    if (payload.remoteError) {
      if (payload.remoteError !== lastDisplayedRemoteError) {
        lastDisplayedRemoteError = payload.remoteError;
        showRemoteMessage(payload.remoteError, "error");
      }
    } else if (Array.isArray(payload.migrationErrors) && payload.migrationErrors.length > 0) {
      const summary = payload.migrationErrors
        .map((m) => `${m.name || m.url}: ${m.error}`)
        .join("\n");
      if (summary !== lastDisplayedRemoteError) {
        lastDisplayedRemoteError = summary;
        showRemoteMessage(`Some legacy remote profiles were skipped:\n${summary}`, "error");
      }
    } else {
      lastDisplayedRemoteError = null;
    }
  }

  api.onStatusChange((payload) => {
    applyStatePayload(payload);
  });

  api.getState().then((state) => {
    applyStatePayload(state);
  }).catch(() => {
    showRemoteMessage("Could not load saved panels. Reopen the connection manager.", "error");
  });
})();
