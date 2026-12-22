import { Icon } from "@/components/ui/Icon";
import {
  WINDOWS_DEFERRED_MESSAGE,
  WindowsDeferredHint,
} from "@/components/ui/WindowsDeferredHint";
import { getPlatformInfo } from "@/server_manager/data/platforms";
import type { SoftwareInfo } from "@/server_manager/types";

interface SoftwareStepProps {
  softwareList: SoftwareInfo[];
  selected: string;
  modpackSelected?: boolean;
  modpackDisabled?: boolean;
  onSelect: (type: string) => void;
  onSelectModpack?: () => void;
}

export function SoftwareStep({
  softwareList,
  selected,
  modpackSelected = false,
  modpackDisabled = false,
  onSelect,
  onSelectModpack,
}: SoftwareStepProps) {
  return (
    <div>
      <h3 className="text-lg font-semibold text-text-primary mb-4">Choose Server Software</h3>
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        {softwareList.map((sw) => {
          const platform = getPlatformInfo(sw.type);
          const isSelected = !modpackSelected && selected === sw.type;

          return (
            <button
              type="button"
              key={sw.type}
              onClick={() => onSelect(sw.type)}
              aria-pressed={isSelected}
              className={`text-left p-4 rounded-xl border transition-colors cursor-pointer ${
                isSelected
                  ? "border-accent-primary bg-accent-primary/15 shadow-xs"
                  : "border-border-subtle hover:border-border-hover bg-surface-card"
              }`}
            >
              <div className="flex items-start gap-3">
                <span
                  className="mt-0.5 flex h-11 w-11 shrink-0 items-center justify-center rounded-lg"
                  style={{ backgroundColor: `${platform.color}22`, color: platform.color }}
                >
                  <Icon name={platform.icon} size={24} />
                </span>
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-semibold text-text-primary">{sw.name}</span>
                  {isSelected && <Icon name="check" size={16} className="text-text-accent" />} 
                  </div>
                  <div className="text-[.90625rem] text-text-secondary mt-1">
                    {platform.description ?? sw.description}
                  </div>
                </div>
              </div>
            </button>
          );
        })}

        {onSelectModpack && (
          <div className="sm:col-span-2 flex flex-wrap items-center gap-2">
            <button
              type="button"
              data-testid="software-card-modpack"
              disabled={modpackDisabled}
              title={modpackDisabled ? WINDOWS_DEFERRED_MESSAGE : undefined}
              onClick={() => {
                if (!modpackDisabled) onSelectModpack();
              }}
              aria-pressed={modpackSelected}
              className={`flex-1 min-w-0 text-left p-4 rounded-xl border transition-colors ${
                modpackDisabled
                  ? "border-border-subtle bg-surface-card opacity-60 cursor-not-allowed"
                  : modpackSelected
                    ? "border-accent-primary bg-accent-primary/15 shadow-xs cursor-pointer"
                    : "border-border-subtle hover:border-border-hover bg-surface-card cursor-pointer"
              }`}
            >
              <div className="flex items-start gap-3">
                <span className="mt-0.5 flex h-11 w-11 shrink-0 items-center justify-center rounded-lg bg-accent-primary/15 text-text-accent">
                  <Icon name="modrinth" size={24} />
                </span>
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-semibold text-text-primary">Modpack</span>
                    {modpackSelected && !modpackDisabled && (
                      <Icon name="check" size={16} className="text-text-accent" />
                    )}
                  </div>
                  <div className="text-[.90625rem] text-text-secondary mt-1">
                    Pick a Modrinth modpack or upload a local .mrpack / CurseForge .zip.
                  </div>
                </div>
              </div>
            </button>
            {modpackDisabled && (
              <WindowsDeferredHint
                feature="Modpacks"
                testId="create-modpack-windows-hint"
              />
            )}
          </div>
        )}
      </div>
    </div>
  );
}
