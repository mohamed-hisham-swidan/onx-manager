interface MemoryPresetsProps {
  presets: readonly { label: string; min: number; max: number }[];
  minimum: number | "";
  maximum: number | "";
  ceiling?: number;
  disabled?: boolean;
  onApply: (min: number, max: number) => void;
}

export function MemoryPresets({ presets, minimum, maximum, ceiling, disabled, onApply }: MemoryPresetsProps) {
  const unavailable = ceiling === undefined ? -1 : presets.findIndex((preset) => preset.max > ceiling);
  const options = presets.map(({ label, min, max }) => {
    const selected = minimum === min && maximum === max;
    return (
      <button
        key={label}
        type="button"
        aria-pressed={selected}
        title={`Minimum ${min} MB · Maximum ${max} MB`}
        disabled={disabled || (ceiling !== undefined && max > ceiling)}
        onClick={() => onApply(min, max)}
        className={`rounded-lg border px-3 py-1.5 text-xs font-semibold transition-colors disabled:cursor-not-allowed ${
          selected ? "border-accent-primary bg-accent-primary text-accent-contrast-text"
            : "border-border-subtle bg-surface-muted text-text-secondary enabled:hover:bg-surface-hover disabled:text-text-muted"
        }`}
      >
        {label}
      </button>
    );
  });
  return (
    <div className="space-y-2">
      <p className="text-sm text-text-secondary">A preset sets both heap limits. Edit either value for a custom allocation.</p>
      <div className="flex flex-wrap gap-2">{unavailable < 0 ? options : options.slice(0, unavailable)}</div>
      {unavailable >= 0 && (
        <details className="text-sm text-text-secondary">
          <summary className="cursor-pointer">Unavailable presets exceed the host limit of {ceiling} MB</summary>
          <div className="mt-2 flex flex-wrap gap-2">{options.slice(unavailable)}</div>
        </details>
      )}
    </div>
  );
}
