import { useEffect, useRef, useCallback } from "react";
import { WSClient } from "@/websocket/client";
import { WSHandler } from "@/websocket/handler";
import type { CacheUpdater } from "@/websocket/handler";
import { ConnectionState, type WSTicketProvider } from "@/websocket/types";
import { ApiError, createAuthenticatedApi } from "@/services/api";
import { useAuthStore } from "@/stores/authStore";
import { useWSStore } from "@/stores/wsStore";

interface UseWebSocketOptions {
  url: string;
  getTicket?: WSTicketProvider;
  onCacheUpdate?: CacheUpdater;
  onEvent?: (event: Record<string, unknown>) => void;
  onStateSync?: (events: Array<Record<string, unknown>>) => void;
  onConsole?: (serverId: string, lines: string[]) => void;
  autoConnect?: boolean;
  transportKey?: string | number;
  onConnected?: () => void;
}

/**
 * Module-level bridge to the single active WSClient.
 *
 * WebSocketManager owns the one and only WSClient (it must be a singleton —
 * two clients would open two connections). Other components (e.g.
 * ServerDetailPage) need to subscribe/unsubscribe scoped channels
 * (metrics:<serverId>) without creating a second connection, so they route
 * through these helpers, which delegate to whatever client useWebSocket has
 * registered. Pending subscriptions are retained so they survive client
 * recreations (e.g., Local -> credential transition while canConnect stays true).
 */
let activeSubscribe: ((channels: string[]) => void) | null = null;
let activeUnsubscribe: ((channels: string[]) => void) | null = null;
const registeredChannels = new Set<string>();

export function subscribeChannels(channels: string[]): void {
  for (const ch of channels) {
    registeredChannels.add(ch);
  }
  activeSubscribe?.(channels);
}

export function unsubscribeChannels(channels: string[]): void {
  for (const ch of channels) {
    registeredChannels.delete(ch);
  }
  activeUnsubscribe?.(channels);
}

export type ConsoleListener = (serverId: string, lines: string[]) => void;
const consoleListeners = new Set<ConsoleListener>();

export function registerConsoleListener(listener: ConsoleListener): () => void {
  consoleListeners.add(listener);
  return () => {
    consoleListeners.delete(listener);
  };
}

export function notifyConsoleListeners(serverId: string, lines: string[]): void {
  for (const listener of consoleListeners) {
    listener(serverId, lines);
  }
}

export function useConsoleStream(
  serverId: string | null | undefined,
  onLines: (lines: string[]) => void,
) {
  useEffect(() => {
    if (!serverId) return;
    const channel = `server:${serverId}:console`;
    subscribeChannels([channel]);
    const unregister = registerConsoleListener((incomingServerId, lines) => {
      if (incomingServerId === serverId) {
        onLines(lines);
      }
    });
    return () => {
      unregister();
      unsubscribeChannels([channel]);
    };
  }, [serverId, onLines]);
}

async function defaultTicketProvider(signal?: AbortSignal): Promise<string | null> {
  const api = createAuthenticatedApi();
  try {
    return (await api.getWsTicket(signal)).ticket;
  } catch (error) {
    const auth = useAuthStore.getState();
    if (!(error instanceof ApiError) || error.status !== 401 || auth.user?.auth_type !== "cookie") {
      throw error;
    }
    if (signal?.aborted || !await auth.refreshAuth() || signal?.aborted) return null;
    return (await api.getWsTicket(signal)).ticket;
  }
}

export function useWebSocket({
  url,
  getTicket,
  onCacheUpdate,
  onEvent,
  onStateSync,
  onConsole,
  autoConnect = true,
  transportKey,
  onConnected,
}: UseWebSocketOptions) {
  const setConnectionState = useWSStore((s) => s.setConnectionState);
  const setChannelState = useWSStore((s) => s.setChannelState);
  const removeChannelState = useWSStore((s) => s.removeChannelState);
  const setUnattributedRejection = useWSStore((s) => s.setUnattributedRejection);

  const clientRef = useRef<WSClient | null>(null);
  const handlerRef = useRef<WSHandler | null>(null);
  const desiredChannelsRef = useRef<Set<string>>(new Set());

  const callbacksRef = useRef({
    getTicket,
    onCacheUpdate,
    onEvent,
    onStateSync,
    onConsole,
    onConnected,
  });
  useEffect(() => {
    callbacksRef.current = { getTicket, onCacheUpdate, onEvent, onStateSync, onConsole, onConnected };
  }, [getTicket, onCacheUpdate, onEvent, onStateSync, onConsole, onConnected]);

  useEffect(() => {
    if (!autoConnect) return;

    const handler = new WSHandler({
      onCacheUpdate: (update) => callbacksRef.current.onCacheUpdate?.(update),
      onEvent: (event) => callbacksRef.current.onEvent?.(event),
      onStateSync: (events) => callbacksRef.current.onStateSync?.(events),
      onConsole: (serverId, lines) => {
        notifyConsoleListeners(serverId, lines);
        callbacksRef.current.onConsole?.(serverId, lines);
      },
    });
    handlerRef.current = handler;

    const client = new WSClient(
      {
        url,
        getTicket: (signal) => (callbacksRef.current.getTicket ?? defaultTicketProvider)(signal),
        refreshAuth: () => useAuthStore.getState().refreshAuth(),
        autoReconnect: true,
      },
      {
        onStateChange: (state) => {
          setConnectionState(state);
          if (state === ConnectionState.CONNECTED) {
            setUnattributedRejection(false);
            callbacksRef.current.onConnected?.();
          }
        },
        onChannelStateChange: (channel, channelState) => {
          if (channelState === null) {
            removeChannelState(channel);
          } else {
            setChannelState(channel, channelState);
          }
        },
      },
    );
    client.setUnattributedRejectionHandler(() => setUnattributedRejection(true));
    handler.attach(client);

    activeSubscribe = (channels) => client.subscribe(channels);
    activeUnsubscribe = (channels) => client.unsubscribe(channels);
    clientRef.current = client;

    // Replay any subscriptions registered before or across client transitions.
    const initialChannels = Array.from(
      new Set([...desiredChannelsRef.current, ...registeredChannels]),
    );
    if (initialChannels.length > 0) {
      client.subscribe(initialChannels);
    }

    client.connect();
    const wake = () => client.wake();
    const onVisibility = () => { if (document.visibilityState === "visible") wake(); };
    window.addEventListener("focus", wake);
    window.addEventListener("online", wake);
    document.addEventListener("visibilitychange", onVisibility);

    return () => {
      window.removeEventListener("focus", wake);
      window.removeEventListener("online", wake);
      document.removeEventListener("visibilitychange", onVisibility);
      activeSubscribe = null;
      activeUnsubscribe = null;
      client.disconnect();
      clientRef.current = null;
      handlerRef.current = null;
      useWSStore.setState({ channelStates: {}, unattributedRejection: false });
    };
  }, [url, autoConnect, transportKey, setConnectionState, setChannelState, removeChannelState, setUnattributedRejection]);

  const subscribe = useCallback((channels: string[]) => {
    for (const ch of channels) {
      desiredChannelsRef.current.add(ch);
    }
    clientRef.current?.subscribe(channels);
  }, []);

  const unsubscribe = useCallback((channels: string[]) => {
    for (const ch of channels) {
      desiredChannelsRef.current.delete(ch);
    }
    clientRef.current?.unsubscribe(channels);
  }, []);

  const send = useCallback((message: Parameters<WSClient["send"]>[0]) => {
    clientRef.current?.send(message);
  }, []);

  return { subscribe, unsubscribe, send };
}
