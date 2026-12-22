import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import { createRequire } from "node:module";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const {
  LocalBackendManager,
  classifyProbeError,
  findAvailablePort,
  hasLocalInstallation,
  probePanelEndpoint,
  resolveInstallDir,
} = require("../backendManager");

test("resolveInstallDir finds repository checkout root automatically", () => {
  const dir = resolveInstallDir();
  assert.equal(path.basename(dir), "onx-manager");
});

test("resolveInstallDir honors ONX_INSTALL_DIR and APPIMAGE ancestor paths", () => {
  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
  const appImagePath = path.join(repoRoot, "desktop", "dist", "ONX-Manager-0.1.0-x86_64.AppImage");
  assert.equal(
    resolveInstallDir(null, { APPIMAGE: appImagePath }, "/tmp", "/tmp/mount/app"),
    repoRoot,
  );

  const customDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-install-"));
  try {
    fs.mkdirSync(path.join(customDir, "backend"), { recursive: true });
    fs.writeFileSync(path.join(customDir, "backend", "pyproject.toml"), "[project]\nname='onx'\n");
    const pyPath =
      process.platform === "win32"
        ? path.join(customDir, "backend", ".venv", "Scripts", "python.exe")
        : path.join(customDir, "backend", ".venv", "bin", "python");
    fs.mkdirSync(path.dirname(pyPath), { recursive: true });
    fs.writeFileSync(pyPath, "");
    assert.equal(
      resolveInstallDir(null, { ONX_INSTALL_DIR: customDir }, "/tmp", "/tmp/mount/app"),
      path.resolve(customDir),
    );
  } finally {
    fs.rmSync(customDir, { recursive: true, force: true });
  }
});

test("resolveInstallDir prefers candidate with backend/.venv over earlier pyproject.toml-only candidate", () => {
  const incompleteDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-incomplete-"));
  const completeDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-complete-"));
  try {
    // Earlier candidate: has backend/pyproject.toml only (no .venv)
    fs.mkdirSync(path.join(incompleteDir, "backend"), { recursive: true });
    fs.writeFileSync(path.join(incompleteDir, "backend", "pyproject.toml"), "[project]\nname='onx'\n");

    // Later candidate: has both backend/pyproject.toml AND platform virtualenv python
    fs.mkdirSync(path.join(completeDir, "backend"), { recursive: true });
    fs.writeFileSync(path.join(completeDir, "backend", "pyproject.toml"), "[project]\nname='onx'\n");
    const pyPath =
      process.platform === "win32"
        ? path.join(completeDir, "backend", ".venv", "Scripts", "python.exe")
        : path.join(completeDir, "backend", ".venv", "bin", "python");
    fs.mkdirSync(path.dirname(pyPath), { recursive: true });
    fs.writeFileSync(pyPath, "");

    // First pass picks completeDir even though incompleteDir appears earlier (ONX_INSTALL_DIR / moduleRoot)
    assert.equal(
      resolveInstallDir(
        null,
        { ONX_INSTALL_DIR: incompleteDir },
        completeDir,
        "/tmp/mount/app",
        incompleteDir,
      ),
      path.resolve(completeDir),
    );

    // Second pass falls back to incompleteDir when no candidate has .venv
    fs.rmSync(pyPath, { force: true });
    assert.equal(
      resolveInstallDir(
        null,
        { ONX_INSTALL_DIR: incompleteDir },
        completeDir,
        "/tmp/mount/app",
        incompleteDir,
      ),
      path.resolve(incompleteDir),
    );
  } finally {
    fs.rmSync(incompleteDir, { recursive: true, force: true });
    fs.rmSync(completeDir, { recursive: true, force: true });
  }
});

test("resolveInstallDir falls back to standardDir instead of packaged resources when no backend exists", () => {
  const fakePackagedResources = path.join(os.tmpdir(), ".mount_ONX-Manager-test", "resources");
  const fakeEnv =
    process.platform === "win32"
      ? { LOCALAPPDATA: path.join(os.tmpdir(), "onx-fake-localappdata") }
      : {};
  const expectedStandard =
    process.platform === "win32"
      ? path.resolve(path.join(fakeEnv.LOCALAPPDATA, "onx-manager"))
      : path.resolve(path.join(os.homedir(), ".local", "share", "onx-manager"));

  const resolved = resolveInstallDir(
    null,
    fakeEnv,
    os.tmpdir(),
    path.join(fakePackagedResources, "onx-manager"),
    fakePackagedResources,
  );
  assert.notEqual(resolved, path.resolve(fakePackagedResources));
  // If the test host itself happens to have ~/.local/share/onx-manager or /opt/onx-manager installed,
  // resolveInstallDir legitimately returns that real install; otherwise it falls back to standardDir.
  const validTargets = new Set([expectedStandard, "/opt/onx-manager"]);
  assert.ok(validTargets.has(resolved), `unexpected fallback dir: ${resolved}`);
});

test("hasLocalInstallation verifies both backend/pyproject.toml and virtualenv python", () => {
  const emptyDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-empty-"));
  try {
    assert.equal(hasLocalInstallation(emptyDir), false);
    const mgr = new LocalBackendManager({ installDir: emptyDir });
    assert.equal(mgr.hasLocalInstallation(), false);

    // pyproject.toml alone without .venv is still not a complete local installation
    fs.mkdirSync(path.join(emptyDir, "backend"), { recursive: true });
    fs.writeFileSync(path.join(emptyDir, "backend", "pyproject.toml"), "[project]\nname='onx'\n");
    assert.equal(hasLocalInstallation(emptyDir), false);

    // Adding the platform venv python completes detection
    const pyPath =
      process.platform === "win32"
        ? path.join(emptyDir, "backend", ".venv", "Scripts", "python.exe")
        : path.join(emptyDir, "backend", ".venv", "bin", "python");
    fs.mkdirSync(path.dirname(pyPath), { recursive: true });
    fs.writeFileSync(pyPath, "");
    assert.equal(hasLocalInstallation(emptyDir), true);
    assert.equal(mgr.hasLocalInstallation(), true);
  } finally {
    fs.rmSync(emptyDir, { recursive: true, force: true });
  }
});

test("findAvailablePort skips busy loopback port", async () => {
  const blocker = net.createServer();
  await new Promise((resolve) => blocker.listen(0, "127.0.0.1", resolve));
  const busyPort = blocker.address().port;
  try {
    const picked = await findAvailablePort(busyPort, 10);
    assert.notEqual(picked, busyPort);
    assert.ok(picked > busyPort);
  } finally {
    await new Promise((resolve) => blocker.close(resolve));
  }
});

test("probePanelEndpoint validates live ONX status and reports offline errors", async () => {
  const server = http.createServer((req, res) => {
    if (req.url === "/api/v1/setup/status") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          initialized: true,
          access_mode: "LOCAL",
          user_count: 1,
          version: "0.1.0",
          deployment_profile: "local",
          password_configured: false,
          auth_mode: "local_zero_login",
        }),
      );
      return;
    }
    res.writeHead(404);
    res.end();
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();

  try {
    const okResult = await probePanelEndpoint(`http://127.0.0.1:${port}`);
    assert.equal(okResult.ok, true);
    assert.equal(okResult.version, "0.1.0");
    assert.equal(okResult.deploymentProfile, "local");
    assert.equal(okResult.initialized, true);
    assert.equal(okResult.authMode, "local_zero_login");
    assert.equal(okResult.passwordConfigured, false);

    const failResult = await probePanelEndpoint("http://127.0.0.1:1");
    assert.equal(failResult.ok, false);
    assert.ok(failResult.error);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test("probePanelEndpoint enforces overall wall-clock timeout, response byte cap, cross-origin redirect block, and TLS error classification", async () => {
  const server = http.createServer((req, res) => {
    if (req.url === "/api/v1/setup/status" && req.headers.host) {
      // Controlled per test via server behavior switch below
      server._handler(req, res);
      return;
    }
    res.writeHead(404);
    res.end();
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;

  try {
    // 1. Cross-origin redirect must be rejected
    server._handler = (_req, res) => {
      res.writeHead(302, { Location: "https://evil.example.com/phish" });
      res.end();
    };
    const redirectRes = await probePanelEndpoint(baseUrl, { timeoutMs: 2000 });
    assert.equal(redirectRes.ok, false);
    assert.equal(redirectRes.errorKind, "redirect");
    assert.match(redirectRes.error, /Cross-origin redirects are blocked/i);

    // 2. Oversized response must be rejected immediately
    server._handler = (_req, res) => {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end("x".repeat(4096));
    };
    const bigRes = await probePanelEndpoint(baseUrl, { timeoutMs: 2000, maxBytes: 1024 });
    assert.equal(bigRes.ok, false);
    assert.equal(bigRes.errorKind, "unsupported");
    assert.match(bigRes.error, /large response/i);

    // 3. Slow trickling response must hit overall wall-clock timeout
    const activeTimers = [];
    server._handler = (_req, res) => {
      res.writeHead(200, { "Content-Type": "application/json" });
      const iv = setInterval(() => {
        if (!res.destroyed) res.write(" ");
      }, 40);
      activeTimers.push(iv);
      res.on("close", () => clearInterval(iv));
    };
    const start = Date.now();
    const timeoutRes = await probePanelEndpoint(baseUrl, { timeoutMs: 250 });
    const elapsed = Date.now() - start;
    for (const iv of activeTimers) clearInterval(iv);
    assert.equal(timeoutRes.ok, false);
    assert.equal(timeoutRes.errorKind, "timeout");
    assert.ok(elapsed < 1500, `expected bounded wall-clock timeout, got ${elapsed}ms`);

    // 4. AbortSignal cancels probe cleanly
    const ac = new AbortController();
    ac.abort();
    const abortRes = await probePanelEndpoint(baseUrl, { timeoutMs: 2000, signal: ac.signal });
    assert.equal(abortRes.ok, false);
    assert.equal(abortRes.errorKind, "cancelled");

    // 5. TLS certificate error classification gives actionable trust message without bypass
    const tlsErr = Object.assign(new Error("self-signed certificate"), {
      code: "DEPTH_ZERO_SELF_SIGNED_CERT",
    });
    const classified = classifyProbeError(tlsErr, "https://vps.example.com");
    assert.equal(classified.errorKind, "tls");
    assert.match(classified.error, /TLS certificate verification failed/i);
    assert.match(classified.error, /does not bypass TLS/i);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test("launcher diagnostics redact credentials in both logs and status", () => {
  const mgr = new LocalBackendManager();
  mgr._appendLog("Ready\nAuthorization: Bearer fixture-value\nhttps://example.org/?key=fixture-value");
  mgr._setStatus("error", "https://user:fixture-value@example.org/");
  assert.equal(mgr.getLogs()[0], "Ready");
  assert.doesNotMatch(JSON.stringify([mgr.getLogs(), mgr.getSnapshot()]), /fixture-value/);
});

test("LocalBackendManager fails cleanly when virtualenv is missing", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-no-venv-"));
  try {
    const mgr = new LocalBackendManager({ installDir: dir });
    await assert.rejects(() => mgr.start(), /virtualenv not found/i);
    assert.equal(mgr.getSnapshot().status, "error");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

function createFakeInstallDir({ reconcileExit = 0, reconcileJson = null, holdPortDuringReconcile = null } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-desktop-mgr-"));
  const backendDir = path.join(dir, "backend");
  const venvBinDir = path.join(backendDir, ".venv", "bin");
  const reconcilerDir = path.join(backendDir, "app", "core", "persistence");
  fs.mkdirSync(venvBinDir, { recursive: true });
  fs.mkdirSync(reconcilerDir, { recursive: true });
  fs.writeFileSync(path.join(backendDir, "pyproject.toml"), "[project]\nname='onx-manager'\n");
  fs.writeFileSync(path.join(reconcilerDir, "reconciler.py"), "# stub\n");

  const orderLog = path.join(dir, "invocations.log");
  const argsLog = path.join(dir, "uvicorn_args.json");
  const reconcileReadyLog = path.join(dir, "reconcile-ready.log");
  const reconcileReleaseLog = path.join(dir, "reconcile-release.log");
  const fakeScript = path.join(dir, "fake_python.mjs");
  const payloadJson = JSON.stringify(
    reconcileJson || {
      status: "RECONCILED",
      action_taken: "UPGRADE",
      target_revision: "b1e2100000034",
      message: "Database successfully upgraded to head revision 'b1e2100000034'.",
    },
  );

  fs.writeFileSync(
    fakeScript,
    `import fs from "node:fs";
import http from "node:http";
import { createHmac } from "node:crypto";

const args = process.argv.slice(2);
const orderLog = ${JSON.stringify(orderLog)};
const argsLog = ${JSON.stringify(argsLog)};
const holdPort = ${JSON.stringify(holdPortDuringReconcile)};
const reconcileReadyLog = ${JSON.stringify(reconcileReadyLog)};
const reconcileReleaseLog = ${JSON.stringify(reconcileReleaseLog)};
if (args[0] === "-m" && args[1] === "app.core.persistence.reconciler") {
  if (process.env.ONX_LAUNCH_NONCE) process.exit(21);
  fs.appendFileSync(orderLog, "reconciler\\n");
  if (holdPort) {
    await new Promise((resolve, reject) => {
      const holder = http.createServer();
      holder.once("error", reject);
      holder.listen(holdPort, "127.0.0.1", () => {
        fs.writeFileSync(reconcileReadyLog, "ready");
        const iv = setInterval(() => {
          if (fs.existsSync(reconcileReleaseLog)) { clearInterval(iv); holder.close(() => resolve()); }
        }, 25);
        setTimeout(() => { clearInterval(iv); holder.close(() => resolve()); }, 10000);
      });
    });
  }
  process.stdout.write("Alembic target DB: stub\\n");
  process.stdout.write(${JSON.stringify(payloadJson)} + "\\n");
  process.exit(${Number(reconcileExit)});
}
if (args[0] === "-m" && args[1] === "uvicorn") {
  const nonce = process.env.ONX_LAUNCH_NONCE;
  if (!nonce || args.some(arg => arg.includes(nonce))) process.exit(22);
  fs.appendFileSync(orderLog, "uvicorn\\n");
  fs.writeFileSync(argsLog, JSON.stringify(args));
  const portIdx = args.indexOf("--port");
  const hostIdx = args.indexOf("--host");
  const port = Number(portIdx >= 0 ? args[portIdx + 1] : 8000);
  const host = hostIdx >= 0 ? args[hostIdx + 1] : "127.0.0.1";
  const server = http.createServer((req, res) => {
    const probe = new URL(req.url, "http://localhost");
    const challenge = probe.searchParams.get("challenge");
    if (probe.pathname === "/health" && /^[a-f0-9]{64}$/.test(challenge)) {
      const proof = createHmac("sha256", nonce).update(challenge).digest("hex");
      res.writeHead(200, { "Content-Type": "application/json", "X-ONX-Health-Proof": proof });
      res.end(JSON.stringify({ status: "ok" }));
      return;
    }
    res.writeHead(404);
    res.end();
  });
  server.listen(port, host);
  process.on("SIGTERM", () => server.close(() => process.exit(0)));
}
`,
  );

  const wrapperPath = path.join(venvBinDir, "python");
  fs.writeFileSync(
    wrapperPath,
    `#!/bin/sh\nulimit -c 0 2>/dev/null || true\nexec ${JSON.stringify(process.execPath)} ${JSON.stringify(fakeScript)} "$@"\n`,
  );
  fs.chmodSync(wrapperPath, 0o755);

  return { dir, orderLog, argsLog, reconcileReadyLog, reconcileReleaseLog };
}

test(
  "LocalBackendManager runs database reconciler before starting uvicorn with --loop asyncio",
  { skip: process.platform === "win32" },
  async () => {
    const { dir, orderLog, argsLog } = createFakeInstallDir();
    const mgr = new LocalBackendManager({ installDir: dir, preferredPort: 48120 });
    try {
      const snap = await mgr.start();
      assert.equal(snap.status, "running");
      const invocations = fs.readFileSync(orderLog, "utf8").trim().split(/\r?\n/);
      assert.deepEqual(invocations, ["reconciler", "uvicorn"]);
      const uvicornArgs = JSON.parse(fs.readFileSync(argsLog, "utf8"));
      const loopIdx = uvicornArgs.indexOf("--loop");
      assert.ok(loopIdx >= 0, "expected --loop flag in uvicorn args");
      assert.equal(uvicornArgs[loopIdx + 1], "asyncio");
      assert.ok(mgr.getLogs().some((line) => line.includes("RECONCILED")));
    } finally {
      await mgr.stop();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "LocalBackendManager marks unexpected signal crash (SIGABRT) as error with non-null message",
  { skip: process.platform === "win32" },
  async () => {
    const { dir } = createFakeInstallDir();
    const transitions = [];
    let resolveCrash;
    const crashedPromise = new Promise((resolve) => {
      resolveCrash = resolve;
    });
    const mgr = new LocalBackendManager({
      installDir: dir,
      preferredPort: 48160,
      onStatusChange: (snap) => {
        transitions.push(snap);
        if (snap.status === "error") {
          resolveCrash(snap);
        }
      },
    });
    try {
      const snap = await mgr.start();
      assert.equal(snap.status, "running");
      const childPid = mgr.child.pid;
      assert.ok(childPid > 0);

      process.kill(childPid, "SIGABRT");
      let watchdog = null;
      let crashSnap;
      try {
        crashSnap = await Promise.race([
          crashedPromise,
          new Promise((_, reject) => {
            watchdog = setTimeout(
              () => reject(new Error("Timed out waiting for crash status")),
              5000,
            );
          }),
        ]);
      } finally {
        if (watchdog) clearTimeout(watchdog);
      }
      assert.equal(crashSnap.status, "error");
      assert.ok(crashSnap.error && crashSnap.error.includes("SIGABRT"), `got: ${crashSnap.error}`);
      assert.ok(mgr.getLogs().some((line) => line.includes("SIGABRT")));
    } finally {
      await mgr.stop();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "LocalBackendManager aborts startup when database reconciliation fails",
  { skip: process.platform === "win32" },
  async () => {
    const { dir, orderLog } = createFakeInstallDir({
      reconcileExit: 1,
      reconcileJson: {
        status: "BLOCKED_UNSAFE",
        message: "Unknown schema revision detected",
      },
    });
    const mgr = new LocalBackendManager({ installDir: dir, preferredPort: 48140 });
    try {
      await assert.rejects(
        () => mgr.start(),
        /Database schema reconciliation failed: Unknown schema revision detected/,
      );
      assert.equal(mgr.getSnapshot().status, "error");
      const invocations = fs.readFileSync(orderLog, "utf8").trim().split(/\r?\n/);
      assert.deepEqual(invocations, ["reconciler"]);
    } finally {
      await mgr.stop();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "LocalBackendManager classifies intentional stop() during database reconciliation as stopped",
  { skip: process.platform === "win32" },
  async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-desktop-reconcile-stop-"));
    const backendDir = path.join(dir, "backend");
    const venvBinDir = path.join(backendDir, ".venv", "bin");
    const reconcilerDir = path.join(backendDir, "app", "core", "persistence");
    fs.mkdirSync(venvBinDir, { recursive: true });
    fs.mkdirSync(reconcilerDir, { recursive: true });
    fs.writeFileSync(path.join(backendDir, "pyproject.toml"), "[project]\nname='onx-manager'\n");
    fs.writeFileSync(path.join(reconcilerDir, "reconciler.py"), "# stub\n");

    const orderLog = path.join(dir, "order.log");
    const fakeScript = path.join(dir, "slow_reconciler.mjs");
    fs.writeFileSync(
      fakeScript,
      `
import fs from "node:fs";
const args = process.argv.slice(2);
if (args.includes("app.core.persistence.reconciler")) {
  fs.appendFileSync(${JSON.stringify(orderLog)}, "reconciler\\n");
  process.on("SIGTERM", () => process.exit(143));
  setTimeout(() => process.exit(0), 15000);
} else {
  fs.appendFileSync(${JSON.stringify(orderLog)}, "uvicorn\\n");
  process.exit(0);
}
`,
    );
    const wrapperPath = path.join(venvBinDir, "python");
    fs.writeFileSync(
      wrapperPath,
      `#!/bin/sh\nexec ${JSON.stringify(process.execPath)} ${JSON.stringify(fakeScript)} "$@"\n`,
    );
    fs.chmodSync(wrapperPath, 0o755);

    const transitions = [];
    const mgr = new LocalBackendManager({
      installDir: dir,
      preferredPort: 48195,
      onStatusChange: (snap) => transitions.push(snap),
    });
    try {
      const startPromise = mgr.start();
      // Wait until the reconciler subprocess has actually started executing
      const waitDeadline = Date.now() + 3000;
      while ((!mgr._reconcilerChild || !fs.existsSync(orderLog)) && Date.now() < waitDeadline) {
        await new Promise((r) => setTimeout(r, 25));
      }
      assert.ok(mgr._reconcilerChild, "expected reconciler subprocess to be running");

      await mgr.stop();
      const snap = await startPromise;
      assert.equal(snap.status, "stopped");
      assert.equal(snap.error, null);
      assert.equal(mgr.getSnapshot().status, "stopped");
      assert.equal(mgr.getSnapshot().error, null);
      assert.ok(
        !transitions.some((t) => t.status === "error"),
        `unexpected error transition: ${JSON.stringify(transitions)}`,
      );
      const invocations = fs.readFileSync(orderLog, "utf8").trim().split(/\r?\n/);
      assert.deepEqual(invocations, ["reconciler"]);
    } finally {
      await mgr.stop();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "LocalBackendManager cancels in-flight startup cleanly on stop() without entering error state",
  { skip: process.platform === "win32" },
  async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-desktop-cancel-"));
    const backendDir = path.join(dir, "backend");
    const venvBinDir = path.join(backendDir, ".venv", "bin");
    fs.mkdirSync(venvBinDir, { recursive: true });
    fs.writeFileSync(path.join(backendDir, "pyproject.toml"), "[project]\nname='onx-manager'\n");

    // Fake python that sleeps without ever serving /health (simulates slow boot)
    const slowScript = path.join(dir, "slow_uvicorn.mjs");
    fs.writeFileSync(
      slowScript,
      `setInterval(() => {}, 1000);\nprocess.on("SIGTERM", () => process.exit(0));\n`,
    );
    const wrapperPath = path.join(venvBinDir, "python");
    fs.writeFileSync(
      wrapperPath,
      `#!/bin/sh\nexec ${JSON.stringify(process.execPath)} ${JSON.stringify(slowScript)} "$@"\n`,
    );
    fs.chmodSync(wrapperPath, 0o755);

    const mgr = new LocalBackendManager({
      installDir: dir,
      preferredPort: 48180,
      healthTimeoutMs: 15000,
    });
    try {
      const startPromise = mgr.start();
      await new Promise((r) => setTimeout(r, 250));
      assert.equal(mgr.status, "starting");

      await mgr.stop();
      const snap = await startPromise;
      assert.equal(snap.status, "stopped");
      assert.equal(snap.error, null);
      assert.equal(mgr.status, "stopped");
      assert.equal(mgr.lastError, null);
    } finally {
      await mgr.stop();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "LocalBackendManager start() twice reuses healthy running child (same pid/port, single spawn); explicit stop then reopen respawns once",
  { skip: process.platform === "win32" },
  async () => {
    const { dir, orderLog } = createFakeInstallDir();
    const mgr = new LocalBackendManager({ installDir: dir, preferredPort: 48210 });
    const invocations = () =>
      fs.readFileSync(orderLog, "utf8").trim().split(/\r?\n/).filter(Boolean);
    try {
      const snap1 = await mgr.start();
      assert.equal(snap1.status, "running");
      const pid1 = mgr.child.pid;
      const port1 = mgr.port;
      assert.ok(pid1 > 0);
      assert.equal(snap1.port, port1);

      // Healthy same-process reopen: second start() is a no-op reuse, no duplicate spawn.
      const snap2 = await mgr.start();
      assert.equal(snap2.status, "running");
      assert.equal(mgr.child.pid, pid1);
      assert.equal(mgr.port, port1);
      assert.equal(snap2.port, port1);
      assert.deepEqual(invocations(), ["reconciler", "uvicorn"]);

      // Explicit stop (what stopLocalPanel performs via backendManager.stop()).
      await mgr.stop();
      assert.equal(mgr.status, "stopped");
      assert.equal(mgr.child, null);
      assert.equal(mgr.port, null);

      const snap3 = await mgr.start();
      assert.equal(snap3.status, "running");
      assert.ok(mgr.child.pid > 0);
      const pid3 = mgr.child.pid;
      const port3 = mgr.port;
      const snap4 = await mgr.start();
      assert.equal(snap4.status, "running");
      assert.equal(mgr.child.pid, pid3);
      assert.equal(mgr.port, port3);
      assert.deepEqual(invocations(), ["reconciler", "uvicorn", "reconciler", "uvicorn"]);
    } finally {
      await mgr.stop();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);

function makeCompleteInstall(parent, name) {
  const dir = path.join(parent, name);
  const backendDir = path.join(dir, "backend");
  fs.mkdirSync(path.join(backendDir, ".venv", "bin"), { recursive: true });
  fs.writeFileSync(path.join(backendDir, "pyproject.toml"), "[project]\nname='onx'\n");
  fs.writeFileSync(path.join(backendDir, ".venv", "bin", "python"), "");
  return dir;
}

test(
  "resolveInstallDir packaged precedence puts standard then /opt before ancestors and rejects world-writable or foreign dirs",
  { skip: process.platform === "win32" },
  () => {
    const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), "onx-resolve-"));
    const origHomedir = os.homedir;
    const origStatSync = fs.statSync;
    const origExistsSync = fs.existsSync;
    try {
      const fakeHome = path.join(tempRoot, "home");
      fs.mkdirSync(fakeHome, { recursive: true });
      const standardDir = makeCompleteInstall(
        path.join(fakeHome, ".local", "share"),
        "onx-manager",
      );
      const moduleRoot = makeCompleteInstall(tempRoot, "module-root");
      const cwdDir = makeCompleteInstall(tempRoot, "cwd-root");
      os.homedir = () => fakeHome;

      // Packaged: defaults (standard, /opt) precede moduleRoot and cwd/exec ancestors.
      assert.equal(
        resolveInstallDir(null, {}, cwdDir, "/tmp/mount/app", moduleRoot, true),
        path.resolve(standardDir),
      );
      // Non-packaged: ancestors/moduleRoot precede the same defaults.
      assert.equal(
        resolveInstallDir(null, {}, cwdDir, "/tmp/mount/app", moduleRoot, false),
        path.resolve(moduleRoot),
      );

      // /opt/onx-manager (mocked stat/exists in isolation) precedes ancestors when packaged.
      const emptyHome = path.join(tempRoot, "empty-home");
      fs.mkdirSync(emptyHome, { recursive: true });
      os.homedir = () => emptyHome;
      fs.statSync = (target, ...args) => {
        if (String(target) === "/opt/onx-manager") {
          return { isDirectory: () => true, mode: 0o40755, uid: process.getuid() };
        }
        return origStatSync(target, ...args);
      };
      fs.existsSync = (target) =>
        String(target).startsWith("/opt/onx-manager") || origExistsSync(target);
      try {
        assert.equal(
          resolveInstallDir(null, {}, cwdDir, "/tmp/mount/app", moduleRoot, true),
          "/opt/onx-manager",
        );
      } finally {
        fs.statSync = origStatSync;
        fs.existsSync = origExistsSync;
      }

      // World-writable candidate is skipped in favour of the next trusted install.
      const worldDir = makeCompleteInstall(tempRoot, "world-root");
      fs.chmodSync(worldDir, 0o777);
      try {
        assert.equal(
          resolveInstallDir(
            null,
            { ONX_INSTALL_DIR: worldDir },
            "/tmp",
            "/tmp/mount/app",
            moduleRoot,
            false,
          ),
          path.resolve(moduleRoot),
        );
        assert.throws(
          () => resolveInstallDir(worldDir, {}, "/tmp", "/tmp/mount/app", moduleRoot, false),
          /Untrusted Local Panel installation directory/,
        );
      } finally {
        fs.chmodSync(worldDir, 0o755);
      }

      // Foreign-owned candidate (mocked stat uid) is skipped; an existing but
      // untrusted standard dir with no trusted install resolves to null.
      const foreignDir = makeCompleteInstall(tempRoot, "foreign-root");
      fs.statSync = (target, ...args) => {
        if (String(target) === foreignDir || String(target) === standardDir) {
          return { isDirectory: () => true, mode: 0o40755, uid: 999999 };
        }
        return origStatSync(target, ...args);
      };
      try {
        assert.equal(
          resolveInstallDir(
            null,
            { ONX_INSTALL_DIR: foreignDir },
            "/tmp",
            "/tmp/mount/app",
            moduleRoot,
            false,
          ),
          path.resolve(moduleRoot),
        );
        os.homedir = () => fakeHome;
        assert.equal(
          resolveInstallDir(null, {}, "/tmp/no-onx-cwd", "/tmp/mount/app", "/tmp/no-onx-module", false),
          null,
        );
      } finally {
        fs.statSync = origStatSync;
      }
    } finally {
      os.homedir = origHomedir;
      fs.statSync = origStatSync;
      fs.existsSync = origExistsSync;
      fs.rmSync(tempRoot, { recursive: true, force: true });
    }
  },
);

test("_waitForHealthy requires exact HMAC proof and rejects absent, malformed, wrong-proof, non-200, and wrong-body responses", async () => {
  const nonce = "synthetic-health-probe-nonce-value";
  let behavior = "absent";
  const handler = (req, res) => {
    const parsed = new URL(req.url, "http://127.0.0.1");
    const challenge = parsed.searchParams.get("challenge") || "";
    const proof = createHmac("sha256", nonce).update(challenge).digest("hex");
    if (behavior === "absent") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "ok" }));
    } else if (behavior === "malformed") {
      res.writeHead(200, { "Content-Type": "application/json", "X-ONX-Health-Proof": "not-hex" });
      res.end(JSON.stringify({ status: "ok" }));
    } else if (behavior === "malformed-short") {
      res.writeHead(200, { "Content-Type": "application/json", "X-ONX-Health-Proof": proof.slice(0, 63) });
      res.end(JSON.stringify({ status: "ok" }));
    } else if (behavior === "wrong") {
      res.writeHead(200, { "Content-Type": "application/json", "X-ONX-Health-Proof": "0".repeat(64) });
      res.end(JSON.stringify({ status: "ok" }));
    } else if (behavior === "non200") {
      res.writeHead(503, { "Content-Type": "application/json", "X-ONX-Health-Proof": proof });
      res.end(JSON.stringify({ status: "ok" }));
    } else if (behavior === "wrong-body") {
      res.writeHead(200, { "Content-Type": "application/json", "X-ONX-Health-Proof": proof });
      res.end(JSON.stringify({ status: "degraded" }));
    } else {
      res.writeHead(200, { "Content-Type": "application/json", "X-ONX-Health-Proof": proof });
      res.end(JSON.stringify({ status: "ok" }));
    }
  };
  const server = http.createServer(handler);
  const ipv6Server = http.createServer(handler);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  await new Promise((resolve) => ipv6Server.listen(0, "::1", resolve));
  const port = server.address().port;
  const ipv6Port = ipv6Server.address().port;
  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
  const mgr = new LocalBackendManager({ installDir: repoRoot });
  try {
    for (const variant of ["absent", "malformed", "malformed-short", "wrong", "non200", "wrong-body"]) {
      behavior = variant;
      mgr.healthTimeoutMs = 200;
      mgr.child = { exitCode: null, signalCode: null };
      await assert.rejects(
        () => mgr._waitForHealthy(port, "127.0.0.1", nonce),
        /failed health check/,
        variant,
      );
    }

    behavior = "ok";
    mgr.healthTimeoutMs = 3000;
    mgr.child = { exitCode: null, signalCode: null };
    assert.equal(await mgr._waitForHealthy(port, "127.0.0.1", nonce), true);

    // IPv6 probe hosts are bracketed in request and snapshot URLs.
    mgr.child = { exitCode: null, signalCode: null };
    assert.equal(await mgr._waitForHealthy(ipv6Port, "::1", nonce), true);
    mgr.probeHost = "::1";
    mgr.port = ipv6Port;
    assert.equal(mgr.getSnapshot().url, `http://[::1]:${ipv6Port}`);
    mgr.probeHost = "127.0.0.1";
    mgr.port = port;

    // Death by signal (exitCode still null) fails immediately, not by timeout.
    mgr.child = { exitCode: null, signalCode: "SIGTERM" };
    await assert.rejects(
      () => mgr._waitForHealthy(port, "127.0.0.1", nonce),
      /exited early/,
    );
  } finally {
    server.closeAllConnections?.();
    ipv6Server.closeAllConnections?.();
    await Promise.all([
      new Promise((resolve) => server.close(resolve)),
      new Promise((resolve) => ipv6Server.close(resolve)),
    ]);
  }
});

test(
  "LocalBackendManager allocates port only after reconciliation completes",
  { skip: process.platform === "win32" },
  async () => {
    const { dir, orderLog, reconcileReadyLog, reconcileReleaseLog } =
      createFakeInstallDir({ holdPortDuringReconcile: 48240 });
    const mgr = new LocalBackendManager({
      installDir: dir,
      preferredPort: 48240,
      healthTimeoutMs: 15000,
    });
    try {
      const startPromise = mgr.start();
      const deadline = Date.now() + 5000;
      while (!fs.existsSync(reconcileReadyLog) && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 25));
      }
      assert.ok(fs.existsSync(reconcileReadyLog), "reconciler should be holding the preferred port");
      assert.equal(mgr.port, null, "port must not be allocated during reconciliation");
      fs.writeFileSync(reconcileReleaseLog, "go");
      const snap = await startPromise;
      assert.equal(snap.status, "running");
      assert.equal(snap.port, 48240);
      assert.equal(mgr.port, 48240);
      assert.deepEqual(
        fs.readFileSync(orderLog, "utf8").trim().split(/\r?\n/).filter(Boolean),
        ["reconciler", "uvicorn"],
      );
    } finally {
      try {
        fs.writeFileSync(reconcileReleaseLog, "go");
      } catch {
        // Cleanup below is best-effort.
      }
      await mgr.stop();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "LocalBackendManager surfaces async spawn error as error status without hanging",
  { skip: process.platform === "win32" },
  async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-spawn-error-"));
    const backendDir = path.join(dir, "backend");
    const venvBinDir = path.join(backendDir, ".venv", "bin");
    fs.mkdirSync(venvBinDir, { recursive: true });
    fs.writeFileSync(path.join(backendDir, "pyproject.toml"), "[project]\nname='onx-manager'\n");
    const pythonPath = path.join(venvBinDir, "python");
    fs.writeFileSync(pythonPath, "#!/bin/sh\n");
    fs.chmodSync(pythonPath, 0o644);
    const mgr = new LocalBackendManager({
      installDir: dir,
      preferredPort: 48250,
      healthTimeoutMs: 5000,
    });
    try {
      await assert.rejects(() => mgr.start());
      assert.equal(mgr.getSnapshot().status, "error");
      assert.ok(mgr.getSnapshot().error, "spawn failure should record an error message");
    } finally {
      await mgr.stop();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "LocalBackendManager serializes concurrent stop/start/restart and final stop cancels queued restart",
  { skip: process.platform === "win32" },
  async () => {
    const { dir, orderLog } = createFakeInstallDir();
    const mgr = new LocalBackendManager({
      installDir: dir,
      preferredPort: 48260,
      healthTimeoutMs: 15000,
    });
    const invocations = () =>
      fs.readFileSync(orderLog, "utf8").trim().split(/\r?\n/).filter(Boolean);
    try {
      const first = await mgr.start();
      assert.equal(first.status, "running");
      const firstPid = mgr.child.pid;

      const stopPromise = mgr.stop();
      const startPromise = mgr.start();
      await stopPromise;
      const restarted = await startPromise;
      assert.equal(restarted.status, "running");
      assert.equal(mgr.status, "running");
      assert.notEqual(mgr.child.pid, firstPid);
      const secondPid = mgr.child.pid;

      const restartA = mgr.restart();
      const restartB = mgr.restart();
      const [snapshotA, snapshotB] = await Promise.all([restartA, restartB]);
      assert.equal(snapshotA.status, "stopped");
      assert.equal(snapshotB.status, "running");
      assert.equal(mgr.status, "running");
      assert.notEqual(mgr.child.pid, secondPid);
      assert.deepEqual(invocations(), [
        "reconciler", "uvicorn",
        "reconciler", "uvicorn",
        "reconciler", "uvicorn",
      ]);

      const queuedRestart = mgr.restart();
      const finalStop = mgr.stop();
      const [queuedSnapshot] = await Promise.all([queuedRestart, finalStop]);
      assert.equal(queuedSnapshot.status, "stopped");
      assert.equal(mgr.status, "stopped");
      assert.equal(mgr.child, null);
      assert.equal(mgr.port, null);
      assert.deepEqual(invocations(), [
        "reconciler", "uvicorn",
        "reconciler", "uvicorn",
        "reconciler", "uvicorn",
      ]);
    } finally {
      await mgr.stop();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "resolveInstallDir discovers install and venv python through a real NTFS junction at LOCALAPPDATA\\onx-manager",
  { skip: process.platform !== "win32" },
  () => {
    const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), "onx-ntfs-junction-"));
    const targetInstall = path.join(tempRoot, "real-install");
    const fakeLocalAppData = path.join(tempRoot, "localappdata");
    const junctionDir = path.join(fakeLocalAppData, "onx-manager");
    try {
      const pyPath = path.join(targetInstall, "backend", ".venv", "Scripts", "python.exe");
      fs.mkdirSync(path.dirname(pyPath), { recursive: true });
      fs.writeFileSync(
        path.join(targetInstall, "backend", "pyproject.toml"),
        "[project]\nname='onx-manager'\n",
      );
      fs.writeFileSync(pyPath, "");
      fs.mkdirSync(fakeLocalAppData, { recursive: true });

      fs.symlinkSync(targetInstall, junctionDir, "junction");

      const resolved = resolveInstallDir(
        null,
        { LOCALAPPDATA: fakeLocalAppData },
        os.tmpdir(),
        path.join(os.tmpdir(), "mount", "app"),
        path.join(os.tmpdir(), "mount", "resources"),
        true,
      );
      assert.equal(resolved, path.resolve(junctionDir));
      assert.equal(hasLocalInstallation(resolved), true);
      assert.equal(
        fs.existsSync(path.join(resolved, "backend", ".venv", "Scripts", "python.exe")),
        true,
      );
    } finally {
      try {
        if (fs.existsSync(junctionDir)) fs.rmdirSync(junctionDir);
      } catch {
        // Ignore cleanup errors
      }
      fs.rmSync(tempRoot, { recursive: true, force: true });
    }
  },
);
