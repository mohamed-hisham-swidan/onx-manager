import { create } from "zustand";
import {
  MAX_CONSOLE_LINES,
  mergeDeduplicatedLines,
  type ConsoleLevelFilter,
} from "@/server_manager/components/console/consoleLogParser";

const MAX_COMMAND_HISTORY = 50;

export interface ConsoleScopeUiState {
  clearedCount: number;
  searchQuery: string;
  levelFilter: ConsoleLevelFilter;
  commandHistory: string[];
  followLog: boolean;
  showIsoTimestamps: boolean;
  streamedLines: string[];
}

export const DEFAULT_CONSOLE_SCOPE_STATE: ConsoleScopeUiState = {
  clearedCount: 0,
  searchQuery: "",
  levelFilter: "all",
  commandHistory: [],
  followLog: true,
  showIsoTimestamps: false,
  streamedLines: [],
};

export function buildConsoleScopeKey(serverId: string, branch?: string): string {
  return `${serverId}:${branch && branch !== "main" ? branch : "main"}`;
}

interface ConsoleUiStoreState {
  scopes: Record<string, ConsoleScopeUiState>;
  setClearedCount: (scopeKey: string, count: number) => void;
  setSearchQuery: (scopeKey: string, query: string) => void;
  setLevelFilter: (scopeKey: string, level: ConsoleLevelFilter) => void;
  pushCommandHistory: (scopeKey: string, command: string) => void;
  setFollowLog: (scopeKey: string, follow: boolean) => void;
  toggleFollowLog: (scopeKey: string) => void;
  toggleIsoTimestamps: (scopeKey: string) => void;
  setStreamedLines: (scopeKey: string, lines: string[]) => void;
  appendStreamedLines: (scopeKey: string, lines: string[]) => void;
  mergeStreamedLines: (scopeKey: string, lines: string[]) => void;
  resetForBoot: (scopeKey: string) => void;
  resetAll: () => void;
}

function getOrDefault(
  scopes: Record<string, ConsoleScopeUiState>,
  scopeKey: string,
): ConsoleScopeUiState {
  return scopes[scopeKey] ?? DEFAULT_CONSOLE_SCOPE_STATE;
}

export const useConsoleUiStore = create<ConsoleUiStoreState>((set) => ({
  scopes: {},

  setClearedCount: (scopeKey, count) =>
    set((state) => {
      const prev = getOrDefault(state.scopes, scopeKey);
      const safeCount = Math.max(0, Math.floor(count));
      if (prev.clearedCount === safeCount) return state;
      return {
        scopes: {
          ...state.scopes,
          [scopeKey]: { ...prev, clearedCount: safeCount },
        },
      };
    }),

  setSearchQuery: (scopeKey, query) =>
    set((state) => {
      const prev = getOrDefault(state.scopes, scopeKey);
      if (prev.searchQuery === query) return state;
      return {
        scopes: {
          ...state.scopes,
          [scopeKey]: { ...prev, searchQuery: query },
        },
      };
    }),

  setLevelFilter: (scopeKey, level) =>
    set((state) => {
      const prev = getOrDefault(state.scopes, scopeKey);
      if (prev.levelFilter === level) return state;
      return {
        scopes: {
          ...state.scopes,
          [scopeKey]: { ...prev, levelFilter: level },
        },
      };
    }),

  pushCommandHistory: (scopeKey, command) =>
    set((state) => {
      const prev = getOrDefault(state.scopes, scopeKey);
      const nextHistory = [...prev.commandHistory, command].slice(-MAX_COMMAND_HISTORY);
      return {
        scopes: {
          ...state.scopes,
          [scopeKey]: { ...prev, commandHistory: nextHistory },
        },
      };
    }),

  setFollowLog: (scopeKey, follow) =>
    set((state) => {
      const prev = getOrDefault(state.scopes, scopeKey);
      if (prev.followLog === follow) return state;
      return {
        scopes: {
          ...state.scopes,
          [scopeKey]: { ...prev, followLog: follow },
        },
      };
    }),

  toggleFollowLog: (scopeKey) =>
    set((state) => {
      const prev = getOrDefault(state.scopes, scopeKey);
      return {
        scopes: {
          ...state.scopes,
          [scopeKey]: { ...prev, followLog: !prev.followLog },
        },
      };
    }),

  toggleIsoTimestamps: (scopeKey) =>
    set((state) => {
      const prev = getOrDefault(state.scopes, scopeKey);
      return {
        scopes: {
          ...state.scopes,
          [scopeKey]: { ...prev, showIsoTimestamps: !prev.showIsoTimestamps },
        },
      };
    }),

  setStreamedLines: (scopeKey, lines) =>
    set((state) => {
      const prev = getOrDefault(state.scopes, scopeKey);
      return {
        scopes: {
          ...state.scopes,
          [scopeKey]: {
            ...prev,
            streamedLines: lines.slice(-MAX_CONSOLE_LINES),
          },
        },
      };
    }),

  appendStreamedLines: (scopeKey, lines) =>
    set((state) => {
      if (lines.length === 0) return state;
      const prev = getOrDefault(state.scopes, scopeKey);
      return {
        scopes: {
          ...state.scopes,
          [scopeKey]: {
            ...prev,
            streamedLines: [...prev.streamedLines, ...lines].slice(-MAX_CONSOLE_LINES),
            clearedCount: Math.max(0, prev.clearedCount - Math.max(0,
              prev.streamedLines.length + lines.length - MAX_CONSOLE_LINES,
            )),
          },
        },
      };
    }),

  mergeStreamedLines: (scopeKey, lines) =>
    set((state) => {
      if (lines.length === 0) return state;
      const prev = getOrDefault(state.scopes, scopeKey);
      const merged = mergeDeduplicatedLines(prev.streamedLines, lines,
        prev.streamedLines.length + lines.length);
      if (merged === prev.streamedLines) return state;
      const dropped = Math.max(0, merged.length - MAX_CONSOLE_LINES);
      return {
        scopes: {
          ...state.scopes,
          [scopeKey]: {
            ...prev,
            streamedLines: dropped ? merged.slice(dropped) : merged,
            clearedCount: Math.max(0, prev.clearedCount - dropped),
          },
        },
      };
    }),

  resetForBoot: (scopeKey) =>
    set((state) => {
      const prev = getOrDefault(state.scopes, scopeKey);
      return {
        scopes: {
          ...state.scopes,
          [scopeKey]: {
            ...prev,
            streamedLines: [],
            clearedCount: 0,
            followLog: true,
          },
        },
      };
    }),

  resetAll: () => set({ scopes: {} }),
}));
