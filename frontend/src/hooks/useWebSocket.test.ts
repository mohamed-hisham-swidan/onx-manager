import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { useWebSocket, useConsoleStream, notifyConsoleListeners } from "./useWebSocket";
import { useWSStore } from "@/stores/wsStore";
import { ConnectionState, ChannelStatus } from "@/websocket/types";
import type { ChannelState } from "@/websocket/types";

const { WSClientMock, WSHandlerMock } = vi.hoisted(() => ({
  WSClientMock: vi.fn(),
  WSHandlerMock: vi.fn(),
}));

vi.mock("@/websocket/client", () => ({ WSClient: WSClientMock }));
vi.mock("@/websocket/handler", () => ({ WSHandler: WSHandlerMock }));

function rejectedState(channel: string): ChannelState {
  return {
    channel,
    status: ChannelStatus.REJECTED,
    authorized: false,
    error: `Not authorized for channel: ${channel}`,
    retryCount: 1,
  };
}

describe("useWebSocket store wiring", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useWSStore.setState({
      connectionState: ConnectionState.DISCONNECTED,
      connected: false,
      channelStates: {},
      unattributedRejection: false,
    });

    WSClientMock.mockImplementation(() => ({
      connect: vi.fn(),
      wake: vi.fn(),
      disconnect: vi.fn(),
      subscribe: vi.fn(),
      unsubscribe: vi.fn(),
      send: vi.fn(),
      setHandlers: vi.fn(),
      setUnattributedRejectionHandler: vi.fn(),
      setChannelStateChangeHandler: vi.fn(),
    }));

    WSHandlerMock.mockImplementation(() => ({
      attach: vi.fn(),
      clearReconnectBuffer: vi.fn(),
      get reconnectBuffer() {
        return [];
      },
    }));
  });

  it("registers onStateChange and onChannelStateChange handlers with WSClient", () => {
    renderHook(() => useWebSocket({ url: "ws://test", autoConnect: true }));
    expect(WSClientMock).toHaveBeenCalledTimes(1);
    const handlers = WSClientMock.mock.calls[0][1];
    expect(typeof handlers.onStateChange).toBe("function");
    expect(typeof handlers.onChannelStateChange).toBe("function");
  });

  it("forwards channel state changes into the store", () => {
    renderHook(() => useWebSocket({ url: "ws://test", autoConnect: true }));
    const handlers = WSClientMock.mock.calls[0][1];

    act(() => handlers.onChannelStateChange("server:s01", rejectedState("server:s01")));
    expect(useWSStore.getState().channelStates["server:s01"]?.status).toBe(ChannelStatus.REJECTED);

    act(() => handlers.onChannelStateChange("server:s01", null));
    expect(useWSStore.getState().channelStates["server:s01"]).toBeUndefined();
  });

  it("wires the unattributed-rejection handler to set the store flag", () => {
    renderHook(() => useWebSocket({ url: "ws://test", autoConnect: true }));
    const client = WSClientMock.mock.results[0].value;
    const unattributedHandler = client.setUnattributedRejectionHandler.mock.calls[0][0];

    act(() => unattributedHandler());
    expect(useWSStore.getState().unattributedRejection).toBe(true);
  });

  it("forwards transport state and clears the unattributed flag on CONNECTED", () => {
    renderHook(() => useWebSocket({ url: "ws://test", autoConnect: true }));
    const handlers = WSClientMock.mock.calls[0][1];

    act(() => useWSStore.getState().setUnattributedRejection(true));
    act(() => handlers.onStateChange(ConnectionState.CONNECTED));
    expect(useWSStore.getState().connectionState).toBe(ConnectionState.CONNECTED);
    expect(useWSStore.getState().unattributedRejection).toBe(false);

    act(() => handlers.onStateChange(ConnectionState.RECONNECTING));
    expect(useWSStore.getState().connectionState).toBe(ConnectionState.RECONNECTING);
  });

  it("resets channel states and the unattributed flag on teardown", () => {
    const { unmount } = renderHook(() => useWebSocket({ url: "ws://test", autoConnect: true }));
    const handlers = WSClientMock.mock.calls[0][1];

    act(() => handlers.onChannelStateChange("server:s01", rejectedState("server:s01")));
    act(() => handlers.onStateChange(ConnectionState.CONNECTED));
    act(() => useWSStore.getState().setUnattributedRejection(true));

    act(() => unmount());
    expect(useWSStore.getState().channelStates).toEqual({});
    expect(useWSStore.getState().unattributedRejection).toBe(false);
    expect(WSClientMock.mock.results[0].value.disconnect).toHaveBeenCalled();
  });

  it("does not connect when its owner disables the transport", () => {
    renderHook(() => useWebSocket({ url: "ws://test", autoConnect: false }));
    expect(WSClientMock).not.toHaveBeenCalled();
  });

  it("uses the latest ticket provider without replacing the client", async () => {
    const { rerender } = renderHook(
      ({ ticket }) => useWebSocket({ url: "ws://test", getTicket: async () => ticket }),
      { initialProps: { ticket: "first-ticket" } },
    );
    const config = WSClientMock.mock.calls[0][0];
    expect(await config.getTicket()).toBe("first-ticket");
    rerender({ ticket: "next-ticket" });
    expect(await config.getTicket()).toBe("next-ticket");
    expect(WSClientMock).toHaveBeenCalledTimes(1);
  });

  it("moves subscriptions once to the new authority while remaining enabled", () => {
    const { result, rerender, unmount } = renderHook(
      ({ authority }) => useWebSocket({ url: "ws://test", transportKey: authority }),
      { initialProps: { authority: "local" } },
    );
    act(() => result.current.subscribe(["server:*"]));
    const local = WSClientMock.mock.results[0].value;
    rerender({ authority: "cookie" });
    const credential = WSClientMock.mock.results[1].value;
    expect(local.disconnect).toHaveBeenCalledOnce();
    expect(credential.subscribe.mock.calls).toEqual([[["server:*"]]]);
    act(() => window.dispatchEvent(new Event("online")));
    expect(credential.wake).toHaveBeenCalledOnce();
    unmount();
    act(() => window.dispatchEvent(new Event("online")));
    expect(credential.wake).toHaveBeenCalledOnce();
  });
});

describe("useConsoleStream hook", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useWSStore.setState({
      connectionState: ConnectionState.DISCONNECTED,
      connected: false,
      channelStates: {},
      unattributedRejection: false,
    });

    WSClientMock.mockImplementation(() => ({
      connect: vi.fn(),
      disconnect: vi.fn(),
      subscribe: vi.fn(),
      unsubscribe: vi.fn(),
      send: vi.fn(),
      setHandlers: vi.fn(),
      setUnattributedRejectionHandler: vi.fn(),
      setChannelStateChangeHandler: vi.fn(),
    }));

    WSHandlerMock.mockImplementation(() => ({
      attach: vi.fn(),
      clearReconnectBuffer: vi.fn(),
      get reconnectBuffer() {
        return [];
      },
    }));
  });

  it("subscribes on mount and unsubscribes with exact channel on unmount", () => {
    const wsHook = renderHook(() => useWebSocket({ url: "ws://test", autoConnect: true }));
    const client = WSClientMock.mock.results[0].value;

    const onLines = vi.fn();
    const { unmount } = renderHook(() => useConsoleStream("srv-42", onLines));

    expect(client.subscribe).toHaveBeenCalledWith(["server:srv-42:console"]);

    // Dispatches lines
    act(() => {
      notifyConsoleListeners("srv-42", ["line 1", "line 2"]);
    });
    expect(onLines).toHaveBeenCalledWith(["line 1", "line 2"]);

    // Dispatches lines for different server -> ignored
    act(() => {
      notifyConsoleListeners("other-srv", ["other line"]);
    });
    expect(onLines).toHaveBeenCalledTimes(1);

    // Unmount hook -> must call client.unsubscribe with exact channel
    unmount();
    expect(client.unsubscribe).toHaveBeenCalledWith(["server:srv-42:console"]);

    // After unmount, listeners receive no further calls
    act(() => {
      notifyConsoleListeners("srv-42", ["line 3"]);
    });
    expect(onLines).toHaveBeenCalledTimes(1);

    wsHook.unmount();
  });

  it("does not subscribe when serverId is null or undefined", () => {
    const wsHook = renderHook(() => useWebSocket({ url: "ws://test", autoConnect: true }));
    const client = WSClientMock.mock.results[0].value;

    const onLines = vi.fn();
    const { unmount } = renderHook(() => useConsoleStream(null, onLines));

    expect(client.subscribe).not.toHaveBeenCalled();
    unmount();
    expect(client.unsubscribe).not.toHaveBeenCalled();

    wsHook.unmount();
  });
});
