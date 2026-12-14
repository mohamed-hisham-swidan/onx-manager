export const DISMISSED_UPGRADE_OUTCOMES_KEY = "onx_dismissed_upgrade_outcomes_v1";

export function readDismissedUpgradeOutcomeIds(): Set<string> {
  try {
    if (typeof window === "undefined" || !window.localStorage) {
      return new Set();
    }
    const raw = window.localStorage.getItem(DISMISSED_UPGRADE_OUTCOMES_KEY);
    if (!raw) {
      return new Set();
    }
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) {
      return new Set();
    }
    return new Set(parsed.filter((id): id is string => typeof id === "string"));
  } catch {
    return new Set();
  }
}

export function writeDismissedUpgradeOutcomeId(upgradeId: string): void {
  if (!upgradeId) return;
  try {
    if (typeof window === "undefined" || !window.localStorage) {
      return;
    }
    const ids = readDismissedUpgradeOutcomeIds();
    ids.add(upgradeId);
    const trimmed = Array.from(ids).slice(-100);
    window.localStorage.setItem(
      DISMISSED_UPGRADE_OUTCOMES_KEY,
      JSON.stringify(trimmed),
    );
  } catch {
    // ignore storage errors
  }
}

export function isUpgradeOutcomeDismissed(
  dismissedIds: Set<string>,
  upgrade: { id: string; updated_at?: string | null } | null | undefined,
): boolean {
  if (!upgrade?.id) return false;
  if (dismissedIds.has(upgrade.id)) return true;
  if (upgrade.updated_at && dismissedIds.has(`${upgrade.id}:${upgrade.updated_at}`)) {
    return true;
  }
  return false;
}
