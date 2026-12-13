import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { WSClient } from "./client";
import { ConnectionState, ChannelStatus } from "./types";

function createMockWebSocket() {
  const handlers: Record<string, ((...args: unknown[]) => void) | null> = {};
  let currentReadyState: number = WebSocket.CONNECTING;
  const ws = {
    get readyState() {
      return currentReadyState;
    },
    set readyState(v: number) {
      currentReadyState = v;
    },
    send: vi.fn(),
    close: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
    set onopen(fn: ((...args: unknown[]) => void) | null) {
      handlers.open = fn;
    },
    set onclose(fn: ((...args: unknown[]) => void) | null) {
      handlers.close = fn;
    },
    set onmessage(fn: ((...args: unknown[]) => void) | null) {
      handlers.message = fn;
    },
    set onerror(fn: ((...args: unknown[]) => void) | null) {
      handlers.error = fn;
    },
    trigger(event: string, ...args: unknown[]) {
      if (event === "open") currentReadyState = WebSocket.OPEN;
      if (event === "close") currentReadyState = WebSocket.CLOSED;
      const handler = handlers[event];
      if (handler) {
        if (event === "message") {
          handler({
            data: (args[0] as { data?: unknown } | undefined)?.data ?? args[0],
          });
        } else {
          handler(...args);
        }
      }
    },
  };
  return ws;
}

let mockWs: ReturnType<typeof createMockWebSocket>;
const activeClients: WSClient[] = [];

function createClient(
  config: ConstructorParameters<typeof WSClient>[0],
): WSClient {
  const client = new WSClient(config);
  activeClients.push(client);
  return client;
}

async function connect(client: WSClient) {
  client.connect();
  await Promise.resolve();
}

describe("WSClient", () => {
  beforeEach(() => {
    activeClients.length = 0;
    mockWs = createMockWebSocket();
    const wsMock = vi.fn(() => mockWs);
    // The stubbed global WebSocket must carry the standard readyState
    // constants; WSClient compares mockWs.readyState against WebSocket.OPEN /
    // WebSocket.CONNECTING to decide whether to (re)connect.
    Object.assign(wsMock, {
      CONNECTING: 0,
      OPEN: 1,
      CLOSING: 2,
      CLOSED: 3,
    });
    vi.stubGlobal("WebSocket", wsMock);
  });

  afterEach(() => {
    for (const client of activeClients) {
      client.disconnect();
    }
    activeClients.length = 0;
    if (vi.isFakeTimers()) {
      expect(vi.getTimerCount()).toBe(0);
      vi.useRealTimers();
    }
    vi.unstubAllGlobals();
  });

  it("starts disconnected", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    expect(client.state).toBe(ConnectionState.DISCONNECTED);
  });

  it("mints a fresh subprotocol ticket for each upgrade", async () => {
    vi.useFakeTimers();
    let currentTicket = "initial-ticket";
    const client = createClient({
      url: "ws://test",
      getTicket: async () => currentTicket,
      autoReconnect: true,
      baseDelay: 50,
    });
    await connect(client);
    expect(WebSocket).toHaveBeenLastCalledWith("ws://test", [
      "onx.v1",
      "ticket.initial-ticket",
    ]);

    currentTicket = "updated-ticket";
    mockWs.trigger("close");
    await vi.advanceTimersByTimeAsync(50);
    expect(WebSocket).toHaveBeenLastCalledWith("ws://test", [
      "onx.v1",
      "ticket.updated-ticket",
    ]);
    vi.useRealTimers();
  });

  it("connects and sets state to connected", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    const stateSpy = vi.fn();
    client.setHandlers({ onStateChange: stateSpy });

    await connect(client);
    expect(client.state).toBe(ConnectionState.CONNECTING);

    mockWs.trigger("open");
    expect(client.state).toBe(ConnectionState.CONNECTED);
    expect(stateSpy).toHaveBeenCalledWith(ConnectionState.CONNECTED);
  });

  it("disconnects cleanly", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    await connect(client);
    mockWs.trigger("open");
    client.disconnect();
    expect(client.state).toBe(ConnectionState.DISCONNECTED);
    expect(mockWs.close).toHaveBeenCalledWith(1000, "Client disconnect");
  });

  it("sends messages when connected", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    await connect(client);
    mockWs.trigger("open");
    client.send({ type: "ping" });
    expect(mockWs.send).toHaveBeenCalledWith(JSON.stringify({ type: "ping" }));
  });

  it("does not replay console inputs or duplicate pending subscriptions on reconnect", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    client.sendExecInput("server-demo", "say do not replay");
    client.subscribe(["server:s01"]);
    await connect(client);
    mockWs.trigger("open");
    expect(mockWs.send.mock.calls).toEqual([
      [JSON.stringify({ type: "subscribe", channels: ["server:s01"] })],
    ]);
  });

  it("subscribes to channels", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    await connect(client);
    mockWs.trigger("open");
    client.subscribe(["server:s01", "backup:*"]);
    expect(client.channels.has("server:s01")).toBe(true);
    expect(mockWs.send).toHaveBeenCalledWith(
      JSON.stringify({
        type: "subscribe",
        channels: ["server:s01", "backup:*"],
      }),
    );
  });

  it("unsubscribes from channels", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    await connect(client);
    mockWs.trigger("open");
    client.subscribe(["server:s01"]);
    client.unsubscribe(["server:s01"]);
    expect(client.channels.has("server:s01")).toBe(false);
  });

  it("handles incoming messages", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    const msgSpy = vi.fn();
    client.setHandlers({ onMessage: msgSpy });
    await connect(client);
    mockWs.trigger("open");

    const message = JSON.stringify({ type: "pong" });
    mockWs.trigger("message", { data: message });
    expect(msgSpy).toHaveBeenCalledWith({ type: "pong" });
  });

  it.each(["close", "message"])("renews an expired session after %s and uses a new ticket", async (via) => {
    vi.useFakeTimers();
    const refreshAuth = vi.fn(async () => true);
    const getTicket = vi.fn().mockResolvedValueOnce("first").mockResolvedValueOnce("fresh");
    const client = createClient({ url: "ws://test", getTicket, refreshAuth, baseDelay: 50 });
    await connect(client);
    mockWs.trigger("open");
    if (via === "close") {
      mockWs.trigger("close", { code: 1008, reason: "Authentication expired" });
    } else {
      mockWs.trigger("message", JSON.stringify({ type: "auth_expired" }));
    }
    expect(client.state).toBe(ConnectionState.RECONNECTING);
    await vi.advanceTimersByTimeAsync(50);
    expect(refreshAuth).toHaveBeenCalledOnce();
    expect(WebSocket).toHaveBeenLastCalledWith("ws://test", ["onx.v1", "ticket.fresh"]);
  });

  it("does not open a socket when a ticket resolves after disconnect", async () => {
    let controllerSignal: AbortSignal | undefined;
    let resolveTicket!: (ticket: string) => void;
    const ticket = new Promise<string>((resolve) => {
      resolveTicket = resolve;
    });
    const client = createClient({ url: "ws://test", getTicket: (signal) => {
      controllerSignal = signal;
      return ticket;
    } });
    client.connect();
    client.disconnect();
    expect(controllerSignal?.aborted).toBe(true);
    resolveTicket("stale-ticket");
    await ticket;
    expect(WebSocket).not.toHaveBeenCalled();
  });

  it("does not reconnect when destroyed", async () => {
    vi.useFakeTimers();
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
      autoReconnect: true,
      baseDelay: 100,
      maxRetries: 3,
    });
    await connect(client);
    mockWs.trigger("open");
    client.disconnect();
    await vi.advanceTimersByTimeAsync(1000);
    expect(WebSocket).toHaveBeenCalledTimes(1);
    vi.useRealTimers();
  });

  it("marks a channel rejected on PERMISSION_DENIED and does not change connection state", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    const stateSpy = vi.fn();
    client.setHandlers({ onStateChange: stateSpy });
    await connect(client);
    mockWs.trigger("open");
    client.subscribe(["server:s01"]);

    mockWs.trigger("message", {
      data: JSON.stringify({
        type: "error",
        code: "PERMISSION_DENIED",
        message: "Not authorized for channel: server:s01",
      }),
    });

    const state = client.channels.getChannelState("server:s01");
    expect(state?.status).toBe(ChannelStatus.REJECTED);
    expect(state?.authorized).toBe(false);
    expect(state?.error).toBe("Not authorized for channel: server:s01");
    expect(client.state).toBe(ConnectionState.CONNECTED);
    expect(stateSpy).not.toHaveBeenCalledWith(ConnectionState.RECONNECTING);
    expect(stateSpy).not.toHaveBeenCalledWith(ConnectionState.DISCONNECTED);
  });

  it("triggers the unattributed-rejection callback on unparseable PERMISSION_DENIED", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    const unattributedSpy = vi.fn();
    client.setUnattributedRejectionHandler(unattributedSpy);
    await connect(client);
    mockWs.trigger("open");

    mockWs.trigger("message", {
      data: JSON.stringify({
        type: "error",
        code: "PERMISSION_DENIED",
        message: "random text",
      }),
    });

    expect(unattributedSpy).toHaveBeenCalledTimes(1);
    expect(client.state).toBe(ConnectionState.CONNECTED);
  });

  it("resubscribes a rejected channel with bounded exponential backoff, then settles", async () => {
    vi.useFakeTimers();
    const client = createClient({
      url: "ws://test",
      autoReconnect: true,
      baseDelay: 50,
      getTicket: async () => "test-token",
    });
    await connect(client);
    mockWs.trigger("open");
    client.subscribe(["server:s01"]);
    mockWs.send.mockClear();

    const reject = () =>
      mockWs.trigger("message", {
        data: JSON.stringify({
          type: "error",
          code: "PERMISSION_DENIED",
          message: "Not authorized for channel: server:s01",
        }),
      });

    // Rejection 1 → schedules retry at 2000ms.
    reject();
    expect(client.channels.getChannelState("server:s01")?.retryCount).toBe(1);

    // Retry 1 fires at ~2000ms.
    await vi.advanceTimersByTimeAsync(1999);
    expect(mockWs.send).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(mockWs.send).toHaveBeenCalledTimes(1);
    expect(mockWs.send).toHaveBeenCalledWith(
      JSON.stringify({ type: "subscribe", channels: ["server:s01"] }),
    );

    // Retry 1 rejected → schedules retry 2 at 4000ms.
    reject();
    expect(client.channels.getChannelState("server:s01")?.retryCount).toBe(2);
    mockWs.send.mockClear();
    await vi.advanceTimersByTimeAsync(3999);
    expect(mockWs.send).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(mockWs.send).toHaveBeenCalledTimes(1);

    // Retry 2 rejected → schedules retry 3 at 8000ms.
    reject();
    expect(client.channels.getChannelState("server:s01")?.retryCount).toBe(3);
    mockWs.send.mockClear();
    await vi.advanceTimersByTimeAsync(7999);
    expect(mockWs.send).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(mockWs.send).toHaveBeenCalledTimes(1);

    // Retry 3 rejected → retryCount exceeds max, no further retry scheduled.
    reject();
    expect(client.channels.getChannelState("server:s01")?.retryCount).toBe(4);
    mockWs.send.mockClear();
    await vi.advanceTimersByTimeAsync(10000);
    expect(mockWs.send).not.toHaveBeenCalled();

    // Channel settles as REJECTED after exhaustion.
    expect(client.channels.getChannelState("server:s01")?.status).toBe(
      ChannelStatus.REJECTED,
    );
    mockWs.trigger("close");
    await vi.advanceTimersByTimeAsync(50);
    mockWs.trigger("open");
    expect(client.channels.getChannelState("server:s01")).toMatchObject({
      status: ChannelStatus.SUBSCRIBED, authorized: true, retryCount: 0,
    });
    reject();
    expect(client.channels.getChannelState("server:s01")?.retryCount).toBe(1);
    vi.useRealTimers();
  });

  it("keeps per-channel retry timers isolated", async () => {
    vi.useFakeTimers();
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    await connect(client);
    mockWs.trigger("open");
    client.subscribe(["server:s01", "server:s02"]);
    mockWs.send.mockClear();

    mockWs.trigger("message", {
      data: JSON.stringify({
        type: "error",
        code: "PERMISSION_DENIED",
        message: "Not authorized for channel: server:s01",
      }),
    });

    // Only channel A is rejected; channel B stays SUBSCRIBED and untimed.
    expect(client.channels.getChannelState("server:s01")?.status).toBe(
      ChannelStatus.REJECTED,
    );
    expect(client.channels.getChannelState("server:s02")?.status).toBe(
      ChannelStatus.SUBSCRIBED,
    );

    // Advance past retry 1 for A — B must never be resubscribed.
    await vi.advanceTimersByTimeAsync(2000);
    expect(mockWs.send).toHaveBeenCalledTimes(1);
    expect(mockWs.send).toHaveBeenCalledWith(
      JSON.stringify({ type: "subscribe", channels: ["server:s01"] }),
    );
    vi.useRealTimers();
  });

  it("resubscribes all active channels after a transport reconnect", async () => {
    vi.useFakeTimers();
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
      autoReconnect: true,
      baseDelay: 50,
      maxRetries: 5,
    });
    await connect(client);
    mockWs.trigger("open");
    client.subscribe(["server:*", "metrics:s01"]);
    mockWs.send.mockClear();

    // Simulate a transport drop: close fires onclose -> _scheduleReconnect.
    mockWs.trigger("close");
    await vi.advanceTimersByTimeAsync(50);

    // A fresh WebSocket should have been created for the reconnect attempt.
    expect(WebSocket).toHaveBeenCalledTimes(2);

    // The new connection re-establishes every channel that was active when
    // the transport dropped (both the global server:* and the scoped metrics).
    mockWs.trigger("open");
    expect(mockWs.send).toHaveBeenCalledWith(
      JSON.stringify({
        type: "subscribe",
        channels: ["server:*", "metrics:s01"],
      }),
    );
    vi.useRealTimers();
  });

  it("clears pending resubscribe timers on disconnect", async () => {
    vi.useFakeTimers();
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    await connect(client);
    mockWs.trigger("open");
    client.subscribe(["server:s01"]);
    mockWs.send.mockClear();

    mockWs.trigger("message", {
      data: JSON.stringify({
        type: "error",
        code: "PERMISSION_DENIED",
        message: "Not authorized for channel: server:s01",
      }),
    });

    client.disconnect();
    await vi.advanceTimersByTimeAsync(10000);
    expect(mockWs.send).not.toHaveBeenCalled();
    vi.useRealTimers();
  });

  it("emits SUBSCRIBED channel state on subscribe", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    const channelSpy = vi.fn();
    client.setChannelStateChangeHandler(channelSpy);
    await connect(client);
    mockWs.trigger("open");
    client.subscribe(["server:s01"]);
    expect(channelSpy).toHaveBeenCalledWith(
      "server:s01",
      expect.objectContaining({
        channel: "server:s01",
        status: ChannelStatus.SUBSCRIBED,
      }),
    );
  });

  it("emits REJECTED channel state on PERMISSION_DENIED", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    const channelSpy = vi.fn();
    client.setChannelStateChangeHandler(channelSpy);
    await connect(client);
    mockWs.trigger("open");
    client.subscribe(["server:s01"]);
    channelSpy.mockClear();

    mockWs.trigger("message", {
      data: JSON.stringify({
        type: "error",
        code: "PERMISSION_DENIED",
        message: "Not authorized for channel: server:s01",
      }),
    });

    expect(channelSpy).toHaveBeenCalledWith(
      "server:s01",
      expect.objectContaining({
        channel: "server:s01",
        status: ChannelStatus.REJECTED,
      }),
    );
  });

  it("emits null channel state on unsubscribe", async () => {
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
    });
    const channelSpy = vi.fn();
    client.setChannelStateChangeHandler(channelSpy);
    await connect(client);
    mockWs.trigger("open");
    client.subscribe(["server:s01"]);
    client.unsubscribe(["server:s01"]);
    expect(channelSpy).toHaveBeenCalledWith("server:s01", null);
  });

  it("keeps scheduling reconnect attempts after many consecutive failures until disconnected", async () => {
    vi.useFakeTimers();
    const errorSpy = vi.fn();
    const client = createClient({
      url: "ws://test",
      getTicket: async () => "test-token",
      autoReconnect: true,
      baseDelay: 1000,
      maxDelay: 30000,
    });
    client.setHandlers({ onError: errorSpy });
    await connect(client);
    expect(WebSocket).toHaveBeenCalledTimes(1);

    for (let attempt = 0; attempt < 12; attempt += 1) {
      mockWs.trigger("close");
      await vi.advanceTimersByTimeAsync(31000);
    }
    expect(WebSocket).toHaveBeenCalledTimes(13);
    expect(errorSpy).not.toHaveBeenCalledWith(
      expect.objectContaining({ message: expect.stringContaining("Max reconnection") }),
    );

    client.disconnect();
    await vi.advanceTimersByTimeAsync(60000);
    expect(WebSocket).toHaveBeenCalledTimes(13);
    vi.useRealTimers();
  });
});
