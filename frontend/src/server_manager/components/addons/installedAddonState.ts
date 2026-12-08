import { useState } from "react";
import type { ViewMode } from "@/components/ui/ViewModeToggle";
import type { PluginResponse } from "@/types";

export function useInstalledAddonViewMode(storageKey: string) {
  return useState<ViewMode>(() => {
    try {
      const saved = localStorage.getItem(storageKey);
      if (saved === "grid" || saved === "list") return saved;
    } catch {
      // The view remains usable when storage is unavailable.
    }
    return "grid";
  });
}

export function isInstalledAddonEnabled(addon: PluginResponse): boolean {
  if (addon.is_disabled_on_disk) return false;
  const status = (addon.status || "").toLowerCase();
  return status === "enabled" || status === "installed";
}
