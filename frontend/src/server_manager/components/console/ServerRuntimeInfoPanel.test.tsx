import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ServerRuntimeInfoPanel } from "./ServerRuntimeInfoPanel";
import type { RuntimeDiagnosticsResponse, ServerDetailResponse } from "@/server_manager/types";

const ROOT_PATH = "/srv/onx/servers/production-smp";

const server = {
  server_id: "srv-1",
  name: "Production SMP",
  status: "stopped",
  port: 25565,
  min_memory_mb: 1024,
  max_memory_mb: 2048,
  root_path: ROOT_PATH,
} as unknown as ServerDetailResponse;

function renderPanel() {
  return render(
    <ServerRuntimeInfoPanel server={server} isRunning={false} />,
  );
}

describe("ServerRuntimeInfoPanel root path privacy", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.removeItem("onx.hideHostPath");
  });

  it("shows the root path by default with a Hide path control", () => {
    renderPanel();

    const pathEl = screen.getByText(ROOT_PATH);
    expect(pathEl).toHaveAttribute("title", ROOT_PATH);
    expect(screen.getByRole("button", { name: "Hide path" })).toBeInTheDocument();
    expect(screen.queryByText("Hidden")).not.toBeInTheDocument();
    expect(window.localStorage.getItem("onx.hideHostPath")).toBeNull();
  });

  it("hides the path, drops the title tooltip, and persists the choice", async () => {
    const user = userEvent.setup();
    const { unmount } = renderPanel();

    await user.click(screen.getByRole("button", { name: "Hide path" }));

    expect(screen.getByText("Hidden")).toBeInTheDocument();
    expect(screen.queryByText(ROOT_PATH)).not.toBeInTheDocument();
    expect(screen.getByText("Hidden")).not.toHaveAttribute("title");
    expect(window.localStorage.getItem("onx.hideHostPath")).toBe("true");
    expect(screen.getByRole("button", { name: "Show path" })).toBeInTheDocument();

    unmount();
    renderPanel();
    expect(screen.getByText("Hidden")).toBeInTheDocument();
    expect(screen.queryByText(ROOT_PATH)).not.toBeInTheDocument();
  });

  it("restores the persisted hidden choice on first mount", () => {
    window.localStorage.setItem("onx.hideHostPath", "true");
    renderPanel();

    expect(screen.getByText("Hidden")).toBeInTheDocument();
    expect(screen.queryByText(ROOT_PATH)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Show path" })).toBeInTheDocument();
  });

  it("shows the path again and persists the visible choice across remounts", async () => {
    const user = userEvent.setup();
    window.localStorage.setItem("onx.hideHostPath", "true");
    const { unmount } = renderPanel();
    expect(screen.getByText("Hidden")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Show path" }));

    expect(screen.getByText(ROOT_PATH)).toHaveAttribute("title", ROOT_PATH);
    expect(window.localStorage.getItem("onx.hideHostPath")).toBe("false");
    expect(screen.getByRole("button", { name: "Hide path" })).toBeInTheDocument();

    unmount();
    renderPanel();
    expect(screen.getByText(ROOT_PATH)).toBeInTheDocument();
    expect(screen.queryByText("Hidden")).not.toBeInTheDocument();
  });
});

describe("ServerRuntimeInfoPanel branch view", () => {
  const branchServer = {
    ...server,
    deployment_pid: 4242,
    deployment_host: "172.17.0.1",
    uptime_seconds: 9999,
  } as unknown as ServerDetailResponse;

  it("never falls back to main pid, port, uptime, host or root path", () => {
    render(
      <ServerRuntimeInfoPanel server={branchServer} isRunning isBranchView />,
    );

    const panel = screen.getByTestId("server-runtime-info-panel");
    expect(panel.textContent).not.toContain("4242");
    expect(panel.textContent).not.toContain("25565");
    expect(panel.textContent).not.toContain("172.17.0.1");
    expect(panel.textContent).not.toContain("2h 46m");
    expect(panel.textContent).toContain("Game —");
    expect(screen.queryByText(ROOT_PATH)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Hide path" })).not.toBeInTheDocument();
  });

  it("shows branch runtime pid, ports and uptime when provided", () => {
    const runtime = {
      pid: 777,
      port: 25600,
      rcon_port: 25601,
      uptime_seconds: 125,
      container_id: null,
      container_name: null,
      runtime_handle: null,
      internal_ip: "172.20.0.5",
      java_version: "21",
      restart_count: 0,
      owner_conflicts: [],
    } as unknown as RuntimeDiagnosticsResponse;
    render(
      <ServerRuntimeInfoPanel server={branchServer} runtime={runtime} isRunning isBranchView />,
    );

    const panel = screen.getByTestId("server-runtime-info-panel");
    expect(panel.textContent).toContain("777");
    expect(panel.textContent).toContain("Game 25600 · RCON 25601");
    expect(panel.textContent).toContain("2m 5s");
    expect(panel.textContent).toContain("172.20.0.5");
    expect(panel.textContent).not.toContain("4242");
    expect(screen.queryByText(ROOT_PATH)).not.toBeInTheDocument();
  });
});
