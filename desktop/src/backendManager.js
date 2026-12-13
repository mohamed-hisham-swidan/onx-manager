"use strict";

const { createHmac, randomBytes, timingSafeEqual } = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const { spawn, execFileSync } = require("node:child_process");

const { normalizePanelUrl } = require("./connectionsStore");

const MAX_LOG_LINES = 120;
const MAX_PROBE_RESPONSE_BYTES = 256 * 1024; // 256 KiB hard response cap for probes

const TLS_ERROR_CODES = new Set([
  "DEPTH_ZERO_SELF_SIGNED_CERT",
  "SELF_SIGNED_CERT_IN_CHAIN",
  "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
  "UNABLE_TO_GET_ISSUER_CERT",
  "UNABLE_TO_GET_ISSUER_CERT_LOCALLY",
  "CERT_HAS_EXPIRED",
  "CERT_NOT_YET_VALID",
  "ERR_TLS_CERT_ALTNAME_INVALID",
  "CERT_UNTRUSTED",
  "CERT_REVOKED",
  "CERT_REJECTED",
  "HOSTNAME_MISMATCH",
]);

function classifyProbeError(err, urlString) {
  const code = err && typeof err.code === "string" ? err.code : "";
  const message = err instanceof Error ? err.message : String(err);

  if (code === "ONX_PROBE_ABORTED" || (err && err.name === "AbortError")) {
    return {
      errorKind: "cancelled",
      error: "Connection check was cancelled.",
    };
  }
  if (code === "ONX_PROBE_TIMEOUT") {
    return {
      errorKind: "timeout",
      error: `Timed out waiting for ${urlString} to respond.`,
    };
  }
  if (code === "ONX_PROBE_TOO_LARGE") {
    return {
      errorKind: "unsupported",
      error: `Endpoint at ${urlString} returned an unexpectedly large response and does not appear to be an ONX Manager panel.`,
    };
  }
  if (
    TLS_ERROR_CODES.has(code) ||
    /certificate|tls|ssl|self[- ]signed|altname/i.test(message)
  ) {
    return {
      errorKind: "tls",
      error: `TLS certificate verification failed for ${urlString} (${code || message}). Install a valid certificate or add your private CA to the OS trust store; ONX Desktop does not bypass TLS verification.`,
    };
  }
  if (
    code === "ECONNREFUSED" ||
    code === "ENOTFOUND" ||
    code === "EHOSTUNREACH" ||
    code === "ENETUNREACH" ||
    code === "ECONNRESET" ||
    code === "ETIMEDOUT"
  ) {
    return {
      errorKind: "unreachable",
      error: `Could not reach ${urlString} (${code}). Verify the hostname, port, firewall, and that ONX Manager is running.`,
    };
  }
  return {
    errorKind: "unreachable",
    error: message || `Could not reach ${urlString}.`,
  };
}

function addAncestors(list, startPath, depth = 4) {
  if (!startPath) return;
  let current = path.resolve(startPath);
  for (let i = 0; i <= depth; i++) {
    list.push(current);
    const parent = path.dirname(current);
    if (parent === current) break;
    current = parent;
  }
}

function trustedDirectory(dir) {
  if (process.platform === "win32") return true;
  try {
    const stat = fs.statSync(dir);
    return stat.isDirectory() && !(stat.mode & 0o002) &&
      (stat.uid === 0 || stat.uid === process.getuid());
  } catch {
    return false;
  }
}

function formatUrlHost(host) {
  return net.isIPv6(host) ? `[${host}]` : host;
}

function isLive(child) {
  return child && child.exitCode === null && child.signalCode === null;
}

function resolveInstallDir(
  explicitDir,
  env = process.env,
  cwd = process.cwd(),
  execPath = process.execPath,
  moduleRoot = path.resolve(__dirname, "..", ".."),
  packaged = Boolean(env.APPIMAGE || moduleRoot?.includes("app.asar")),
) {
  if (explicitDir) {
    if (!trustedDirectory(explicitDir)) throw new Error("Untrusted Local Panel installation directory.");
    return path.resolve(explicitDir);
  }
  const standardDir =
    process.platform === "win32" && env.LOCALAPPDATA
      ? path.join(env.LOCALAPPDATA, "onx-manager")
      : path.join(os.homedir(), ".local", "share", "onx-manager");
  const defaults = process.platform === "win32" ? [standardDir] : [standardDir, "/opt/onx-manager"];
  const candidates = [];
  if (env.ONX_INSTALL_DIR) candidates.push(env.ONX_INSTALL_DIR);
  if (packaged) candidates.push(...defaults);
  if (moduleRoot) candidates.push(moduleRoot);

  if (env.APPIMAGE) {
    addAncestors(candidates, path.dirname(env.APPIMAGE), 4);
  }
  if (execPath) {
    addAncestors(candidates, path.dirname(execPath), 4);
  }
  if (cwd) {
    addAncestors(candidates, cwd, 4);
  }

  if (!packaged) candidates.push(...defaults);
  const trusted = [...new Set(candidates)].filter(trustedDirectory);

  // First pass: prefer a complete local installation (both backend/pyproject.toml and backend/.venv).
  for (const dir of trusted) {
    if (dir && hasLocalInstallation(dir)) {
      return path.resolve(dir);
    }
  }
  // Second pass: fall back to the first candidate containing backend/pyproject.toml.
  for (const dir of trusted) {
    if (
      dir &&
      fs.existsSync(path.join(dir, "backend", "pyproject.toml"))
    ) {
      return path.resolve(dir);
    }
  }
  if (trusted.includes(env.ONX_INSTALL_DIR)) return path.resolve(env.ONX_INSTALL_DIR);
  if (fs.existsSync(standardDir) && !trusted.includes(standardDir)) return null;
  return standardDir;
}

function findVenvPython(installDir) {
  const winPy = path.join(installDir, "backend", ".venv", "Scripts", "python.exe");
  const posixPy = path.join(installDir, "backend", ".venv", "bin", "python");
  if (process.platform === "win32" && fs.existsSync(winPy)) return winPy;
  if (fs.existsSync(posixPy)) return posixPy;
  if (fs.existsSync(winPy)) return winPy;
  return null;
}

function hasLocalInstallation(installDir) {
  if (!installDir) return false;
  const resolved = path.resolve(installDir);
  return (
    fs.existsSync(path.join(resolved, "backend", "pyproject.toml")) &&
    Boolean(findVenvPython(resolved))
  );
}

function _readConfiguredBindHost(backendDir) {
  try {
    const settingsPath = path.join(backendDir, "config", "settings.yaml");
    if (!fs.existsSync(settingsPath)) return null;
    const raw = fs.readFileSync(settingsPath, "utf8");
    const match = raw.match(/^\s*panel_bind_host:\s*['"]?([^'"\s#]+)['"]?/m);
    return match && match[1] ? match[1].trim() : null;
  } catch {
    return null;
  }
}

function isPortFree(port, host = "127.0.0.1") {
  return new Promise((resolve) => {
    const server = net.createServer();
    server.unref();
    server.once("error", () => resolve(false));
    server.once("listening", () => {
      server.close(() => resolve(true));
    });
    server.listen(port, host);
  });
}

async function findAvailablePort(preferredPort = 8000, span = 50, host = "127.0.0.1") {
  for (let offset = 0; offset < span; offset++) {
    const port = preferredPort + offset;
    if (await isPortFree(port, host)) {
      return port;
    }
  }
  throw new Error(`No free loopback port found between ${preferredPort} and ${preferredPort + span - 1}.`);
}

function httpGetJson(urlString, timeoutOrOptions = 5000) {
  const opts =
    typeof timeoutOrOptions === "number"
      ? { timeoutMs: timeoutOrOptions }
      : timeoutOrOptions || {};
  const timeoutMs = Math.max(100, Number(opts.timeoutMs || 5000));
  const maxBytes = Math.max(1024, Number(opts.maxBytes || MAX_PROBE_RESPONSE_BYTES));
  const signal = opts.signal || null;

  return new Promise((resolve, reject) => {
    if (signal && signal.aborted) {
      const abortErr = new Error("Request aborted");
      abortErr.code = "ONX_PROBE_ABORTED";
      reject(abortErr);
      return;
    }

    const parsed = new URL(urlString);
    const transport = parsed.protocol === "https:" ? https : http;
    let settled = false;
    let req = null;
    let overallTimer = null;

    const cleanup = () => {
      if (overallTimer) {
        clearTimeout(overallTimer);
        overallTimer = null;
      }
      if (signal) {
        signal.removeEventListener("abort", onAbort);
      }
    };

    const fail = (err) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(err);
    };

    const succeed = (result) => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve(result);
    };

    const onAbort = () => {
      const abortErr = new Error("Request aborted");
      abortErr.code = "ONX_PROBE_ABORTED";
      if (req) req.destroy(abortErr);
      fail(abortErr);
    };

    if (signal) {
      signal.addEventListener("abort", onAbort, { once: true });
    }

    // Hard overall wall-clock deadline covering DNS, TCP, TLS, headers, and full body read.
    overallTimer = setTimeout(() => {
      const timeoutErr = new Error(`Request timed out after ${timeoutMs}ms`);
      timeoutErr.code = "ONX_PROBE_TIMEOUT";
      if (req) req.destroy(timeoutErr);
      fail(timeoutErr);
    }, timeoutMs);
    overallTimer.unref();

    req = transport.request(
      parsed,
      {
        method: "GET",
        headers: { Accept: "application/json" },
        // Strict TLS verification is always enforced (rejectUnauthorized stays default true).
      },
      (res) => {
        const chunks = [];
        let totalBytes = 0;
        res.on("data", (chunk) => {
          totalBytes += chunk.length;
          if (totalBytes > maxBytes) {
            const sizeErr = new Error(`Response exceeded ${maxBytes} bytes`);
            sizeErr.code = "ONX_PROBE_TOO_LARGE";
            res.destroy(sizeErr);
            req.destroy(sizeErr);
            fail(sizeErr);
            return;
          }
          chunks.push(chunk);
        });
        res.on("error", fail);
        res.on("end", () => {
          if (settled) return;
          const body = Buffer.concat(chunks).toString("utf8");
          let json = null;
          try {
            json = JSON.parse(body);
          } catch {
            json = null;
          }
          succeed({
            status: res.statusCode || 0,
            headers: res.headers || {},
            location: res.headers && typeof res.headers.location === "string" ? res.headers.location : null,
            data: json,
          });
        });
      },
    );
    req.on("error", fail);
    req.end();
  });
}

function safeDiagnostic(line) {
  return String(line).split(/\r?\n/).map((part) =>
    /(?:authorization|bearer\s|cookie|password|passphrase|secret|token|api[_-]?key|capability|playit\.gg|https?:\/\/[^\s/]*@|https?:\/\/\S+[?#])/i.test(part)
      ? "[Sensitive diagnostic omitted]"
      : part,
  ).join("\n");
}

function makeProbeError(baseUrl, errorKind, error) {
  return {
    ok: false,
    url: baseUrl,
    version: null,
    initialized: null,
    deploymentProfile: null,
    authMode: null,
    passwordConfigured: null,
    errorKind,
    error,
  };
}

async function probePanelEndpoint(rawUrl, timeoutOrOptions = 8000) {
  const opts =
    typeof timeoutOrOptions === "number"
      ? { timeoutMs: timeoutOrOptions }
      : timeoutOrOptions || {};
  const totalTimeoutMs = Math.max(200, Number(opts.timeoutMs || 8000));
  const maxBytes = Math.max(1024, Number(opts.maxBytes || MAX_PROBE_RESPONSE_BYTES));
  const signal = opts.signal || null;

  let baseUrl;
  try {
    baseUrl = normalizePanelUrl(rawUrl);
  } catch (err) {
    return makeProbeError(
      "",
      "invalid_url",
      err instanceof Error ? err.message : String(err),
    );
  }

  const deadline = Date.now() + totalTimeoutMs;
  const remainingMs = () => Math.max(50, deadline - Date.now());

  try {
    const statusRes = await httpGetJson(`${baseUrl}/api/v1/setup/status`, {
      timeoutMs: remainingMs(),
      maxBytes,
      signal,
    });
    if (statusRes.status >= 300 && statusRes.status < 400) {
      let redirectMsg = `Remote panel returned an unexpected HTTP ${statusRes.status} redirect.`;
      if (statusRes.location) {
        try {
          const redirected = new URL(statusRes.location, baseUrl);
          if (redirected.origin !== baseUrl) {
            redirectMsg = `Remote panel redirected to a different origin (${redirected.origin}). Cross-origin redirects are blocked.`;
          } else {
            redirectMsg = `Remote panel redirected (HTTP ${statusRes.status}). Verify the canonical panel URL.`;
          }
        } catch {
          redirectMsg = `Remote panel returned an invalid HTTP ${statusRes.status} redirect.`;
        }
      }
      return makeProbeError(baseUrl, "redirect", redirectMsg);
    }
    if (
      statusRes.status >= 200 &&
      statusRes.status < 300 &&
      statusRes.data &&
      typeof statusRes.data === "object" &&
      typeof statusRes.data.initialized === "boolean"
    ) {
      return {
        ok: true,
        url: baseUrl,
        version: statusRes.data.version || null,
        initialized: statusRes.data.initialized,
        deploymentProfile: statusRes.data.deployment_profile || "vps",
        authMode: statusRes.data.auth_mode || "jwt",
        passwordConfigured: Boolean(statusRes.data.password_configured),
        errorKind: null,
        error: null,
      };
    }

    if (Date.now() >= deadline) {
      return makeProbeError(baseUrl, "timeout", `Timed out waiting for ${baseUrl} to respond.`);
    }

    const healthRes = await httpGetJson(`${baseUrl}/health`, {
      timeoutMs: remainingMs(),
      maxBytes,
      signal,
    });
    if (healthRes.status >= 300 && healthRes.status < 400) {
      return makeProbeError(
        baseUrl,
        "redirect",
        `Remote panel returned an unexpected HTTP ${healthRes.status} redirect on /health.`,
      );
    }
    if (
      healthRes.status >= 200 &&
      healthRes.status < 300 &&
      healthRes.data &&
      typeof healthRes.data === "object" &&
      healthRes.data.status === "ok"
    ) {
      return {
        ok: true,
        url: baseUrl,
        version: healthRes.data.version || null,
        initialized: null,
        deploymentProfile: healthRes.data.deployment_profile || "vps",
        authMode: null,
        passwordConfigured: null,
        errorKind: null,
        error: null,
      };
    }
    return makeProbeError(
      baseUrl,
      "unsupported",
      `Endpoint at ${baseUrl} did not respond as a compatible ONX Manager panel (HTTP ${statusRes.status || healthRes.status || "error"}).`,
    );
  } catch (err) {
    const classified = classifyProbeError(err, baseUrl);
    return makeProbeError(baseUrl, classified.errorKind, classified.error);
  }
}

class LocalBackendManager {
  constructor(options = {}) {
    this._resolveInstallDir = () => resolveInstallDir(
      options.installDir, process.env, process.cwd(), process.execPath, undefined, options.packaged,
    );
    this.installDir = this._resolveInstallDir();
    this.preferredPort = Number(options.preferredPort || process.env.ONX_BACKEND_PORT || 8000);
    this.healthTimeoutMs = Number(options.healthTimeoutMs || 35000);
    this.child = null;
    this.port = null;
    this.status = "stopped";
    this.lastError = null;
    this.logs = [];
    this.onStatusChange = typeof options.onStatusChange === "function" ? options.onStatusChange : () => {};
    this._startingPromise = null;
    this._stoppingPromise = null;
    this._stopGeneration = 0;
  }

  ownsOrigin(origin) {
    return Boolean(this.status === "running" && isLive(this.child) && this.port &&
      new URL(this.getSnapshot().url).origin === origin);
  }

  hasLocalInstallation() {
    if (!this.child && !this._startingPromise) this.installDir = this._resolveInstallDir();
    return hasLocalInstallation(this.installDir);
  }

  _appendLog(line) {
    if (!line) return;
    for (const part of String(line).split(/\r?\n/)) {
      if (!part) continue;
      this.logs.push(safeDiagnostic(part));
      if (this.logs.length > MAX_LOG_LINES) {
        this.logs.shift();
      }
    }
  }

  _setStatus(status, error = null) {
    this.status = status;
    this.lastError = error ? safeDiagnostic(error) : null;
    this.onStatusChange(this.getSnapshot());
  }

  getSnapshot() {
    const host = this.probeHost || "127.0.0.1";
    return {
      status: this.status,
      port: this.port,
      url: this.port ? `http://${formatUrlHost(host)}:${this.port}` : null,
      installDir: this.installDir,
      error: this.lastError,
    };
  }

  getLogs() {
    return [...this.logs];
  }

  async _reconcileDatabase(pyBin, backendDir, env) {
    const reconcilerEnv = {
      ...env,
      PYTHONPATH: env.PYTHONPATH ? `${backendDir}${path.delimiter}${env.PYTHONPATH}` : backendDir,
    };

    const { code, stdout, stderr } = await new Promise((resolve, reject) => {
      if (this._aborted) {
        reject(new Error("Local Panel startup was cancelled."));
        return;
      }
      const child = spawn(pyBin, ["-m", "app.core.persistence.reconciler", "--json"], {
        cwd: backendDir,
        env: reconcilerEnv,
        windowsHide: true,
        stdio: ["ignore", "pipe", "pipe"],
      });
      this._reconcilerChild = child;

      const outChunks = [];
      const errChunks = [];
      let timedOut = false;

      const timer = setTimeout(() => {
        timedOut = true;
        try {
          child.kill("SIGKILL");
        } catch {
          // Ignore
        }
      }, 60000);
      timer.unref();

      child.stdout.on("data", (chunk) => outChunks.push(chunk));
      child.stderr.on("data", (chunk) => errChunks.push(chunk));
      child.once("error", (err) => {
        if (this._reconcilerChild === child) this._reconcilerChild = null;
        clearTimeout(timer);
        reject(err);
      });
      child.once("exit", (exitCode, signal) => {
        if (this._reconcilerChild === child) this._reconcilerChild = null;
        clearTimeout(timer);
        const stdoutText = Buffer.concat(outChunks).toString("utf8");
        const stderrText = Buffer.concat(errChunks).toString("utf8");
        if (this._aborted) {
          resolve({ code: 0, stdout: stdoutText, stderr: stderrText, cancelled: true });
          return;
        }
        if (timedOut) {
          reject(new Error("Database schema reconciliation timed out after 60s."));
          return;
        }
        resolve({
          code: exitCode ?? (signal ? 1 : 1),
          stdout: stdoutText,
          stderr: stderrText,
          cancelled: false,
        });
      });
    });

    if (this._aborted) {
      return null;
    }

    if (stderr && stderr.trim()) {
      this._appendLog(stderr);
    }

    let parsed = null;
    const lines = stdout
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter(Boolean);
    for (let i = lines.length - 1; i >= 0; i--) {
      if (lines[i].startsWith("{") && lines[i].endsWith("}")) {
        try {
          parsed = JSON.parse(lines[i]);
          break;
        } catch {
          // Try preceding line
        }
      }
    }

    const okStatuses = new Set(["READY", "RECONCILED"]);
    if (code === 0 && (!parsed || okStatuses.has(parsed.status))) {
      if (parsed && parsed.message) {
        this._appendLog(`[Database] ${parsed.status}: ${parsed.message}`);
      } else {
        this._appendLog("[Database] Schema check passed.");
      }
      return parsed;
    }

    const detail =
      (parsed && (parsed.message || parsed.error_detail || parsed.status)) ||
      stderr.trim() ||
      stdout.trim() ||
      `reconciler exited with code ${code}`;
    const msg = `Database schema reconciliation failed: ${safeDiagnostic(detail)}`;
    this._appendLog(msg);
    throw new Error(msg);
  }

  async _waitForHealthy(port, probeHost, nonce) {
    const deadline = Date.now() + this.healthTimeoutMs;
    const url = `http://${formatUrlHost(probeHost)}:${port}/health`;
    while (Date.now() < deadline) {
      if (this._aborted) {
        throw new Error("Local Panel startup was cancelled.");
      }
      if (!isLive(this.child)) {
        throw new Error(`Local Panel exited early (code ${this.child ? this.child.exitCode : "unknown"}).`);
      }
      try {
        const challenge = randomBytes(32).toString("hex");
        const res = await httpGetJson(`${url}?challenge=${challenge}`, 1500);
        const proof = res.headers["x-onx-health-proof"];
        if (res.status === 200 && res.data?.status === "ok" && /^[a-f0-9]{64}$/.test(proof) &&
            timingSafeEqual(Buffer.from(proof, "hex"), createHmac("sha256", nonce).update(challenge).digest())) {
          return true;
        }
      } catch {
        // Not listening yet
      }
      await new Promise((r) => setTimeout(r, 350));
    }
    throw new Error(`Local Panel failed health check within ${this.healthTimeoutMs}ms.`);
  }

  async start() {
    if (this._stoppingPromise) {
      const generation = this._stopGeneration;
      await this._stoppingPromise;
      if (generation !== this._stopGeneration) return this.getSnapshot();
    }
    if (this.status === "running" && isLive(this.child) && this.port) {
      return this.getSnapshot();
    }
    if (this._startingPromise) return this._finishStart();

    this._aborted = false;
    this._startingPromise = Promise.resolve().then(() => {
      if (this._aborted) return this.getSnapshot();
      return this._startInternal();
    }).catch(async (err) => {
      if (!this._aborted) {
        await this._terminate(this.child);
        this.port = null;
        if (!this._aborted) {
          this._setStatus("error", err.message);
          throw err;
        }
      }
      return this.getSnapshot();
    }).finally(() => {
      this._startingPromise = null;
    });
    return this._finishStart();
  }

  async _finishStart() {
    const snapshot = await this._startingPromise;
    if (!this._stoppingPromise) return snapshot;
    await this._stoppingPromise;
    return this.getSnapshot();
  }

  async _startInternal() {
    this.installDir = this._resolveInstallDir();
    if (!this.installDir) throw new Error("Untrusted Local Panel installation directory.");
    const pyBin = findVenvPython(this.installDir);
    if (!pyBin) {
      const msg = `Python 3.12 virtualenv not found in ${path.join(this.installDir, "backend", ".venv")}. Run install.sh / install.ps1 to enable Local Mode, or connect to a Remote Server / VPS.`;
      throw new Error(msg);
    }

    this._setStatus("starting", null);
    this.logs = [];

    const backendDir = path.join(this.installDir, "backend");
    const staticDir = path.join(this.installDir, "frontend", "dist");
    const envBindHost = process.env.ONX_PANEL_BIND_HOST || process.env.MCS_PANEL_BIND_HOST;
    const configuredBindHost = _readConfiguredBindHost(backendDir);
    const bindHost = (envBindHost || configuredBindHost || "127.0.0.1").replace(/^\[(.+)\]$/, "$1");
    this.probeHost = bindHost === "::" ? "::1" : bindHost === "0.0.0.0" ? "127.0.0.1" : bindHost;
    const env = {
      ...process.env,
      PYTHONUNBUFFERED: "1",
      ONX_DEPLOYMENT_PROFILE: "local",
      ONX_PANEL_BIND_HOST: bindHost,
      ONX_STATIC_DIR: fs.existsSync(path.join(staticDir, "index.html")) ? staticDir : "off",
    };

    const reconcilerScript = path.join(backendDir, "app", "core", "persistence", "reconciler.py");
    delete env.ONX_LAUNCH_NONCE;
    if (fs.existsSync(reconcilerScript)) {
      await this._reconcileDatabase(pyBin, backendDir, env);
    }
    if (this._aborted) return this.getSnapshot();
    const port = await findAvailablePort(this.preferredPort, 50, bindHost);
    if (this._aborted) return this.getSnapshot();
    this.port = port;
    const nonce = randomBytes(32).toString("hex");
    const spawnOpts = {
      cwd: backendDir,
      env: { ...env, ONX_PANEL_BIND_PORT: String(port), ONX_LAUNCH_NONCE: nonce },
      windowsHide: true,
      stdio: ["ignore", "pipe", "pipe"],
    };
    if (process.platform !== "win32") {
      // Run backend as its own process group leader so stop() can clean up child tunnels cleanly.
      spawnOpts.detached = true;
    }

    const child = spawn(
      pyBin,
      [
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        bindHost,
        "--port",
        String(port),
        "--workers",
        "1",
        "--loop",
        "asyncio",
      ],
      spawnOpts,
    );
    this.child = child;
    let spawnError;
    child.once("error", (err) => {
      if (this.child !== child) return;
      spawnError = err;
      if (!child.pid) {
        this.child = null;
        this.port = null;
      }
    });

    // Redact complete lines, never arbitrary pipe chunks split inside a credential.
    for (const stream of [child.stdout, child.stderr]) {
      const lines = require("node:readline").createInterface({ input: stream, crlfDelay: Infinity });
      lines.on("line", (line) => this._appendLog(line.replaceAll(nonce, "[redacted]")));
    }
    child.once("exit", (code, signal) => {
      if (this.child === child) {
        if (process.platform !== "win32" && child.pid) {
          // A tunnel may outlive its detached group leader, even after SIGTERM.
          try {
            process.kill(-child.pid, "SIGKILL");
          } catch (err) {
            if (err.code !== "ESRCH") this._appendLog(err.message);
          }
        }
        this.child = null;
        this.port = null;
        if (this.status === "running") {
          const crashed = !this._aborted && (code !== 0 || Boolean(signal));
          if (crashed) {
            const reason = signal ? `signal ${signal}` : `code ${code}`;
            const msg = `Local Panel exited unexpectedly (${reason})`;
            this._appendLog(`[Desktop] ${msg}`);
            this._setStatus("error", msg);
          } else {
            this._setStatus("stopped", null);
          }
        }
      }
    });

    try {
      await this._waitForHealthy(port, this.probeHost, nonce);
    } catch (err) {
      throw spawnError || err;
    }
    if (this._aborted) return this.getSnapshot();
    if (this.child !== child || !isLive(child)) throw new Error("Local Panel exited during startup.");
    this._setStatus("running");
    return this.getSnapshot();
  }

  stop() {
    this._stopGeneration++;
    if (this._stoppingPromise) return this._stoppingPromise;
    this._aborted = true;
    const starting = this._startingPromise;
    this._stoppingPromise = Promise.resolve().then(async () => {
      await Promise.all([
        this._terminate(this._reconcilerChild, false),
        this._terminate(this.child),
        starting?.catch(() => {}),
      ]);
      this.child = null;
      this.port = null;
      this._setStatus("stopped");
    }).finally(() => {
      this._stoppingPromise = null;
    });
    this._setStatus("stopping");
    return this._stoppingPromise;
  }

  async _terminate(proc, detached = true) {
    if (!isLive(proc)) return;
    await new Promise((resolve) => {
      let settled = false;
      let timer = null;
      const finish = () => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        resolve();
      };
      proc.once("exit", finish);
      proc.once("close", finish);

      const signalUnixTree = (sig) => {
        if (detached && proc.pid) {
          try {
            process.kill(-proc.pid, sig);
            return true;
          } catch {
            // Fall through to direct child signal if not group leader
          }
        }
        try {
          proc.kill(sig);
          return true;
        } catch {
          return false;
        }
      };

      if (process.platform === "win32") {
        try {
          execFileSync("taskkill", ["/PID", String(proc.pid), "/T", "/F"], {
            windowsHide: true,
            stdio: "ignore",
          });
        } catch {
          try {
            proc.kill("SIGKILL");
          } catch {
            // Already exited
          }
        }
      } else if (!signalUnixTree("SIGTERM")) {
        finish();
        return;
      }

      // Exceed backend's 10s graceful shutdown window before escalating to SIGKILL
      timer = setTimeout(() => {
        if (isLive(proc)) {
          if (process.platform === "win32") {
            try {
              proc.kill("SIGKILL");
            } catch {
              // Ignore
            }
          } else {
            signalUnixTree("SIGKILL");
          }
        }
      }, 12000);
      timer.unref();
    });
  }

  async restart() {
    this.stop();
    return this.start();
  }
}

module.exports = {
  LocalBackendManager,
  MAX_PROBE_RESPONSE_BYTES,
  classifyProbeError,
  findAvailablePort,
  findVenvPython,
  hasLocalInstallation,
  httpGetJson,
  isPortFree,
  probePanelEndpoint,
  resolveInstallDir,
};
