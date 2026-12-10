import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { WebSocketManager } from "./WebSocketManager";
import { useAuthStore } from "@/stores/authStore";
import { useOperationStore } from "@/operations/stores/operationStore";
import { useWebSocket } from "@/hooks/useWebSocket";
import type * as apiModule from "@/services/api";

const { subscribeMock, listOperations, getOperation } = vi.hoisted(() => ({
  subscribeMock: vi.fn(), listOperations: vi.fn(), getOperation: vi.fn(),
}));

vi.mock("@/hooks/useWebSocket", () => ({
  useWebSocket: vi.fn(() => ({ subscribe: subscribeMock, unsubscribe: vi.fn(), send: vi.fn() })),
}));

vi.mock("@/services/api", async (importOriginal) => ({
  ...await importOriginal<typeof apiModule>(),
  createAuthenticatedApi: () => ({
    listOperations,
    getOperation,
    getSetupStatus: async () => ({ auth_mode: "jwt", initialized: true }),
  }),
}));

const qc = new QueryClient();

function renderWS() {
  return render(
    <QueryClientProvider client={qc}>
      <WebSocketManager />
    </QueryClientProvider>,
  );
}

describe("WebSocketManager", () => {
  beforeEach(() => {
    subscribeMock.mockClear();
    vi.mocked(useWebSocket).mockClear();
    useOperationStore.getState().reset();
    listOperations.mockResolvedValue([]);
    getOperation.mockReset();
    useAuthStore.setState({
      isAuthenticated: false,
    });
  });

  it("renders nothing (returns null)", () => {
    const { container } = renderWS();
    expect(container.innerHTML).toBe("");
  });

  it("does not crash when rendered", () => {
    expect(() => renderWS()).not.toThrow();
  });

  it("renders when authenticated", () => {
    useAuthStore.setState({
      isAuthenticated: true,
    });
    const { container } = renderWS();
    expect(container.innerHTML).toBe("");
  });

  it("subscribes to server:* when authenticated", () => {
    useAuthStore.setState({
      isAuthenticated: true,
    });
    renderWS();
    expect(subscribeMock).toHaveBeenCalledWith(["server:*"]);
  });

  it("reloads active and tracked operations from REST on connection and wake", async () => {
    useAuthStore.setState({ isAuthenticated: true });
    useOperationStore.getState().openDetails("tracked");
    listOperations.mockClear().mockImplementation(async ({ status }) =>
      status === "RUNNING" ? [{ id: "discovered" }] : [],
    );
    getOperation.mockImplementation(async (id) => ({ id, status: "COMPLETED", last_event_seq: 2 }));
    renderWS();
    act(() => vi.mocked(useWebSocket).mock.calls.at(-1)?.[0].onConnected?.());
    await waitFor(() => {
      expect(useOperationStore.getState().operations.tracked?.status).toBe("COMPLETED");
      expect(useOperationStore.getState().operations.discovered?.status).toBe("COMPLETED");
    });
    getOperation.mockClear();
    act(() => window.dispatchEvent(new Event("online")));
    await waitFor(() => expect(getOperation).toHaveBeenCalledWith("tracked", expect.any(AbortSignal)));
  });

  it("does not subscribe when not authenticated", () => {
    renderWS();
    expect(subscribeMock).not.toHaveBeenCalled();
  });
});
