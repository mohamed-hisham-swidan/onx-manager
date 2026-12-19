const OPERATION_TYPE_LABELS: Record<string, string> = {
  MERGE_BRANCH: "Merge Branch",
  CREATE_BRANCH: "Create Branch",
  START_SERVER: "Start Server",
  STOP_SERVER: "Stop Server",
  RESTART_SERVER: "Restart Server",
  DELETE_SERVER: "Delete Server",
  BACKUP_CREATE: "Create Backup",
  BACKUP_RESTORE: "Restore Backup",
  BACKUP_VERIFY: "Verify Backup",
  UPDATE_SERVER: "Update Server",
  GITHUB_SYNC: "GitHub Sync",
  MODPACK_INSTALL: "Modpack Install",
  SERVER_UPGRADE: "Server Upgrade",
  PREPARE_UPGRADE_TEST: "Prepare Upgrade Test",
  ROLLBACK_UPGRADE: "Rollback Upgrade",
  RUN_TEST: "Isolated Branch Test",
  CREATE_DATA_TEMPLATE: "Create Data Template",
  SERVER_CREATE: "Create Server",
  SERVER_IMPORT: "Import Server",
  SERVER_DELETE: "Delete Server",
  PLUGIN_INSTALL: "Install Plugin",
  MOD_INSTALL: "Install Mod",
  GENERIC: "Operation",
};

/** Human-readable label for a backend operation type; never leaks SCREAMING_SNAKE_CASE. */
export function formatOperationTypeLabel(type: string | null | undefined): string {
  const raw = (type ?? "").trim();
  if (!raw) return "Operation";
  const known = OPERATION_TYPE_LABELS[raw.toUpperCase()];
  if (known) return known;
  return raw
    .toLowerCase()
    .split(/[_\s]+/)
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}
