import type { ServerMode } from "@/server_manager/types";
import { Icon } from "@/components/ui/Icon";

interface ServerModeChooserProps {
  value: ServerMode;
  onChange: (mode: ServerMode) => void;
  disabled?: boolean;
  advancedEnabled?: boolean;
}

export function ServerModeChooser({
  value,
  onChange,
  disabled = false,
  advancedEnabled = false,
}: ServerModeChooserProps) {
  const isSimple = value === "simple";
  const isAdvanced = value === "advanced";

  return (
    <div>
      <label className="block text-sm font-medium text-text-secondary mb-1">
        Server Mode
      </label>
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <button
          type="button"
          data-testid="server-mode-simple"
          onClick={() => onChange("simple")}
          aria-pressed={isSimple}
          disabled={disabled}
          className={`px-3.5 py-3 rounded-lg border text-left transition-colors cursor-pointer ${
            isSimple
              ? "border-accent-primary bg-accent-primary/10"
              : "border-border-default hover:border-accent-primary bg-surface-card"
          }`}
        >
          <div className="flex items-center justify-between">
            <span className="font-semibold text-sm text-text-primary">
              Simple
            </span>
            {isSimple && <Icon name="check" size={16} className="text-text-accent" />}
          </div>
          <div className="text-xs text-text-muted mt-0.5">
            Standard server folders with no extra setup. Recommended for most servers.
          </div>
        </button>

        {advancedEnabled && (
          <button
            type="button"
            data-testid="server-mode-advanced"
            onClick={() => onChange("advanced")}
            aria-pressed={isAdvanced}
            disabled={disabled}
            className={`px-3.5 py-3 rounded-lg border text-left transition-colors cursor-pointer ${
              isAdvanced
                ? "border-accent-primary bg-accent-primary/10"
                : "border-border-default hover:border-accent-primary bg-surface-card"
            }`}
          >
            <div className="flex items-center justify-between">
              <span className="font-semibold text-sm text-text-primary">
                Advanced
              </span>
              {isAdvanced && <Icon name="check" size={16} className="text-text-accent" />}
              <span className="text-[10px] bg-accent-primary/15 text-text-accent px-1.5 py-0.5 rounded font-medium border border-accent-primary/30">
                Git &amp; Versioning
              </span>
            </div>
            <div className="text-xs text-text-muted mt-0.5">
              Track configuration changes in Git and test them on separate branches.
            </div>
          </button>
        )}
      </div>
    </div>
  );
}
