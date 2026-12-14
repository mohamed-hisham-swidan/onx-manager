# ONX Manager Desktop App

The Electron app (locked to **45.6.1** in this checkout) opens the same ONX Manager web panel in a native window. Use the system tray to open the window, switch connections, restart the Local Panel, or quit.

- **Local Panel:** Starts an existing installation and waits for it to be ready. **Start Local Panel automatically** is on by default and remembers your choice. Closing the window keeps the Local Panel running in the background. Reopen ONX Manager to return to the same process. On the launcher, **Stop Panel** cancels startup or stops a running Local Panel. If the Local Panel exits unexpectedly, the launcher shows the reason, logs, and a **Restart Local Panel** action.
- **Remote VPS:** Enter the canonical HTTPS panel root URL, not an `/api` endpoint, subpath or raw Compose backend port. Use [protected ingress](../docs/DEPLOYMENT.md#remote-panel-ingress); the Node connection probe and browser renderer must trust the certificate. The probe is followed by a panel load before committing the switch; this does not replace login or WebSocket acceptance. Switching connections leaves the Local Panel running. Use **Stop Local Panel and Quit** in the tray to shut down both the backend and desktop app.

## Prerequisites & Standalone Installers

- **Remote VPS:** The standalone `.exe` (Windows) or `.AppImage` (Linux) needs only the remote panel URL.
- **Local Panel:** Install it once with `.\install.ps1 -Mode local` on Windows or `./install.sh --mode=local` on Linux/macOS.
  - The Desktop App looks for the local installation under `%LOCALAPPDATA%\onx-manager` (Windows) or `~/.local/share/onx-manager` (Linux/macOS). The installer uses that location or links a custom Local installation there.
  - If the Local Panel isn’t installed, the launcher shows the one-time setup command with a **Copy Command** button. Remote VPS connections still work.
  - The Windows installer creates an **ONX Manager (Web)** shortcut for opening the panel in a browser, separate from the desktop app.
- **Windows SmartScreen:** `v0.1.0` desktop binaries are unsigned, so Windows SmartScreen may show a warning on first launch (*More info → Run anyway*).
- **macOS:** Source and optional unsigned CI build only; no signed release or verified native deployment parity.

## Running & Testing

Use Node.js 20.19+ within 20.x or, preferably, Node.js 22.13+ within 22.x for combined frontend and desktop development. See the [development prerequisites](../docs/DEVELOPMENT.md#prerequisites) for the exact locked frontend test range.

```bash
cd desktop
npm ci
npm run lint     # Syntax checks for Electron entry points and helpers
npm test         # Unit tests via Node's built-in test runner
npm start        # Self-heals Electron binary if needed and launches the desktop shell
```

Or launch directly from the repository root (auto-installs `desktop/` packages if missing):

```bash
npm run desktop
```

### Automatic Electron Self-Healing & npm `allowScripts`

Modern npm versions block package `postinstall` scripts (including `electron`'s binary installer) unless approved via `allowScripts`. Even if `node_modules/electron/dist` or `path.txt` is missing after `npm install`, `npm start` / `npm run dev` runs `scripts/ensure-electron.js` via `prestart`/`predev` to automatically restore the binary via `install.js` or cached archive extraction and verify POSIX execute permissions.

If `desktop/node_modules` lives on a filesystem mounted with `noexec` (`EACCES`), `ensure-electron.js` prints instructions to copy `dist/` to an executable folder and set `ELECTRON_OVERRIDE_DIST_PATH`.

Use **Switch Connection** in the panel, the system tray, or `Ctrl+Shift+K` (`Cmd+Shift+K` on macOS).

The launcher and panel use separate sandboxed windows and preloads. The launcher has an in-memory partition; Local Panel has a dedicated persistent partition, and each saved remote profile has its own persistent partition even when origins match. Cookies stay in those panel profiles; there is no native `safeStorage` grant. Removing a saved profile clears that profile's local browser data, not server-side sessions.

## Packaging Installers

```bash
cd desktop
npm run build:win     # Windows NSIS installer and portable .exe in desktop/dist/
npm run build:linux   # Linux AppImage in desktop/dist/
```
