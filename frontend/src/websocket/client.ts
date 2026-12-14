// ---------------------------------------------------------------------------
// WebSocket Client with Auto-Reconnect, Single-Use Tickets & Exponential Backoff
// ---------------------------------------------------------------------------

import { ChannelManager, extractChannelFromErrorMessage } from "./channels";
import type {
  ChannelState,
  ClientMessage,
  ErrorHandler,
  MessageHandler,
  ServerMessage,
  WSConnectionConfig,
  WSEventHandlers,
  WSErrorMessage,
} from "./types";
import { ConnectionState as CS } from "./types";

const DEFAULT_BASE_DELAY = 1000;
const DEFAULT_MAX_DELAY = 30000;
const DEFAULT_MAX_RETRIES = 10;

const WS_APP_PROTOCOL = "onx.v1";
const AUTH_EXPIRED_REASON = "Authentication expired";
const STALE_TRANSPORT_MS = 65_000;

// Per-channel rejected resubscribe backoff (distinct from transport reconnect).
const CHANNEL_RETRY_MAX = 3;
const CHANNEL_RETRY_BASE_DELAY = 2000;
const CHANNEL_RETRY_MAX_DELAY = 10000;

export class WSClient {
  private _ws: WebSocket | null = null;
  private _config: WSConnectionConfig;
  private _state: CS = CS.DISCONNECTED;
  private _retryCount = 0;
  private _retryTimer: ReturnType<typeof setTimeout> | null = null;
  private _pingTimer: ReturnType<typeof setInterval> | null = null;
  private _destroyed = false;
  private _connecting = false;
  private _connectGeneration = 0;
  private _ticketAbort: AbortController | null = null;
  private _renewBeforeTicket = false;
  private _lastReceivedAt = 0;

  private _onMessage: MessageHandler | null = null;
  private _onStateChange: ((state: CS) => void) | null = null;
  private _onError: ErrorHandler | null = null;
  private _onUnattributedRejection: (() => void) | null = null;
  private _onChannelStateChange: ((channel: string, state: ChannelState | null) => void) | null = null;

  private _channelRetryTimers = new Map<string, ReturnType<typeof setTimeout>>();

  readonly channels = new ChannelManager();

  constructor(config: WSConnectionConfig, handlers?: WSEventHandlers) {
    this._config = {
      baseDelay: DEFAULT_BASE_DELAY,
      maxDelay: DEFAULT_MAX_DELAY,
      maxRetries: DEFAULT_MAX_RETRIES,
      autoReconnect: true,
      ...config,
    };
    if (handlers) {
      this._onMessage = handlers.onMessage ?? null;
      this._onStateChange = handlers.onStateChange ?? null;
      this._onError = handlers.onError ?? null;
      this._onChannelStateChange = handlers.onChannelStateChange ?? null;
    }
  }

  get state(): CS {
    return this._state;
  }

  get isConnected(): boolean {
    return this._state === CS.CONNECTED;
  }

  connect(): void {
    if (this._destroyed || this._connecting) return;
    if (
      this._ws &&
      (this._ws.readyState === WebSocket.OPEN || this._ws.readyState === WebSocket.CONNECTING)
    ) {
      return;
    }

    this._clearRetry();
    const attemptGen = ++this._connectGeneration;
    this._connecting = true;
    this._setState(CS.CONNECTING);

    void this._connectWithTicket(attemptGen);
  }

  private async _connectWithTicket(attemptGen: number): Promise<void> {
    const controller = new AbortController();
    this._ticketAbort = controller;
    let ticket: string | null = null;
    try {
      if (this._renewBeforeTicket && this._config.refreshAuth) {
        if (!await this._config.refreshAuth()) throw new Error("WebSocket session renewal failed");
        if (controller.signal.aborted) return;
      }
      ticket = await this._config.getTicket(controller.signal);
    } catch {
      if (this._destroyed || attemptGen !== this._connectGeneration) {
        return;
      }
      this._connecting = false;
      this._setState(CS.DISCONNECTED);
      this._onError?.(new Error("WebSocket ticket request failed"));
      this._scheduleReconnect();
      return;
    } finally {
      if (this._ticketAbort === controller) this._ticketAbort = null;
    }

    // Fence detached/disconnected attempts before constructing socket.
    if (this._destroyed || attemptGen !== this._connectGeneration) {
      return;
    }

    const trimmedTicket = typeof ticket === "string" ? ticket.trim() : "";
    if (!trimmedTicket) {
      this._connecting = false;
      this._setState(CS.DISCONNECTED);
      this._scheduleReconnect();
      return;
    }

    const ws = new WebSocket(this._config.url, [WS_APP_PROTOCOL, `ticket.${trimmedTicket}`]);
    ws.binaryType = "arraybuffer";
    this._ws = ws;
    this._connecting = false;

    ws.onopen = () => {
      if (this._destroyed || this._ws !== ws) return;
      this._retryCount = 0;
      this._renewBeforeTicket = false;
      this._lastReceivedAt = Date.now();
      this._setState(CS.CONNECTED);
      this._startPing();
      this._resubscribe();
    };

    ws.onclose = (event) => {
      if (this._destroyed || this._ws !== ws) return;
      this._ws = null;
      this._stopPing();
      this._clearAllChannelRetries();
      if (event?.code === 1008 && event.reason === AUTH_EXPIRED_REASON) {
        this._renewBeforeTicket = true;
      }
      if (this._state === CS.CONNECTED) {
        this._setState(CS.RECONNECTING);
      } else {
        this._setState(CS.DISCONNECTED);
      }
      this._scheduleReconnect();
    };

    ws.onerror = () => {
      if (this._destroyed || this._ws !== ws) return;
      this._onError?.(new Error("WebSocket connection error"));
    };

    ws.onmessage = (event: MessageEvent) => {
      if (this._destroyed || this._ws !== ws) return;
      this._lastReceivedAt = Date.now();
      try {
        const data = typeof event.data === "string" ? event.data : new TextDecoder().decode(event.data);
        const message: ServerMessage = JSON.parse(data);
        this._handleServerMessage(message);
      } catch (err) {
        this._onError?.(err instanceof Error ? err : new Error(String(err)));
      }
    };
  }

  disconnect(): void {
    this._destroyed = true;
    this._clearRetry();
    this._detach(1000, "Client disconnect");
    this._setState(CS.DISCONNECTED);
  }

  wake(): void {
    if (this._destroyed || this._connecting) return;
    if (this.isConnected && Date.now() - this._lastReceivedAt < STALE_TRANSPORT_MS) return;
    if (this._ws) this._detach(4000, "Reconnecting");
    this._retryCount = 0;
    this.connect();
  }

  private _detach(code: number, reason: string): void {
    this._connectGeneration++;
    this._ticketAbort?.abort();
    this._ticketAbort = null;
    this._connecting = false;
    this._stopPing();
    this._clearAllChannelRetries();
    const ws = this._ws;
    this._ws = null;
    if (ws) {
      ws.onopen = ws.onclose = ws.onmessage = ws.onerror = null;
      ws.close(code, reason);
    }
  }

  send(message: ClientMessage): void {
    if (this._ws && this._ws.readyState === WebSocket.OPEN) {
      this._ws.send(JSON.stringify(message));
    }
  }

  subscribe(channels: string[]): void {
    const valid = channels.filter((ch) => {
      if (this.channels.isFull()) return false;
      if (!ChannelManager.validateChannel(ch)) return false;
      return this.channels.add(ch);
    });
    if (valid.length > 0) {
      this.send({ type: "subscribe", channels: valid });
      for (const ch of valid) {
        const state = this.channels.getChannelState(ch);
        if (state) this._emitChannelState(ch, state);
      }
    }
  }

  unsubscribe(channels: string[]): void {
    channels.forEach((ch) => {
      this.channels.remove(ch);
      this._clearChannelRetry(ch);
      this._emitChannelState(ch, null);
    });
    this.send({ type: "unsubscribe", channels });
  }

  sendExecInput(targetId: string, input: string, targetType: "server" | "test" = "server"): void {
    this.send({
      type: "exec_input",
      target_id: targetId,
      target_type: targetType,
      input,
    });
  }

  ping(): void {
    this.send({ type: "ping" });
  }

  setHandlers(handlers: WSEventHandlers): void {
    if (handlers.onMessage) this._onMessage = handlers.onMessage;
    if (handlers.onStateChange) this._onStateChange = handlers.onStateChange;
    if (handlers.onError) this._onError = handlers.onError;
    if (handlers.onChannelStateChange) this._onChannelStateChange = handlers.onChannelStateChange;
  }

  setUnattributedRejectionHandler(handler: (() => void) | null): void {
    this._onUnattributedRejection = handler;
  }

  setChannelStateChangeHandler(handler: ((channel: string, state: ChannelState | null) => void) | null): void {
    this._onChannelStateChange = handler;
  }

  private _handleServerMessage(message: ServerMessage): void {
    if (message.type === "auth_expired") {
      this._renewBeforeTicket = true;
      this._detach(4001, "Renewing authentication");
      this._setState(CS.RECONNECTING);
      this._scheduleReconnect();
      return;
    }
    if (message.type === "error" && message.code === "PERMISSION_DENIED") {
      this._handlePermissionDenied(message as WSErrorMessage);
      return;
    }
    this._onMessage?.(message);
  }

  /**
   * Bounded channel retries do not change transport authentication state.
   */
  private _handlePermissionDenied(message: WSErrorMessage): void {
    const channel = extractChannelFromErrorMessage(message.message);
    if (channel === null) {
      // Parse failure: channel name embedded in free-text message could not
      // be recovered. Do NOT silently drop it — surface it so the caller can
      // trigger a global-degraded fallback rather than mis-attributing it.
      this._onUnattributedRejection?.();
      return;
    }
    if (!this.channels.has(channel)) return;
    this.channels.markRejected(channel, message.message);
    this._emitChannelState(channel, this.channels.getChannelState(channel) ?? null);
    this._scheduleChannelRetry(channel);
  }

  private _emitChannelState(channel: string, state: ChannelState | null): void {
    this._onChannelStateChange?.(channel, state);
  }

  /**
   * Schedules a bounded resubscribe attempt for a single rejected channel.
   * Independent per channel: rejecting channel A never affects channel B's
   * timer or retry count. After CHANNEL_RETRY_MAX rejections the channel
   * settles as REJECTED permanently until reconnect.
   */
  private _scheduleChannelRetry(channel: string): void {
    const state = this.channels.getChannelState(channel);
    if (!state) return;
    if (state.retryCount > CHANNEL_RETRY_MAX) {
      return;
    }
    this._clearChannelRetry(channel);

    // Exponential backoff within CHANNEL_RETRY_BASE/MAX_DELAY bounds:
    // 2000ms, then 4000ms, then 8000ms (capped at 10000ms).
    const delay = Math.min(
      CHANNEL_RETRY_BASE_DELAY * Math.pow(2, state.retryCount - 1),
      CHANNEL_RETRY_MAX_DELAY,
    );
    this._channelRetryTimers.set(
      channel,
      setTimeout(() => {
        this._channelRetryTimers.delete(channel);
        if (this._destroyed) return;
        if (!this.channels.has(channel)) return;
        this.send({ type: "subscribe", channels: [channel] });
      }, delay),
    );
  }

  private _clearChannelRetry(channel: string): void {
    const timer = this._channelRetryTimers.get(channel);
    if (timer !== undefined) {
      clearTimeout(timer);
      this._channelRetryTimers.delete(channel);
    }
  }

  private _clearAllChannelRetries(): void {
    for (const timer of this._channelRetryTimers.values()) {
      clearTimeout(timer);
    }
    this._channelRetryTimers.clear();
  }

  private _setState(state: CS): void {
    if (this._state !== state) {
      this._state = state;
      this._onStateChange?.(state);
    }
  }

  private _resubscribe(): void {
    this._clearAllChannelRetries();
    this.channels.resetStates();
    const channels = this.channels.snapshot();
    if (channels.length > 0) {
      this.send({ type: "subscribe", channels });
      for (const channel of channels) {
        this._emitChannelState(channel, this.channels.getChannelState(channel) ?? null);
      }
    }
  }

  private _startPing(): void {
    this._stopPing();
    this._pingTimer = setInterval(() => {
      if (Date.now() - this._lastReceivedAt >= STALE_TRANSPORT_MS) this.wake();
      else this.ping();
    }, 30_000);
  }

  private _stopPing(): void {
    if (this._pingTimer !== null) {
      clearInterval(this._pingTimer);
      this._pingTimer = null;
    }
  }

  private _scheduleReconnect(): void {
    if (this._destroyed) return;
    if (!this._config.autoReconnect) return;

    const delay = Math.min(
      (this._config.baseDelay ?? DEFAULT_BASE_DELAY) *
        Math.pow(2, Math.min(this._retryCount, 16)),
      this._config.maxDelay ?? DEFAULT_MAX_DELAY,
    );
    this._retryCount++;

    this._clearRetry();
    this._retryTimer = setTimeout(() => {
      this._retryTimer = null;
      if (!this._destroyed) {
        this.connect();
      }
    }, Math.floor(delay * (0.8 + Math.random() * 0.2)));
  }

  private _clearRetry(): void {
    if (this._retryTimer !== null) {
      clearTimeout(this._retryTimer);
      this._retryTimer = null;
    }
  }
}
