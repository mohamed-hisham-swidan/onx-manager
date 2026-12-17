import { useCallback, useDeferredValue, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { useActiveScopeRef } from "@/server_manager/hooks/useActiveScopeRef";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createAuthenticatedApi, getServerFileDownloadUrl } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { useAuthStore } from "@/stores/authStore";
import { toast } from "@/stores/toastStore";
import { setFileDownloadDragData } from "@/utils/fileDrag";
import { useClipboard } from "@/hooks/useClipboard";
import { useFleetPermissions } from "@/server_manager/components/servers/serversUtils";
import { useBranchDraft, useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import type { FileContentResponse, FileItem, LiveStateWriteResponse } from "@/server_manager/types";
import type { UploadProgressState } from "./FilesToolbar";
import {
  clampSplitRatio,
  canDeleteFile,
  isPanelManagedPath,
  DEFAULT_FILES_SPLIT_RATIO,
  extractApiErrorMessage,
  isBinaryFile,
  isImageFile,
  joinRelativePath,
  readStoredSplitRatio,
  sortFileRows,
  toUnifiedFromLiveState,
  toUnifiedFromStandard,
  writeStoredSplitRatio,
  type SortDirection,
  type SortField,
  type UnifiedFileRow,
} from "./filesUtils";

export const FILES_PAGE_SIZE = 50;

export type FilesViewMode = "branch" | "live-state" | "logs";

export function useServerFilesController() {
  const { serverId } = useParams<{ serverId: string }>();
  const [searchParams, setSearchParams] = useSearchParams();
  const branchContext = useServerBranchContext();
  const permissions = useFleetPermissions();
  const { copy } = useClipboard();
  const queryClient = useQueryClient();
  const api = useMemo(() => createAuthenticatedApi(), []);
  const canDragDownload = useAuthStore((state) =>
    state.user?.auth_type === "cookie" ||
    (state.user?.auth_type === "local_zero_login" && window.onxDesktop?.isDesktop === true),
  );

  const canAccessFiles = serverId ? permissions.canFiles(serverId) : false;
  const canViewLogsOnly = Boolean(
    serverId && !canAccessFiles && (permissions.canViewLogs?.(serverId) ?? false),
  );
  const urlBranch = searchParams.get("branch") || undefined;
  const activeBranch = branchContext
    ? branchContext.gitBacked
      ? urlBranch || branchContext.branch
      : undefined
    : urlBranch;
  const readOnlyBranch = Boolean(
    activeBranch === "main" && branchContext?.isMainProtected === true,
  );
  const currentPath = searchParams.get("path") || "";
  const fileParam = searchParams.get("file") || searchParams.get("edit");
  const highlightParam = searchParams.get("highlight");
  const tabParam = searchParams.get("tab");
  const viewParam = searchParams.get("view") || searchParams.get("mode");
  const requestedViewMode: FilesViewMode =
    tabParam === "logs"
      ? "logs"
      : tabParam === "live-state" || viewParam === "live-state" || viewParam === "live_state"
        ? "live-state"
        : "branch";
  const viewMode: FilesViewMode = canViewLogsOnly ? "logs" : requestedViewMode;
  const isLiveState = viewMode === "live-state";
  const isLogsView = viewMode === "logs";
  const isNonMainLiveStateReadOnly = Boolean(isLiveState && activeBranch && activeBranch !== "main");
  const isAdvancedMode =
    branchContext?.serverMode === "simple"
      ? false
      : branchContext?.serverMode === "advanced" ||
        branchContext?.gitBacked === true ||
        isLiveState;
  const showViewSwitcher = !canViewLogsOnly;

  const [splitView, setSplitView] = useState(false);
  const [splitRatio, setSplitRatio] = useState<number>(() => readStoredSplitRatio());

  const updateSplitRatio = useCallback((next: number | ((prev: number) => number)) => {
    setSplitRatio((prev) => {
      const resolved = typeof next === "function" ? next(prev) : next;
      const clamped = clampSplitRatio(resolved);
      writeStoredSplitRatio(clamped);
      return clamped;
    });
  }, []);

  const resetSplitRatio = useCallback(() => {
    updateSplitRatio(DEFAULT_FILES_SPLIT_RATIO);
  }, [updateSplitRatio]);
  const [activeFileSource, setActiveFileSource] = useState<FilesViewMode>(viewMode);
  const [openedFileMeta, setOpenedFileMeta] = useState<{
    path: string;
    source: FilesViewMode;
    editable?: boolean | null;
    writable?: boolean;
  } | null>(null);
  const [pendingFileSwitch, setPendingFileSwitch] = useState<{
    row: Pick<FileItem, "name" | "path" | "is_dir" | "editable"> & { writable?: boolean };
    source: FilesViewMode;
  } | null>(null);
  const [pendingViewSwitch, setPendingViewSwitch] = useState<FilesViewMode | null>(null);
  const [editContent, setEditContent] = useState("");
  const [userEdited, setUserEdited] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [sortField, setSortField] = useState<SortField>("name");
  const [sortDirection, setSortDirection] = useState<SortDirection>("asc");
  const [currentPage, setCurrentPage] = useState(1);
  const [highlightedFilePath, setHighlightedFilePath] = useState<string | null>(null);
  const [prevHighlightKey, setPrevHighlightKey] = useState<string | null>(null);
  const [selectedPaths, setSelectedPaths] = useState<Set<string>>(new Set());
  const [fileToDelete, setFileToDeleteState] = useState<{
    row: UnifiedFileRow;
    serverId: string;
    branch?: string;
    currentPath: string;
    viewMode: FilesViewMode;
  } | null>(null);
  const [bulkDeleteTarget, setBulkDeleteTarget] = useState<{
    paths: string[];
    serverId: string;
    branch?: string;
    currentPath: string;
  } | null>(null);
  const [showNewFile, setShowNewFile] = useState(false);
  const [showNewFolder, setShowNewFolder] = useState(false);
  const [showCommitDialog, setShowCommitDialog] = useState(false);
  const [reloadCommand, setReloadCommand] = useState("");
  const [copiedPath, setCopiedPath] = useState(false);
  const [uploadProgress, setUploadProgress] = useState<UploadProgressState | null>(null);
  const [pendingOverwrite, setPendingOverwrite] = useState<{
    files: File[];
    collisions: string[];
    serverId: string;
    branch?: string;
    currentPath: string;
  } | null>(null);

  const setFileToDelete = useCallback(
    (row: UnifiedFileRow | null) => {
      if (!row || !serverId) {
        setFileToDeleteState(null);
        return;
      }
      setFileToDeleteState({
        row,
        serverId,
        branch: activeBranch,
        currentPath,
        viewMode,
      });
    },
    [serverId, activeBranch, currentPath, viewMode],
  );

  const setShowBulkDelete = useCallback(
    (open: boolean) => {
      if (!open || !serverId) {
        setBulkDeleteTarget(null);
        return;
      }
      setBulkDeleteTarget({
        paths: Array.from(selectedPaths),
        serverId,
        branch: activeBranch,
        currentPath,
      });
    },
    [serverId, activeBranch, currentPath, selectedPaths],
  );

  const [prevPath, setPrevPath] = useState(currentPath);
  if (currentPath !== prevPath) {
    setPrevPath(currentPath);
    setSelectedPaths(new Set());
    setHighlightedFilePath(null);
    setCurrentPage(1);
    setFileToDeleteState(null);
    setBulkDeleteTarget(null);
    setPendingOverwrite(null);
  }

  const [prevFileParam, setPrevFileParam] = useState<string | null>(fileParam);
  if (fileParam !== prevFileParam) {
    setPrevFileParam(fileParam);
    setUserEdited(false);
    setEditContent("");
    setReloadCommand("");
    if (fileParam && !splitView) {
      setActiveFileSource(viewMode);
    }
  }

  const [prevScopeKey, setPrevScopeKey] = useState(`${serverId ?? ""}::${activeBranch ?? ""}`);
  const currentScopeKey = `${serverId ?? ""}::${activeBranch ?? ""}`;
  if (currentScopeKey !== prevScopeKey) {
    setPrevScopeKey(currentScopeKey);
    // A highlight jump landing on this branch/path owns the page; resetting
    // here would clobber it when the highlight block below runs.
    if (!highlightParam) {
      setCurrentPage(1);
    }
  }

  const previousScopeRef = useRef(`${serverId ?? ""}::${activeBranch ?? ""}`);
  useEffect(() => {
    const scopeKey = `${serverId ?? ""}::${activeBranch ?? ""}`;
    if (previousScopeRef.current === scopeKey) return;
    previousScopeRef.current = scopeKey;
    setUserEdited(false);
    setEditContent("");
    setReloadCommand("");
    setOpenedFileMeta(null);
    setPendingFileSwitch(null);
    setPendingViewSwitch(null);
    setSelectedPaths(new Set());
    setFileToDeleteState(null);
    setBulkDeleteTarget(null);
    setPendingOverwrite(null);
    setShowNewFile(false);
    setShowNewFolder(false);
    setShowCommitDialog(false);
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      next.delete("file");
      next.delete("edit");
      return next;
    }, { replace: true });
  }, [serverId, activeBranch, setSearchParams]);

  const editingFile = useMemo<FileItem | null>(() => {
    if (!fileParam) return null;
    return { name: fileParam.split("/").pop() || fileParam, path: fileParam, is_dir: false, size: 0 };
  }, [fileParam]);

  const filesQuery = useQuery({
    queryKey: queryKeys.files.list(serverId!, currentPath, activeBranch),
    queryFn: () =>
      activeBranch
        ? api.listServerFiles(serverId!, currentPath, activeBranch)
        : api.listServerFiles(serverId!, currentPath),
    enabled: Boolean(serverId && canAccessFiles && !isLiveState && !isLogsView),
  });

  const liveStatePath = currentPath || "/";
  const liveStateQuery = useQuery({
    queryKey: queryKeys.files.liveStateList(serverId!, liveStatePath),
    queryFn: () => api.listLiveStateFiles(serverId!, liveStatePath),
    enabled: Boolean(serverId && canAccessFiles && isLiveState),
  });

  const logsQuery = useQuery({
    queryKey: queryKeys.files.logsList(serverId!, activeBranch),
    queryFn: () => api.listServerFiles(serverId!, "", activeBranch, "logs"),
    enabled: Boolean(serverId && (canAccessFiles || canViewLogsOnly) && isLogsView),
  });

  const activeEditorIsLiveState = activeFileSource === "live-state";
  const activeEditorIsLogs = activeFileSource === "logs";

  const matchedEditorRow = useMemo(() => {
    if (!editingFile || activeEditorIsLogs) return null;
    if (activeEditorIsLiveState) {
      const found = (liveStateQuery.data?.items ?? []).find(
        (item) => item.path === editingFile.path,
      );
      return found ? toUnifiedFromLiveState(found) : null;
    }
    const found = (filesQuery.data ?? []).find((item) => item.path === editingFile.path);
    return found ? toUnifiedFromStandard(found) : null;
  }, [
    editingFile,
    activeEditorIsLogs,
    activeEditorIsLiveState,
    liveStateQuery.data?.items,
    filesQuery.data,
  ]);

  const activeRowEditable =
    openedFileMeta &&
    openedFileMeta.path === editingFile?.path &&
    openedFileMeta.source === activeFileSource
      ? openedFileMeta.editable
      : matchedEditorRow?.editable;
  const activeRowWritable =
    openedFileMeta &&
    openedFileMeta.path === editingFile?.path &&
    openedFileMeta.source === activeFileSource
      ? openedFileMeta.writable
      : matchedEditorRow?.writable;
  const isRowReadOnly = activeRowEditable === false || activeRowWritable === false;

  const activeEditorReadOnly = activeEditorIsLogs
    ? true
    : activeEditorIsLiveState
      ? isNonMainLiveStateReadOnly || isRowReadOnly
        : readOnlyBranch || isRowReadOnly || Boolean(editingFile && isPanelManagedPath(editingFile.path));

  const isEditingImage = Boolean(
    editingFile && activeFileSource === "branch" && isImageFile(editingFile.name),
  );
  const fileContentQuery = useQuery<FileContentResponse>({
    queryKey: queryKeys.files.content(serverId!, editingFile?.path ?? "", activeBranch),
    queryFn: async () => {
      const res: FileContentResponse | string = activeBranch
        ? await api.readServerFileContent(serverId!, editingFile!.path, activeBranch)
        : await api.readServerFileContent(serverId!, editingFile!.path);
      return typeof res === "string" ? { path: editingFile!.path, content: res, is_binary: false } : res;
    },
    enabled: Boolean(
      serverId &&
        canAccessFiles &&
        editingFile &&
        activeFileSource === "branch" &&
        !isEditingImage,
    ),
  });

  const liveStateContentQuery = useQuery({
    queryKey: queryKeys.files.liveStateContent(serverId!, editingFile?.path ?? ""),
    queryFn: () => api.readLiveStateFileContent(serverId!, editingFile!.path),
    enabled: Boolean(serverId && canAccessFiles && editingFile && activeFileSource === "live-state"),
  });

  const logContentQuery = useQuery<FileContentResponse>({
    queryKey: queryKeys.files.logsContent(serverId!, editingFile?.path ?? "", activeBranch),
    queryFn: () => api.readServerFileContent(serverId!, editingFile!.path, activeBranch, "logs"),
    enabled: Boolean(
      serverId && (canAccessFiles || canViewLogsOnly) && editingFile && activeFileSource === "logs",
    ),
  });

  const savedContent = activeEditorIsLogs
    ? ""
    : activeEditorIsLiveState
      ? (liveStateContentQuery.data?.content ?? "")
      : (fileContentQuery.data?.content ?? "");
  const displayedContent = userEdited ? editContent : savedContent;
  const displayedContentRef = useRef(displayedContent);
  useLayoutEffect(() => {
    displayedContentRef.current = displayedContent;
  }, [displayedContent]);
  const isDirty = !activeEditorIsLogs && userEdited && editContent !== savedContent;
  useBranchDraft(isDirty && editingFile ? editingFile.path : null);
  const isBinary = activeFileSource === "branch" && fileContentQuery.data?.is_binary === true;

  const handleMutationError = (title: string, err: unknown) => {
    toast("error", title, extractApiErrorMessage(err, title));
  };

  const applySwitchView = (mode: FilesViewMode) => {
    setSearchQuery("");
    setCurrentPage(1);
    setSelectedPaths(new Set());
    setFileToDeleteState(null);
    setBulkDeleteTarget(null);
    setPendingOverwrite(null);
    if (!splitView) {
      setUserEdited(false);
      setEditContent("");
      setReloadCommand("");
      setOpenedFileMeta(null);
      setActiveFileSource(mode);
    }
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      if (mode === "logs") {
        next.set("tab", "logs");
        next.delete("view");
        next.delete("path");
      } else if (mode === "live-state") {
        next.set("view", "live-state");
        next.delete("tab");
      } else {
        next.delete("tab");
        next.delete("view");
      }
      next.delete("mode");
      if (!splitView) {
        next.delete("file");
        next.delete("edit");
      }
      return next;
    });
  };

  const switchView = (mode: FilesViewMode) => {
    if (mode === viewMode) return;
    if (!splitView && editingFile && isDirty && !activeEditorReadOnly) {
      setPendingViewSwitch(mode);
      return;
    }
    applySwitchView(mode);
  };

  const confirmViewSwitch = () => {
    if (!pendingViewSwitch) return;
    const mode = pendingViewSwitch;
    setPendingViewSwitch(null);
    applySwitchView(mode);
  };

  const cancelViewSwitch = () => {
    setPendingViewSwitch(null);
  };

  const updateCurrentPath = (newPath: string) => {
    setCurrentPage(1);
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      if (newPath) next.set("path", newPath);
      else next.delete("path");
      return next;
    });
  };

  const applyOpenFile = (
    row: Pick<FileItem, "name" | "path" | "editable"> & { writable?: boolean },
    source: FilesViewMode,
  ) => {
    setActiveFileSource(source);
    setOpenedFileMeta({
      path: row.path,
      source,
      editable: row.editable,
      writable: row.writable,
    });
    setUserEdited(false);
    setEditContent("");
    setReloadCommand("");
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      next.set("file", row.path);
      return next;
    });
  };

  const openFileEditor = (
    row: Pick<FileItem, "name" | "path" | "is_dir" | "editable"> & { writable?: boolean },
    sourceOverride?: FilesViewMode,
  ) => {
    const targetSource = sourceOverride ?? viewMode;
    if (editingFile && row.path === editingFile.path && targetSource === activeFileSource) {
      return;
    }
    if (
      editingFile &&
      isDirty &&
      !activeEditorReadOnly &&
      (row.path !== editingFile.path || targetSource !== activeFileSource)
    ) {
      setPendingFileSwitch({ row, source: targetSource });
      return;
    }
    applyOpenFile(row, targetSource);
  };

  const confirmFileSwitch = () => {
    if (!pendingFileSwitch) return;
    const { row, source } = pendingFileSwitch;
    setPendingFileSwitch(null);
    applyOpenFile(row, source);
  };

  const cancelFileSwitch = () => {
    setPendingFileSwitch(null);
  };

  const handleCloseEditor = () => {
    setUserEdited(false);
    setEditContent("");
    setReloadCommand("");
    setOpenedFileMeta(null);
    setPendingFileSwitch(null);
    setPendingViewSwitch(null);
    const closedSource = activeFileSource;
    setActiveFileSource(viewMode);
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      next.delete("file");
      next.delete("edit");
      if (
        !next.get("path") &&
        fileParam &&
        fileParam.includes("/") &&
        closedSource === viewMode &&
        closedSource !== "logs"
      ) {
        const parentDir = fileParam.substring(0, fileParam.lastIndexOf("/"));
        if (parentDir) next.set("path", parentDir);
      }
      return next;
    }, { replace: true });
  };

  const navigateToDirectory = (dirPath: string) => {
    setUserEdited(false);
    setEditContent("");
    setCurrentPage(1);
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      next.delete("file");
      next.delete("edit");
      if (dirPath) next.set("path", dirPath);
      else next.delete("path");
      return next;
    });
  };

  const scopeKey = JSON.stringify([serverId, activeBranch, currentPath, viewMode, activeFileSource, fileParam]);
  const activeScopeRef = useActiveScopeRef(scopeKey);
  const target = serverId ? { serverId, branch: activeBranch, currentPath, scopeKey } : null;
  type Target = { serverId: string; branch?: string; currentPath: string; scopeKey: string };
  type FileWrite = Target & { filePath: string; content: string };
  const invalidateList = ({ serverId, currentPath, branch }: Target) =>
    queryClient.invalidateQueries({ queryKey: queryKeys.files.list(serverId, currentPath, branch) });

  const deleteMutation = useMutation({
    mutationFn: (target: Target & { path: string }) =>
      target.branch
        ? api.deleteServerFile(target.serverId, target.path, target.branch)
        : api.deleteServerFile(target.serverId, target.path),
    onSuccess: (_data, target) => {
      void invalidateList(target);
      if (activeScopeRef.current !== target.scopeKey) return;
      toast("success", "Item deleted");
      setFileToDeleteState(null);
    },
    onError: (err) => handleMutationError("Failed to delete item", err),
  });

  const bulkDeleteMutation = useMutation({
    mutationFn: async (target: Target & { paths: string[] }) => {
      const succeeded: string[] = [];
      const failed: Array<{ path: string; reason: string }> = [];
      for (const p of target.paths) {
        try {
          if (target.branch) await api.deleteServerFile(target.serverId, p, target.branch);
          else await api.deleteServerFile(target.serverId, p);
          succeeded.push(p);
        } catch (err) {
          failed.push({ path: p, reason: extractApiErrorMessage(err, "Delete failed") });
        }
      }
      return { succeeded, failed };
    },
    onSuccess: ({ succeeded, failed }, target) => {
      void invalidateList(target);
      if (activeScopeRef.current !== target.scopeKey) return;
      if (succeeded.length > 0) {
        setSelectedPaths((prev) => {
          const next = new Set(prev);
          for (const p of succeeded) next.delete(p);
          return next;
        });
      }
      setBulkDeleteTarget(null);
      if (failed.length === 0) {
        toast("success", "Items deleted", `Successfully deleted ${succeeded.length} item(s).`);
      } else if (succeeded.length > 0) {
        const failedList = failed.map((f) => f.path.split("/").pop() || f.path).join(", ");
        toast(
          "error",
          "Partial delete completed",
          `Deleted ${succeeded.length} item(s). Failed (${failed.length}): ${failedList}. Failed items remain selected.`,
        );
      } else {
        const failedList = failed.map((f) => `${f.path.split("/").pop() || f.path}: ${f.reason}`).join("; ");
        toast("error", "Failed to delete selected items", failedList);
      }
    },
    onError: (err, target) => {
      void invalidateList(target);
      handleMutationError("Failed to delete selected items", err);
    },
  });

  const uploadBatchMutation = useMutation({
    mutationFn: async (target: { files: File[]; serverId: string; branch?: string; path: string }) => {
      for (let i = 0; i < target.files.length; i++) {
        const file = target.files[i];
        setUploadProgress({ current: i + 1, total: target.files.length, fileName: file.name });
        if (target.branch) await api.uploadServerFile(target.serverId, target.path, file, target.branch);
        else await api.uploadServerFile(target.serverId, target.path, file);
      }
      return target.files.length;
    },
    onSuccess: (count, target) => {
      toast("success", count === 1 ? "File uploaded" : `${count} files uploaded`);
      queryClient.invalidateQueries({
        queryKey: queryKeys.files.list(target.serverId, target.path, target.branch),
      });
    },
    onError: (err) => handleMutationError("Failed to upload file", err),
    onSettled: (_data, _err, target) => {
      setUploadProgress(null);
      if (target) {
        queryClient.invalidateQueries({
          queryKey: queryKeys.files.list(target.serverId, target.path, target.branch),
        });
      }
    },
  });

  const mkdirMutation = useMutation({
    mutationFn: ({ serverId, filePath, branch }: Target & { filePath: string }) =>
      branch
        ? api.mkdirServerDirectory(serverId, filePath, undefined, branch)
        : api.mkdirServerDirectory(serverId, filePath),
    onSuccess: (_, target) => {
      void invalidateList(target);
      if (activeScopeRef.current !== target.scopeKey) return;
      toast("success", "Folder created");
      setShowNewFolder(false);
    },
    onError: (err) => handleMutationError("Failed to create folder", err),
  });

  const newFileMutation = useMutation({
    mutationFn: ({ serverId, filePath, content, branch }: FileWrite) =>
      api.writeServerFileContent(serverId, filePath, content, branch, { createOnly: true }),
    onSuccess: (_, target) => {
      void invalidateList(target);
      if (activeScopeRef.current !== target.scopeKey) return;
      const fullPath = target.filePath;
      toast("success", "File created");
      setShowNewFile(false);
      const newFileRow = {
        name: fullPath.split("/").pop() || fullPath,
        path: fullPath,
        is_dir: false,
        editable: true,
      };
      if (splitView && editingFile && isDirty && !activeEditorReadOnly) {
        openFileEditor(newFileRow, "branch");
        return;
      }
      applyOpenFile(newFileRow, "branch");
    },
    onError: (err) => handleMutationError("Failed to create file", err),
  });

  const finishSave = (target: FileWrite, message: string) => {
    if (activeScopeRef.current !== target.scopeKey) return;
    if (displayedContentRef.current === target.content) setUserEdited(false);
    toast("success", message);
  };

  const saveMutation = useMutation({
    mutationKey: ["save-file", scopeKey],
    mutationFn: ({ serverId, branch, filePath, content }: FileWrite) =>
      branch
        ? api.writeServerFileContent(serverId, filePath, content, branch)
        : api.writeServerFileContent(serverId, filePath, content),
    onSuccess: (_, target) => {
      const { serverId, branch, filePath, content } = target;
      queryClient.setQueryData(queryKeys.files.content(serverId, filePath, branch), {
        path: filePath, content, is_binary: false,
      });
      void invalidateList(target);
      finishSave(target, `Saved ${filePath.split("/").pop()}`);
    },
    onError: (err) => handleMutationError("Failed to save file", err),
  });

  const liveStateSaveMutation = useMutation({
    mutationKey: ["save-live-state", scopeKey],
    mutationFn: ({ serverId, filePath, content, reloadCommand }: FileWrite & { reloadCommand: string }) =>
      api.writeLiveStateFileContent(serverId, {
        path: filePath, content, reload_command: reloadCommand || null,
      }),
    onSuccess: (res: LiveStateWriteResponse, target) => {
      const { serverId, filePath, content } = target;
      queryClient.setQueryData(queryKeys.files.liveStateContent(serverId, filePath), (prev: unknown) => ({
        ...(typeof prev === "object" && prev !== null ? prev : {}),
        server_id: serverId, path: filePath, content,
      }));
      finishSave(target, res.rcon_reloaded ? `Saved & reloaded (${res.reload_command})` : "Saved to live state");
    },
    onError: (err) => handleMutationError("Failed to save file", err),
  });

  const commitMutation = useMutation({
    mutationFn: ({ serverId, branch, message }: Target & { message: string }) =>
      api.createServerCommit(serverId, { message, branch_name: branch }),
    onSuccess: (result, target) => {
      void invalidateList(target);
      queryClient.invalidateQueries({ queryKey: queryKeys.versioning.branches(target.serverId) });
      if (activeScopeRef.current !== target.scopeKey) return;
      const commitId = typeof result.commit_id === "string" ? result.commit_id.slice(0, 12) : "new commit";
      const routed = Array.isArray(result.routed_to_cas) ? result.routed_to_cas.length : 0;
      const quarantined = Array.isArray(result.quarantined) ? result.quarantined.length : 0;
      const suffix = routed || quarantined ? ` · ${routed} routed to shared storage · ${quarantined} quarantined` : "";
      toast("success", "Changes committed", `${commitId} on ${target.branch ?? "main"}${suffix}`);
      setShowCommitDialog(false);
    },
    onError: (err) => handleMutationError("Failed to commit changes", err),
  });

  const handleDownload = async (
    file: Pick<FileItem, "name" | "path">,
    scopeOverride?: FilesViewMode,
  ) => {
    try {
      const effectiveScope = scopeOverride ?? viewMode;
      let blob: Blob;
      if (effectiveScope === "logs") {
        blob = await api.downloadServerFile(serverId!, file.path, activeBranch, "logs");
      } else if (effectiveScope === "live-state") {
        if (isBinaryFile(file.name)) {
          blob = await api.downloadServerFile(serverId!, file.path);
        } else {
          try {
            const liveContent = await api.readLiveStateFileContent(serverId!, file.path);
            blob = new Blob([liveContent.content], { type: "text/plain;charset=utf-8" });
          } catch {
            blob = await api.downloadServerFile(serverId!, file.path);
          }
        }
      } else {
        blob = activeBranch
          ? await api.downloadServerFile(serverId!, file.path, activeBranch)
          : await api.downloadServerFile(serverId!, file.path);
      }
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = file.name;
      document.body.appendChild(a);
      a.click();
      window.URL.revokeObjectURL(url);
      document.body.removeChild(a);
    } catch (err) {
      handleMutationError("Download failed", err);
    }
  };

  // Native downloads use the cookie or the isolated Local panel's capability.
  // Live Data returns JSON and cannot use the raw branch download route.
  const onDownloadDragStart = canDragDownload && serverId && !isLiveState
    ? (dataTransfer: DataTransfer, file: Pick<FileItem, "name" | "path">) => {
        const url = new URL(getServerFileDownloadUrl(serverId, file.path, activeBranch, isLogsView ? "logs" : undefined));
        if (window.onxDesktop?.isDesktop) url.searchParams.set("desktop_drag", "1");
        setFileDownloadDragData(dataTransfer, file.name, url.href);
      }
    : undefined;

  const dropBlockedReason = isLogsView
    ? "Logs & Crashes is read-only — file upload is disabled here."
    : isNonMainLiveStateReadOnly
      ? "Live Data is read-only on non-main branches. Switch to 'main' or open Configs on a working branch."
      : isLiveState
        ? "Drag-and-drop upload is disabled in Live Data. Edit files inline instead."
        : readOnlyBranch
          ? "Branch 'main' is protected in Advanced Mode. Switch to a working branch to upload files."
          : null;

  const handleUploadFiles = (selected: File[]) => {
    if (selected.length === 0 || !serverId) return;
    if (dropBlockedReason) {
      toast("error", "Upload disabled", dropBlockedReason);
      return;
    }
    const existingNames = new Set((filesQuery.data ?? []).map((f) => f.name));
    const collisions = selected.filter((f) => existingNames.has(f.name)).map((f) => f.name);
    if (collisions.length > 0) {
      setPendingOverwrite({
        files: selected,
        collisions,
        serverId,
        branch: activeBranch,
        currentPath,
      });
      return;
    }
    uploadBatchMutation.mutate({
      files: selected,
      serverId,
      branch: activeBranch,
      path: currentPath,
    });
  };

  const unifiedRows = useMemo<UnifiedFileRow[]>(() => {
    if (isLiveState) return (liveStateQuery.data?.items ?? []).map(toUnifiedFromLiveState);
    return (filesQuery.data ?? []).map(toUnifiedFromStandard);
  }, [isLiveState, liveStateQuery.data?.items, filesQuery.data]);

  const deferredSearchQuery = useDeferredValue(searchQuery);

  const filteredAndSorted = useMemo(() => {
    const q = deferredSearchQuery.trim().toLowerCase();
    const filtered = q ? unifiedRows.filter((f) => f.name.toLowerCase().includes(q)) : unifiedRows;
    return sortFileRows(filtered, sortField, sortDirection);
  }, [unifiedRows, deferredSearchQuery, sortField, sortDirection]);

  const totalPages = Math.max(1, Math.ceil(filteredAndSorted.length / FILES_PAGE_SIZE));
  const effectivePage = Math.min(currentPage, totalPages);

  const paginatedRows = useMemo(() => {
    if (filteredAndSorted.length <= FILES_PAGE_SIZE) return filteredAndSorted;
    const startIdx = (effectivePage - 1) * FILES_PAGE_SIZE;
    return filteredAndSorted.slice(startIdx, startIdx + FILES_PAGE_SIZE);
  }, [filteredAndSorted, effectivePage]);

  const highlightKey = highlightParam
    ? `${serverId ?? ""}::${currentPath}::${highlightParam}`
    : null;
  if (!highlightParam && prevHighlightKey !== null) {
    setPrevHighlightKey(null);
  }
  if (highlightParam && !isLogsView && highlightKey !== prevHighlightKey) {
    const activeSuccess = isLiveState ? liveStateQuery.isSuccess : filesQuery.isSuccess;
    if (activeSuccess) {
      setPrevHighlightKey(highlightKey);
      const target = highlightParam.toLowerCase();
      const index = filteredAndSorted.findIndex((row) => {
        const basename = row.name || row.path.split("/").pop() || "";
        return basename.toLowerCase() === target || row.path.toLowerCase() === target;
      });
      if (index >= 0) {
        setCurrentPage(Math.floor(index / FILES_PAGE_SIZE) + 1);
        setHighlightedFilePath(filteredAndSorted[index].path);
      }
    }
  }

  useEffect(() => {
    if (!highlightParam || isLogsView) return;
    const activeSuccess = isLiveState ? liveStateQuery.isSuccess : filesQuery.isSuccess;
    if (!activeSuccess) return;
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete("highlight");
        return next;
      },
      { replace: true },
    );
  }, [highlightParam, isLogsView, isLiveState, liveStateQuery.isSuccess, filesQuery.isSuccess, setSearchParams]);

  useEffect(() => {
    if (!highlightedFilePath) return;
    const timer = window.setTimeout(() => setHighlightedFilePath(null), 3500);
    const rowElement = Array.from(document.querySelectorAll("tr[data-file-path]")).find(
      (node) => node.getAttribute("data-file-path") === highlightedFilePath,
    );
    if (rowElement) {
      try {
        (rowElement as HTMLElement).scrollIntoView({ behavior: "smooth", block: "center" });
      } catch {
        // Scrolling is a progressive enhancement only.
      }
    }
    return () => window.clearTimeout(timer);
  }, [highlightedFilePath, paginatedRows]);

  const allSelectablePaths = useMemo(
    () => paginatedRows.filter((row) => canDeleteFile(row, activeBranch)).map((row) => row.path),
    [paginatedRows, activeBranch],
  );
  const isAllSelected = allSelectablePaths.length > 0 && allSelectablePaths.every((p) => selectedPaths.has(p));

  const pathParts = currentPath.split("/").filter(Boolean);
  const breadcrumbs = [
    { name: "root", path: "" },
    ...pathParts.map((part, idx) => ({ name: part, path: pathParts.slice(0, idx + 1).join("/") })),
  ];

  return {
    serverId,
    canAccessFiles,
    canViewLogsOnly,
    activeBranch,
    readOnlyBranch,
    currentPath,
    viewMode,
    isLiveState,
    isLogsView,
    isAdvancedMode,
    isNonMainLiveStateReadOnly,
    showViewSwitcher,
    splitView,
    setSplitView,
    splitRatio,
    updateSplitRatio,
    resetSplitRatio,
    activeFileSource,
    activeEditorIsLiveState,
    activeEditorIsLogs,
    activeEditorReadOnly,
    pendingFileSwitch,
    confirmFileSwitch,
    cancelFileSwitch,
    pendingViewSwitch,
    confirmViewSwitch,
    cancelViewSwitch,
    dropBlockedReason,
    editingFile,
    filesQuery,
    liveStateQuery,
    logsQuery,
    fileContentQuery,
    liveStateContentQuery,
    logContentQuery,
    displayedContent,
    isDirty,
    isBinary,
    searchQuery,
    setSearchQuery,
    sortField,
    setSortField,
    sortDirection,
    setSortDirection,
    currentPage: effectivePage,
    setCurrentPage,
    highlightedFilePath,
    selectedPaths,
    setSelectedPaths,
    allSelectablePaths,
    isAllSelected,
    paginatedRows,
    filteredAndSorted,
    breadcrumbs,
    fileToDelete,
    setFileToDelete,
    showBulkDelete: bulkDeleteTarget !== null,
    bulkDeleteTarget,
    setShowBulkDelete,
    showNewFile,
    setShowNewFile,
    showNewFolder,
    setShowNewFolder,
    showCommitDialog,
    setShowCommitDialog,
    reloadCommand,
    setReloadCommand,
    copiedPath,
    copyCurrentPath: () => {
      void copy(currentPath || "/", "Path copied to clipboard");
      setCopiedPath(true);
      setTimeout(() => setCopiedPath(false), 1800);
    },
    uploadProgress,
    pendingOverwrite,
    setPendingOverwrite,
    setEditContent,
    setUserEdited,
    switchView,
    updateCurrentPath,
    openFileEditor,
    handleCloseEditor,
    navigateToDirectory,
    handleDownload,
    onDownloadDragStart,
    handleUploadFiles,
    scopeKey,
    saveFile: () => {
      if (!target || !editingFile) return;
      const write = { ...target, filePath: editingFile.path, content: displayedContent };
      if (activeEditorIsLiveState) liveStateSaveMutation.mutate({ ...write, reloadCommand });
      else saveMutation.mutate(write);
    },
    createFile: (name: string, content: string) => {
      if (target) newFileMutation.mutate({ ...target, filePath: joinRelativePath(currentPath, name), content });
    },
    createFolder: (name: string) => {
      if (target) mkdirMutation.mutate({ ...target, filePath: joinRelativePath(currentPath, name) });
    },
    commitChanges: (message: string) => {
      if (target) commitMutation.mutate({ ...target, message });
    },
    deleteMutation,
    bulkDeleteMutation,
    uploadBatchMutation,
    mkdirMutation,
    newFileMutation,
    saveMutation,
    liveStateSaveMutation,
    commitMutation,
  };
}
