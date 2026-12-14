import { useState, useRef, useEffect, useMemo, useCallback, useDeferredValue, type ReactNode } from "react";
import { useActiveScopeRef } from "@/server_manager/hooks/useActiveScopeRef";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { useServerMetrics } from "@/server_manager/hooks/useServerMetrics";
import { useConsoleStream } from "@/hooks/useWebSocket";
import {
  useWSStore,
  useEffectiveConnectionState,
  useIsChannelDegraded,
} from "@/stores/wsStore";
import { ConnectionState } from "@/websocket/types";
import { useOperationStore } from "@/operations/stores/operationStore";
import { useClipboard } from "@/hooks/useClipboard";
import { toast } from "@/stores/toastStore";
import { isAttentionStatus, useAttentionAckStore } from "@/stores/attentionAckStore";
import {
  DEFAULT_CONSOLE_SCOPE_STATE,
  buildConsoleScopeKey,
  useConsoleUiStore,
} from "@/stores/consoleUiStore";
import { Icon } from "@/components/ui/Icon";
import { CrashReportViewerModal } from "./CrashReportViewerModal";
import {
  MAX_CONSOLE_LINES,
  getLevelTagClass,
  getLevelTextClass,
  mergeDeduplicatedLines,
  parseConsoleLine,
  stripAnsiAndMcFormatting,
  tokenizeConsoleLine,
} from "./console/consoleLogParser";
import { ConsoleToolbar } from "./console/ConsoleToolbar";
import { ConsoleCommandBar } from "./console/ConsoleCommandBar";

function useApi() {
  return createAuthenticatedApi();
}

const RECENT_CRASH_WINDOW_MS = 10 * 60 * 1000;

interface ServerConsoleProps {
  serverId: string;
  serverName?: string;
  branch?: string;
  serverStatus?: string;
  unprovisioned?: boolean;
  tps?: number | null;
  players?: number;
  maxPlayers?: number;
  provider?: string | null;
  host?: string | null;
  port?: number | null;
  compactHeader?: boolean;
  canConsole?: boolean;
  readOnly?: boolean;
  readOnlyBadge?: string;
  uptimeSeconds?: number | null;
  updatedAt?: string | null;
}

function renderHighlightedText(text: string, query: string): ReactNode {
  const trimmed = query.trim();
  if (!trimmed) return text;

  const lowerText = text.toLowerCase();
  const lowerQuery = trimmed.toLowerCase();
  const parts: ReactNode[] = [];
  let cursor = 0;
  let matchIdx = lowerText.indexOf(lowerQuery, cursor);
  let keyIdx = 0;

  while (matchIdx !== -1) {
    if (matchIdx > cursor) {
      parts.push(text.slice(cursor, matchIdx));
    }
    parts.push(
      <mark
        key={keyIdx++}
        className="bg-terminal-highlight-bg text-terminal-text rounded-xs px-0.5"
      >
        {text.slice(matchIdx, matchIdx + trimmed.length)}
      </mark>,
    );
    cursor = matchIdx + trimmed.length;
    matchIdx = lowerText.indexOf(lowerQuery, cursor);
  }

  if (cursor < text.length) {
    parts.push(text.slice(cursor));
  }

  return parts.length > 0 ? parts : text;
}

function isCrashRecent(
  timestamp: string | undefined,
  serverStatus: string | undefined,
  uptimeSeconds: number | null | undefined,
): boolean {
  if (serverStatus === "crashed") return true;
  if (!timestamp) return false;
  const parsed = Date.parse(timestamp);
  if (Number.isNaN(parsed)) return false;

  const now = Date.now();
  // If server is running healthy and has been up longer than the crash age, treat crash as historical
  if (serverStatus === "running" && typeof uptimeSeconds === "number" && uptimeSeconds > 0) {
    const startedAtMs = now - uptimeSeconds * 1000;
    if (parsed < startedAtMs) {
      return false;
    }
  }
  return now - parsed <= RECENT_CRASH_WINDOW_MS;
}

export function ServerConsole({
  serverId,
  serverName,
  branch,
  serverStatus,
  unprovisioned = false,
  tps,
  players,
  maxPlayers,
  provider,
  host,
  port,
  compactHeader = false,
  canConsole = true,
  readOnly = false,
  readOnlyBadge,
  uptimeSeconds,
  updatedAt,
}: ServerConsoleProps) {
  const isBranchMode = Boolean(branch && branch !== "main");
  const displayAddress = !compactHeader && host ? (port ? `${host}:${port}` : host) : null;
  const api = useApi();
  const queryClient = useQueryClient();
  const { copy } = useClipboard();

  const containerRef = useRef<HTMLDivElement>(null);
  const consoleScopeKey = buildConsoleScopeKey(serverId, branch);
  const activeScopeRef = useActiveScopeRef(consoleScopeKey);
  const scopeState = useConsoleUiStore(
    (s) => s.scopes[consoleScopeKey] ?? DEFAULT_CONSOLE_SCOPE_STATE,
  );
  const {
    clearedCount,
    searchQuery,
    levelFilter,
    commandHistory,
    followLog,
    showIsoTimestamps,
    streamedLines,
  } = scopeState;
  const setClearedCount = useConsoleUiStore((s) => s.setClearedCount);
  const setSearchQueryStore = useConsoleUiStore((s) => s.setSearchQuery);
  const setLevelFilterStore = useConsoleUiStore((s) => s.setLevelFilter);
  const pushCommandHistory = useConsoleUiStore((s) => s.pushCommandHistory);
  const setFollowLogStore = useConsoleUiStore((s) => s.setFollowLog);
  const toggleFollowLogStore = useConsoleUiStore((s) => s.toggleFollowLog);
  const toggleIsoTimestampsStore = useConsoleUiStore((s) => s.toggleIsoTimestamps);
  const appendStreamedLines = useConsoleUiStore((s) => s.appendStreamedLines);
  const mergeStreamedLines = useConsoleUiStore((s) => s.mergeStreamedLines);
  const resetForBoot = useConsoleUiStore((s) => s.resetForBoot);
  const [isCrashModalOpen, setIsCrashModalOpen] = useState(false);

  const isWsConnected = useWSStore((s) => s.connected);
  const connectionState = useWSStore((s) => s.connectionState);
  const effectiveConnectionState = useEffectiveConnectionState();
  const isConsoleChannelDegraded = useIsChannelDegraded(`server:${serverId}:console`);
  const operations = useOperationStore((s) => s.operations);
  const hasActiveHealthGateUpgrade = useMemo(() => {
    const targetBranch = isBranchMode ? branch : "main";
    return Object.values(operations).some((op) => {
      if (op.type !== "SERVER_UPGRADE" || op.target_id !== serverId) {
        return false;
      }
      if (
        op.status === "COMPLETED" ||
        op.status === "FAILED" ||
        op.status === "CANCELLED" ||
        op.status === "TIMED_OUT"
      ) {
        return false;
      }
      const hgStep = op.steps?.find((step) => step.step_id === "HEALTH_GATE");
      const hgActive =
        op.current_step_id === "HEALTH_GATE" ||
        Boolean(
          hgStep &&
            (hgStep.status === "IN_PROGRESS" ||
              (hgStep.status as string) === "RUNNING"),
        );
      if (!hgActive) return false;
      if (isBranchMode) {
        const opBranch =
          (typeof hgStep?.context?.branch === "string" && hgStep.context.branch) ||
          (typeof op.metadata?.branch === "string" && op.metadata.branch) ||
          null;
        return opBranch === targetBranch;
      }
      const opTargetsMain = op.metadata?.targets_main !== false;
      return opTargetsMain;
    });
  }, [operations, serverId, isBranchMode, branch]);
  const isBooting =
    serverStatus === "starting" ||
    serverStatus === "upgrading" ||
    hasActiveHealthGateUpgrade;
  const isRunning = serverStatus === "running" || isBooting;

  // Fetch initial console history (with offline fallback on disk).
  // Keep a short 1.5s safety poll while booting with 0 visible lines so early
  // boot stdout across a container swap is never stranded blank.
  const { data: history, refetch: refetchHistory } = useQuery({
    queryKey: queryKeys.console.history(serverId, branch),
    queryFn: async () => {
      if (unprovisioned) return { lines: [] as string[] };
      try {
        const tail = await api.getServerConsole(serverId, 200, branch);
        const previous = queryClient.getQueryData<{ lines: string[] }>(queryKeys.console.history(serverId, branch));
        if (!previous?.lines.length || (!clearedCount && previous.lines.length <= 200)) return tail;
        return { ...tail, lines: mergeDeduplicatedLines(previous.lines, tail.lines, previous.lines.length + tail.lines.length) };
      } catch (err) {
        if (isBranchMode && isBooting) {
          return { lines: [] as string[] };
        }
        throw err;
      }
    },
    refetchInterval: (query) => {
      const historyCount = query.state.data?.lines?.length ?? 0;
      const hasVisibleLines = streamedLines.length > 0 || historyCount > 0;
      if (isBranchMode) return isRunning ? 2500 : false;
      if (!isRunning) {
        return false;
      }
      if (isBooting && !hasVisibleLines) {
        return 1500;
      }
      if (isWsConnected && !isConsoleChannelDegraded) {
        return false;
      }
      return 3000;
    },
  });

  // Merge newly fetched HTTP tail lines without wiping existing live/command lines.
  const syncMissedTail = useCallback(async () => {
    const result = await refetchHistory();
    const fetched = result.data?.lines;
    if (fetched && fetched.length > 0) {
      mergeStreamedLines(consoleScopeKey, fetched);
    }
  }, [refetchHistory, consoleScopeKey, mergeStreamedLines]);

  // Reconnect re-tail: backfill missed lines on WS reconnect without wiping buffer
  const prevConnectionStateRef = useRef(connectionState);
  useEffect(() => {
    const prev = prevConnectionStateRef.current;
    if (
      (prev === ConnectionState.RECONNECTING || prev === ConnectionState.DISCONNECTED) &&
      connectionState === ConnectionState.CONNECTED
    ) {
      void syncMissedTail();
    }
    prevConnectionStateRef.current = connectionState;
  }, [connectionState, syncMissedTail]);

  const acknowledgeAttention = useAttentionAckStore((s) => s.acknowledge);
  const clearAttention = useAttentionAckStore((s) => s.clearServer);

  // Dismiss the dashboard attention notification when the console displays an active crash/attention state
  useEffect(() => {
    if (!serverId || isBranchMode || !serverStatus) return;
    if (isAttentionStatus(serverStatus)) {
      acknowledgeAttention(serverId, serverStatus, updatedAt ?? "");
    } else if (serverStatus === "starting" || serverStatus === "running") {
      clearAttention(serverId);
    }
  }, [serverId, isBranchMode, serverStatus, updatedAt, acknowledgeAttention, clearAttention]);

  // Refresh server status and console tail immediately when HEALTH_GATE starts
  const prevHealthGateRef = useRef(hasActiveHealthGateUpgrade);
  useEffect(() => {
    const prev = prevHealthGateRef.current;
    prevHealthGateRef.current = hasActiveHealthGateUpgrade;
    if (!prev && hasActiveHealthGateUpgrade) {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.servers.detail(serverId),
      });
      void refetchHistory();
    }
  }, [hasActiveHealthGateUpgrade, queryClient, serverId, refetchHistory]);

  // Clear stale crash/offline console lines immediately when server transitions into starting
  const sessionRequest = useRef(0);
  const prevServerStatusRef = useRef({ scopeKey: consoleScopeKey, status: serverStatus });
  useEffect(() => {
    const { scopeKey, status: prev } = prevServerStatusRef.current;
    prevServerStatusRef.current = { scopeKey: consoleScopeKey, status: serverStatus };
    if (scopeKey !== consoleScopeKey) return;
    const wasInactive = prev === "crashed" || prev === "stopped" || prev === "created";
    if (wasInactive && serverStatus === "starting") {
      sessionRequest.current++;
      resetForBoot(consoleScopeKey);
      queryClient.setQueryData(queryKeys.console.history(serverId, branch), { lines: [] });
      void refetchHistory();
    }
  }, [serverStatus, serverId, branch, consoleScopeKey, resetForBoot, queryClient, refetchHistory]);

  // Tab visibility re-tail: merge missed tail lines without clearing existing live lines
  useEffect(() => {
    function handleVisibilityChange() {
      if (document.visibilityState === "visible") {
        void syncMissedTail();
      }
    }
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, [syncMissedTail]);

  // Fetch recent crash reports
  const { data: crashReports, isLoading: isLoadingCrashes } = useQuery({
    queryKey: queryKeys.console.crashReports(serverId),
    queryFn: () => api.getServerCrashReports(serverId, 5),
    enabled: !isBranchMode,
  });

  // Subscribe to WebSocket console stream (main runtime only)
  const handleIncomingLines = useCallback(
    (lines: string[]) => {
      if (!lines.length) return;
      // De-duplicate overlap with already-buffered lines (reconnect / backfill replays).
      mergeStreamedLines(consoleScopeKey, lines);
    },
    [consoleScopeKey, mergeStreamedLines],
  );

  useConsoleStream(isBranchMode ? null : serverId, handleIncomingLines);

  const { data: metrics } = useServerMetrics(compactHeader || isBranchMode ? "" : serverId);
  const latestMetric =
    !compactHeader && !isBranchMode && metrics?.length
      ? metrics.reduce((latest, m) => (m.timestamp > latest.timestamp ? m : latest))
      : undefined;

  const rawTps = tps !== undefined ? tps : latestMetric?.tps;
  const liveTps = !isBranchMode && isRunning && rawTps != null ? rawTps : null;

  const rawPlayers = players !== undefined ? players : latestMetric?.players;
  const livePlayers = !isBranchMode && isRunning && rawPlayers != null ? rawPlayers : null;

  const sendCommand = useMutation({
    mutationKey: ["command", consoleScopeKey],
    mutationFn: ({ command, serverId, branch }: { command: string; serverId: string; branch?: string; scopeKey: string }) =>
      branch
        ? api.sendServerCommand(serverId, { command }, branch)
        : api.sendServerCommand(serverId, { command }),
    onSuccess: (data, { command, scopeKey }) => {
      if (activeScopeRef.current !== scopeKey) return;
      const rawOutput = typeof data?.output === "string" ? data.output : "";
      const responseLines = rawOutput
        .replace(/\r\n/g, "\n")
        .split("\n")
        .map((line) => stripAnsiAndMcFormatting(line).trimEnd())
        .filter((line) => line.length > 0);
      appendStreamedLines(consoleScopeKey, [`> ${command}`, ...responseLines]);
      if (followLog && containerRef.current) {
        containerRef.current.scrollTop = containerRef.current.scrollHeight;
      }
    },
    onError: (err, { command, scopeKey }) => {
      if (activeScopeRef.current !== scopeKey) return;
      const msg = err instanceof Error ? err.message : "Failed to execute command";
      appendStreamedLines(consoleScopeKey, [`> ${command}`, `[ERROR] ${msg}`]);
      if (followLog && containerRef.current) {
        containerRef.current.scrollTop = containerRef.current.scrollHeight;
      }
    },
  });

  const allLines = useMemo(() => {
    if (unprovisioned) return [];
    const historyLines = history?.lines ?? [];
    return mergeDeduplicatedLines(historyLines, streamedLines, Math.max(MAX_CONSOLE_LINES, historyLines.length + streamedLines.length));
  }, [history?.lines, streamedLines, unprovisioned]);

  // Clamp clearedCount safely if a new boot / smaller history replaces allLines
  const effectiveClearedCount = clearedCount > allLines.length ? 0 : clearedCount;
  useEffect(() => {
    if (history !== undefined && clearedCount > allLines.length) {
      setClearedCount(consoleScopeKey, 0);
    }
  }, [history, clearedCount, allLines.length, consoleScopeKey, setClearedCount]);

  const rawLines = useMemo(
    () => (effectiveClearedCount > 0 ? allLines.slice(effectiveClearedCount) : allLines),
    [allLines, effectiveClearedCount],
  );

  const parsedLines = useMemo(
    () => rawLines.map((raw, idx) => parseConsoleLine(raw, idx)),
    [rawLines],
  );

  const levelCounts = useMemo(() => {
    let info = 0;
    let warn = 0;
    let error = 0;
    for (const entry of parsedLines) {
      if (entry.level === "info") info++;
      else if (entry.level === "warn") warn++;
      else if (entry.level === "error") error++;
    }
    return { all: parsedLines.length, info, warn, error };
  }, [parsedLines]);

  const deferredSearchQuery = useDeferredValue(searchQuery);

  const filterLinesForQuery = useCallback(
    (queryText: string) => {
      const query = queryText.trim().toLowerCase();
      return parsedLines.filter((entry) => {
        if (levelFilter !== "all" && entry.level !== levelFilter) {
          return false;
        }
        if (!query) return true;
        const text = showIsoTimestamps ? entry.clean : entry.display;
        return text.toLowerCase().includes(query);
      });
    },
    [parsedLines, levelFilter, showIsoTimestamps],
  );

  // Apply level filter and search filter
  const filteredLines = useMemo(
    () => filterLinesForQuery(deferredSearchQuery),
    [filterLinesForQuery, deferredSearchQuery],
  );

  // Auto-scroll when followLog is enabled
  useEffect(() => {
    if (!followLog) return;
    const container = containerRef.current;
    if (!container) return;
    container.scrollTop = container.scrollHeight;
  }, [filteredLines, followLog]);

  // A width change (e.g. toggling Vitals) can rewrap the same lines.
  useEffect(() => {
    const viewport = containerRef.current;
    if (!followLog || !viewport || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      viewport.scrollTop = viewport.scrollHeight;
    });
    observer.observe(viewport);
    return () => observer.disconnect();
  }, [followLog]);

  // Firefox can forward wheel input to the page when a gesture starts at a log boundary.
  useEffect(() => {
    const viewport = containerRef.current;
    if (!viewport) return;
    const keepWheelInLogs = (event: WheelEvent) => {
      if (event.ctrlKey || event.shiftKey || !event.deltaY) return;
      const limit = viewport.scrollHeight - viewport.clientHeight;
      if (limit <= 0) return;
      if (event.deltaY > 0 ? viewport.scrollTop >= limit - 1 : viewport.scrollTop <= 0) {
        event.preventDefault();
      }
    };
    viewport.addEventListener("wheel", keepWheelInLogs, { passive: false });
    return () => viewport.removeEventListener("wheel", keepWheelInLogs);
  }, []);

  const handleScroll = () => {
    const el = containerRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (distanceFromBottom > 40 && followLog) {
      setFollowLogStore(consoleScopeKey, false);
    } else if (distanceFromBottom <= 8 && !followLog) {
      setFollowLogStore(consoleScopeKey, true);
    }
  };

  const handleJumpToLatest = () => {
    setFollowLogStore(consoleScopeKey, true);
    if (containerRef.current) {
      containerRef.current.scrollTop = containerRef.current.scrollHeight;
    }
  };

  const handleSendCommand = (cmd: string) => {
    if (readOnly) return;
    pushCommandHistory(consoleScopeKey, cmd);
    sendCommand.mutate({ command: cmd, serverId, branch, scopeKey: consoleScopeKey });
  };

  const handleClear = () => {
    sessionRequest.current++;
    setClearedCount(consoleScopeKey, allLines.length);
  };

  const handleShowAllLogs = async () => {
    setClearedCount(consoleScopeKey, 0);
    setSearchQueryStore(consoleScopeKey, "");
    setLevelFilterStore(consoleScopeKey, "all");
    const key = queryKeys.console.history(serverId, branch);
    const request = ++sessionRequest.current;
    const before = queryClient.getQueryData(key);
    try {
      const session = await api.getServerConsole(serverId, 10000, branch, true);
      if (!session.lines.length || request !== sessionRequest.current) return;
      const current = queryClient.getQueryData<{ lines: string[] }>(key);
      // Polling may have advanced the tail during a long session download.
      const tail = current && current !== before ? current.lines.slice(-200) : [];
      queryClient.setQueryData(key, {
        ...session,
        lines: mergeDeduplicatedLines(session.lines, tail, session.lines.length + tail.length),
      });
    } catch {
      toast("error", "Could not refresh logs", "Showing the history already received.");
    }
  };

  const handleCopyLogs = () => {
    const liveFiltered = filterLinesForQuery(searchQuery);
    if (liveFiltered.length === 0) return;
    const content = liveFiltered
      .map((line) => (showIsoTimestamps ? line.clean : line.display))
      .join("\n");
    const isFiltered = Boolean(searchQuery.trim() || levelFilter !== "all");
    const count = liveFiltered.length;
    const unit = count === 1 ? "line" : "lines";
    const toastMessage = isFiltered
      ? `Copied ${count} filtered log ${unit}`
      : `Copied ${count} log ${unit}`;
    void copy(content, toastMessage);
  };

  const handleDownloadLogs = () => {
    const liveFiltered = filterLinesForQuery(searchQuery);
    if (liveFiltered.length === 0) return;
    const content = liveFiltered
      .map((line) => (showIsoTimestamps ? line.clean : line.display))
      .join("\n");
    const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    const safeName = (serverName || serverId).replace(/[^a-zA-Z0-9_-]+/g, "-");
    link.href = url;
    link.download = `${safeName}-console.log`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  };

  const hasCrashReports = Boolean(crashReports && crashReports.length > 0);
  const latestCrash = hasCrashReports ? crashReports![0] : null;
  const showLoudCrashBanner =
    Boolean(latestCrash) &&
    isCrashRecent(latestCrash?.timestamp, serverStatus, uptimeSeconds);

  return (
    <div
      data-testid="server-console-container"
      className="flex flex-col min-w-0 min-h-[220px] h-[var(--console-height,clamp(360px,calc(100dvh-22rem),600px))]"
    >
      {showLoudCrashBanner && latestCrash && (
        <div data-testid="crash-alert-banner" role="alert" className="notice-danger mb-3 flex flex-wrap items-center gap-2">
          <Icon name="alert" size={15} />
          <div className="min-w-0 flex-1">
            <strong className="text-text-primary">Crash Detected:</strong>{" "}
            {latestCrash.failure_code.replaceAll("_", " ").toLowerCase()}
            {latestCrash.blamed_mod && (
              <span data-testid="crash-banner-blamed-mod"> · Possible cause: {latestCrash.blamed_mod}</span>
            )}
            {latestCrash.suggested_remediation && <span> — {latestCrash.suggested_remediation}</span>}
          </div>
          <button
            type="button"
            data-testid="crash-banner-view-btn"
            onClick={() => setIsCrashModalOpen(true)}
            className="rounded-md border border-border-default px-2.5 py-1 font-semibold text-text-primary hover:bg-surface-hover cursor-pointer"
          >
            View Crash Report
          </button>
        </div>
      )}

      {/* Terminal Frame */}
      <div className="flex flex-col flex-1 min-h-0 bg-terminal-bg text-terminal-text font-mono text-xs rounded-xl border border-terminal-border overflow-hidden mb-3">
        <ConsoleToolbar
          serverId={serverId}
          isRunning={isRunning}
          isBooting={isBooting}
          isBranchMode={isBranchMode}
          branch={branch}
          readOnlyBadge={readOnlyBadge}
          compactHeader={compactHeader}
          port={port}
          provider={provider}
          displayAddress={displayAddress}
          liveTps={liveTps}
          livePlayers={livePlayers}
          maxPlayers={maxPlayers}
          effectiveConnectionState={effectiveConnectionState}
          isConsoleChannelDegraded={isConsoleChannelDegraded}
          crashReportCount={crashReports?.length ?? 0}
          onOpenCrashReports={() => setIsCrashModalOpen(true)}
          searchQuery={searchQuery}
          onSearchChange={(q) => setSearchQueryStore(consoleScopeKey, q)}
          matchCount={filteredLines.length}
          levelFilter={levelFilter}
          onLevelFilterChange={(level) => setLevelFilterStore(consoleScopeKey, level)}
          levelCounts={levelCounts}
          showIsoTimestamps={showIsoTimestamps}
          onToggleIsoTimestamps={() => toggleIsoTimestampsStore(consoleScopeKey)}
          followLog={followLog}
          onToggleFollowLog={() => {
            const next = !followLog;
            toggleFollowLogStore(consoleScopeKey);
            if (next && containerRef.current) {
              containerRef.current.scrollTop = containerRef.current.scrollHeight;
            }
          }}
          hasLines={parsedLines.length > 0}
          onCopyLogs={handleCopyLogs}
          onDownloadLogs={handleDownloadLogs}
          onClearLogs={handleClear}
          onShowAllLogs={handleShowAllLogs}
        />

        {/* Responsive Viewport with Floating Jump-to-Latest Pill */}
        <div className="relative flex-1 min-h-0 flex flex-col">
          <div
            ref={containerRef}
            onScroll={handleScroll}
            data-testid="console-output-viewport"
            className="flex-1 min-h-0 overflow-y-auto overscroll-y-contain p-3 space-y-0.5 select-text leading-relaxed"
          >
            {unprovisioned ? (
              <p className="text-terminal-muted font-sans">Ready to start. Choose a data template or start with a fresh world.</p>
            ) : filteredLines.length === 0 ? (
              <p className="text-terminal-muted font-sans">
                {searchQuery || levelFilter !== "all"
                  ? "No logs matching your active filter."
                  : isBooting
                    ? "Container is starting — attaching to live console output..."
                    : isBranchMode && serverStatus === "stopped"
                      ? "Container stopped. Start to resume this world."
                      : "No console output yet."}
              </p>
            ) : (
              filteredLines.map((entry) => {
                const text = showIsoTimestamps ? entry.clean : entry.display;
                const tokens = tokenizeConsoleLine(text, entry.level);
                const messageClass = getLevelTextClass(entry.level, tokens.isMilestone);
                return (
                  <div
                    key={entry.id}
                    data-log-level={entry.level}
                    title={entry.isoTimestamp ? `Timestamp: ${entry.isoTimestamp}` : undefined}
                    className="whitespace-pre-wrap break-words text-terminal-text"
                  >
                    {tokens.isoPrefix && (
                      <span data-log-token="iso" className="text-terminal-timestamp">
                        {renderHighlightedText(tokens.isoPrefix, deferredSearchQuery)}
                      </span>
                    )}
                    {tokens.commandPrompt && (
                      <span data-log-token="prompt" className="text-terminal-info font-bold">
                        {tokens.commandPrompt}
                      </span>
                    )}
                    {tokens.headerPrefix && (
                      <span data-log-token="timestamp" className="text-terminal-timestamp">
                        {renderHighlightedText(tokens.headerPrefix, deferredSearchQuery)}
                      </span>
                    )}
                    {tokens.levelTag && (
                      <span data-log-token="level" className={getLevelTagClass(tokens.levelTag)}>
                        {renderHighlightedText(tokens.levelTag, deferredSearchQuery)}
                      </span>
                    )}
                    {tokens.headerSuffix && (
                      <span data-log-token="header-close" className="text-terminal-timestamp">
                        {renderHighlightedText(tokens.headerSuffix, deferredSearchQuery)}
                      </span>
                    )}
                    {tokens.sourceTag && (
                      <>
                        <span data-log-token="source" className="text-terminal-source font-medium">
                          {renderHighlightedText(tokens.sourceTag, deferredSearchQuery)}
                        </span>
                        {tokens.sourceSeparator}
                      </>
                    )}
                    {tokens.message && (
                      <span data-log-token="message" className={messageClass}>
                        {renderHighlightedText(tokens.message, deferredSearchQuery)}
                      </span>
                    )}
                  </div>
                );
              })
            )}
          </div>

          {!followLog && filteredLines.length > 0 && (
            <button
              type="button"
              data-testid="console-jump-latest-btn"
              onClick={handleJumpToLatest}
              className="absolute bottom-3 right-4 inline-flex items-center gap-1.5 rounded-full border border-terminal-border bg-terminal-surface px-3 py-1.5 text-[11px] font-sans font-semibold text-terminal-text shadow-md hover:border-terminal-info hover:text-terminal-info transition-colors cursor-pointer"
            >
              <Icon name="chevron-down" size={12} />
              <span>Jump to latest</span>
            </button>
          )}
        </div>
      </div>

      {/* Command Bar with History & Quick Chips */}
      <ConsoleCommandBar
        onSend={handleSendCommand}
        isSending={sendCommand.isPending}
        isRunning={isRunning}
        canConsole={canConsole}
        readOnly={readOnly}
        commandHistory={commandHistory}
      />

      {/* Crash Report Modal */}
      <CrashReportViewerModal
        isOpen={isCrashModalOpen}
        onClose={() => setIsCrashModalOpen(false)}
        reports={crashReports ?? []}
        isLoading={isLoadingCrashes}
        serverName={serverName || serverId}
      />
    </div>
  );
}
