import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { DangerZoneTab } from "./DangerZoneTab";

const { mockGetServerIsolation, mockIsolateServer } = vi.hoisted(() => ({
  mockGetServerIsolation: vi.fn(),
  mockIsolateServer: vi.fn(),
}));

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    getServerIsolation: mockGetServerIsolation,
    isolateServer: mockIsolateServer,
  }),
}));

function renderTab(options?: { canIsolate?: boolean; canDelete?: boolean }) {
  const onRequestDelete = vi.fn();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <DangerZoneTab
        serverId="srv-1"
        serverName="Survival"
        canIsolate={options?.canIsolate ?? true}
        canDelete={options?.canDelete ?? true}
        isDeleting={false}
        onRequestDelete={onRequestDelete}
      />
    </QueryClientProvider>,
  );
  return { ...view, onRequestDelete };
}

describe("DangerZoneTab network isolation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGetServerIsolation.mockResolvedValue({ isolated: false });
    mockIsolateServer.mockResolvedValue({ isolated: true });
  });

  it("does not query or render isolation controls when canIsolate is false", () => {
    renderTab({ canIsolate: false });

    expect(screen.getByTestId("server-danger-zone")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Delete Server" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Kill Switch" })).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Kill Switch" }),
    ).not.toBeInTheDocument();
    expect(mockGetServerIsolation).not.toHaveBeenCalled();
    expect(mockIsolateServer).not.toHaveBeenCalled();
  });

  it("loads isolation status for the server and requires confirmation before isolating", async () => {
    const user = userEvent.setup();
    renderTab();

    expect(
      await screen.findByRole("button", { name: "Kill Switch" }),
    ).toBeInTheDocument();
    expect(mockGetServerIsolation).toHaveBeenCalledTimes(1);
    expect(mockGetServerIsolation).toHaveBeenCalledWith("srv-1");
    expect(screen.getByRole("heading", { name: "Kill Switch" })).toBeInTheDocument();
    expect(
      screen.getByText("Immediately stops this server and all active branches, then disconnects every tunnel and port forward managed by ONX."),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Kill Switch" }),
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText('Isolate "Survival" and all branches?')).toBeInTheDocument();
    expect(
      screen.getByText(/disable PlayIt, managed port forwarding and Cloudflare TCP/),
    ).toBeInTheDocument();
    expect(mockIsolateServer).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mockIsolateServer).not.toHaveBeenCalled();
  });

  it("shows the isolated state after a confirmed isolate succeeds", async () => {
    const user = userEvent.setup();
    renderTab();

    await user.click(
      await screen.findByRole("button", { name: "Kill Switch" }),
    );
    await user.click(screen.getByRole("button", { name: "Isolate Server" }));

    await waitFor(() => expect(mockIsolateServer).toHaveBeenCalledTimes(1));
    expect(mockIsolateServer).toHaveBeenCalledWith("srv-1");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(await screen.findByText("Isolated")).toBeInTheDocument();
    expect(
      screen.getByText(/Review manual forwarding before starting the server/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Restore managed access in Network & Exposure/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows an unconfirmed alert and no isolated state when isolate fails", async () => {
    const user = userEvent.setup();
    mockIsolateServer.mockRejectedValue(new Error("409 Conflict"));
    renderTab();

    await user.click(
      await screen.findByRole("button", { name: "Kill Switch" }),
    );
    await user.click(screen.getByRole("button", { name: "Isolate Server" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Isolation unconfirmed. Check runtime and managed routes, then retry.",
    );
    expect(mockIsolateServer).toHaveBeenCalledWith("srv-1");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByText("Isolated")).not.toBeInTheDocument();
  });

  it("shows the isolated state from the initial status query without mutating", async () => {
    mockGetServerIsolation.mockResolvedValue({ isolated: true });
    renderTab();

    expect(await screen.findByText("Isolated")).toBeInTheDocument();
    expect(
      screen.getByText(/Restore managed access in Network & Exposure/),
    ).toBeInTheDocument();
    expect(mockGetServerIsolation).toHaveBeenCalledWith("srv-1");
    expect(mockIsolateServer).not.toHaveBeenCalled();
  });

  it("shows the unconfirmed alert when the initial status query fails", async () => {
    mockGetServerIsolation.mockRejectedValue(new Error("503 unavailable"));
    renderTab();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Isolation unconfirmed. Check runtime and managed routes, then retry.",
    );
    expect(screen.queryByText("Isolated")).not.toBeInTheDocument();
    expect(mockIsolateServer).not.toHaveBeenCalled();
  });
});
