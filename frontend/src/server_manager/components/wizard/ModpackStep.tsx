import { Icon } from "@/components/ui/Icon";
import { LoaderBadge } from "@/components/ui/LoaderBadge";
import {
  ModpackSourcePicker,
  type ModpackSourceSelection,
} from "@/server_manager/components/p55/ModpackSourcePicker";
import { formatBytes } from "@/server_manager/utils/format";
import { isSupportedModpackTarget } from "@/server_manager/utils/parseLocalModpackPreview";
import type { SelectedWizardModpack } from "./types";

interface ModpackStepProps {
  selectedModpack: SelectedWizardModpack | null;
  onSelectModpack: (modpack: SelectedWizardModpack | null) => void;
  onNext: () => void;
  onBack: () => void;
}

const FALLBACK_LOADERS = [
  { value: "fabric", label: "Fabric" },
  { value: "neoforge", label: "NeoForge" },
  { value: "forge", label: "Forge" },
  { value: "quilt", label: "Quilt" },
] as const;

export function ModpackStep({
  selectedModpack,
  onSelectModpack,
  onNext,
  onBack,
}: ModpackStepProps) {
  function handlePickerSelect(selection: ModpackSourceSelection) {
    if (selection.source === "modrinth") {
      onSelectModpack({
        source: "modrinth",
        projectId: selection.projectId,
        versionId: selection.versionId,
        title: selection.title,
        versionNumber: selection.versionNumber,
        iconUrl: selection.iconUrl,
        loader: selection.loader ?? "",
        minecraftVersion: selection.minecraftVersion ?? "",
      });
      return;
    }
    const baseName = selection.file.name.replace(/\.(mrpack|zip)$/i, "");
    onSelectModpack({
      source: "file",
      file: selection.file,
      title: selection.preview.name || baseName || selection.file.name,
      format: selection.preview.format,
      loader: selection.preview.loader ?? "",
      minecraftVersion: selection.preview.minecraftVersion ?? "",
    });
  }

  const supportCheck = selectedModpack
    ? isSupportedModpackTarget(selectedModpack.loader, selectedModpack.minecraftVersion)
    : { supported: true };

  const needsFallbackMetadata = Boolean(
    selectedModpack && (!selectedModpack.loader || !selectedModpack.minecraftVersion),
  );

  const canContinue = Boolean(
    selectedModpack &&
      selectedModpack.loader.trim() &&
      selectedModpack.minecraftVersion.trim() &&
      supportCheck.supported,
  );

  return (
    <div className="space-y-5">
      <div>
        <h3 className="text-lg font-semibold text-text-primary">Choose Modpack</h3>
        <p className="mt-1 text-xs text-text-muted">
          Select a modpack from Modrinth or drop a local .mrpack / CurseForge .zip. Loader and
          Minecraft version are detected automatically.
        </p>
      </div>

      <ModpackSourcePicker
        defaultTab={selectedModpack?.source === "file" ? "file" : "modrinth"}
        selectedModrinthVersionId={
          selectedModpack?.source === "modrinth" ? selectedModpack.versionId : null
        }
        selectedFile={selectedModpack?.source === "file" ? selectedModpack.file : null}
        onSelect={handlePickerSelect}
        onSourceChange={() => onSelectModpack(null)}
      />

      {selectedModpack && (
        <div
          data-testid="selected-modpack-summary"
          className="rounded-xl border border-accent-primary/40 bg-accent-primary/5 p-4 space-y-3"
        >
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="flex items-center gap-3 min-w-0">
              {selectedModpack.source === "modrinth" && selectedModpack.iconUrl ? (
                <img
                  src={selectedModpack.iconUrl}
                  alt=""
                  className="h-10 w-10 shrink-0 rounded-lg object-cover bg-surface-elevated"
                />
              ) : (
                <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-accent-primary/15 text-text-accent">
                  <Icon
                    name={selectedModpack.source === "modrinth" ? "modrinth" : "upload"}
                    size={18}
                  />
                </div>
              )}
              <div className="min-w-0">
                <div className="text-sm font-semibold text-text-primary wrap-anywhere">
                  {selectedModpack.title}
                </div>
                <div className="text-xs text-text-muted wrap-anywhere">
                  {selectedModpack.source === "modrinth"
                    ? `Modrinth · v${selectedModpack.versionNumber}`
                    : `Local file · ${selectedModpack.file.name} (${formatBytes(selectedModpack.file.size)})`}
                </div>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {selectedModpack.loader && <LoaderBadge loader={selectedModpack.loader} />}
              {selectedModpack.minecraftVersion && (
                <span className="rounded-md border border-border-default bg-surface-card px-2 py-0.5 font-mono text-xs font-medium text-text-primary">
                  MC {selectedModpack.minecraftVersion}
                </span>
              )}
            </div>
          </div>

          {needsFallbackMetadata && (
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-2 border-t border-border-subtle">
              <label className="space-y-1 text-xs">
                <span className="font-medium text-text-secondary">Mod Loader</span>
                <select
                  aria-label="Fallback Mod Loader"
                  data-testid="modpack-fallback-loader-select"
                  value={selectedModpack.loader}
                  onChange={(e) =>
                    onSelectModpack({
                      ...selectedModpack,
                      loader: e.target.value,
                    })
                  }
                  className="w-full rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary focus:outline-none focus:ring-2 focus:ring-accent-primary"
                >
                  <option value="">Select loader…</option>
                  {FALLBACK_LOADERS.map((ldr) => (
                    <option key={ldr.value} value={ldr.value}>
                      {ldr.label}
                    </option>
                  ))}
                </select>
              </label>
              <label className="space-y-1 text-xs">
                <span className="font-medium text-text-secondary">Minecraft Version</span>
                <input
                  type="text"
                  aria-label="Fallback Minecraft Version"
                  data-testid="modpack-fallback-mc-input"
                  value={selectedModpack.minecraftVersion}
                  onChange={(e) =>
                    onSelectModpack({
                      ...selectedModpack,
                      minecraftVersion: e.target.value,
                    })
                  }
                  placeholder="e.g. 1.21.1"
                  className="w-full rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary placeholder:text-text-muted focus:outline-none focus:ring-2 focus:ring-accent-primary"
                />
              </label>
            </div>
          )}

          {!supportCheck.supported && (
            <p
              role="alert"
              data-testid="modpack-unsupported-target-warning"
              className="text-xs text-status-warning"
            >
              {supportCheck.reason ?? "Forge 1.17.1–1.20.1 is supported"}
            </p>
          )}
        </div>
      )}

      {!selectedModpack && <p className="text-sm text-text-secondary">Select a pack version or a local archive to continue.</p>}
      <div className="flex items-center justify-between pt-2">
        <button
          type="button"
          onClick={onBack}
          className="text-sm text-text-accent hover:underline cursor-pointer"
        >
          Back
        </button>
        <button
          type="button"
          data-testid="modpack-step-continue-btn"
          disabled={!canContinue}
          onClick={onNext}
          className="rounded-lg bg-accent-primary px-5 py-2 text-sm font-semibold text-accent-contrast-text hover:bg-accent-hover transition-colors shadow-xs cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
        >
          Continue
        </button>
      </div>
    </div>
  );
}
