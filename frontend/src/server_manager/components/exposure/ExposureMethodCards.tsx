import type { ReactNode } from "react";
import { BrandIcon, type BrandName } from "@/components/ui/BrandIcon";
import { Icon, type IconName } from "@/components/ui/Icon";

export type ExposureMethodCardIcon =
  | { kind: "brand"; name: BrandName }
  | { kind: "icon"; name: IconName }
  | { kind: "image"; src: string; alt: string };

export interface ExposureMethodCardItem {
  id: string;
  title: string;
  description: string;
  icon: ExposureMethodCardIcon;
  badge?: { label: string; className: string };
}

export interface ExposureMethodCardsProps {
  methods: readonly ExposureMethodCardItem[];
  selectedId: string;
  onSelect: (id: string) => void;
  disabled?: boolean;
  gridClassName?: string;
}

function renderMethodIcon(icon: ExposureMethodCardIcon): ReactNode {
  if (icon.kind === "brand") {
    return <BrandIcon name={icon.name} colored size={22} aria-label={icon.name} />;
  }
  if (icon.kind === "image") {
    return <img src={icon.src} alt={icon.alt} className="w-6 h-6 object-contain" />;
  }
  return <Icon name={icon.name} size={18} />;
}

export function ExposureMethodCards({
  methods,
  selectedId,
  onSelect,
  disabled = false,
  gridClassName = "grid grid-cols-1 gap-3 sm:grid-cols-2 2xl:grid-cols-4",
}: ExposureMethodCardsProps) {
  return (
    <div className={gridClassName}>
      {methods.map(({ id, title, description, icon, badge }) => {
        const selected = selectedId === id;
        return (
          <button
            key={id}
            type="button"
            disabled={disabled}
            aria-pressed={selected}
            onClick={() => onSelect(id)}
            className={`flex min-w-0 flex-col items-start gap-2 overflow-hidden rounded-xl border p-3.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus ${
              selected
                ? "border-accent-primary bg-accent-primary/10 shadow-xs"
                : "border-border-subtle bg-surface-page enabled:hover:border-border-hover enabled:hover:bg-surface-hover"
            } ${disabled ? "cursor-default" : "cursor-pointer"}`}
          >
            <span className="flex w-full items-start justify-between gap-2">
              <span
                className={`flex size-9 shrink-0 items-center justify-center rounded-lg ${
                  selected
                    ? "bg-accent-primary/12 text-text-accent"
                    : "bg-surface-muted text-text-secondary"
                }`}
              >
                {renderMethodIcon(icon)}
              </span>
              {selected && (
                <Icon name="check" size={15} className="mt-0.5 shrink-0 text-text-accent" />
              )}
            </span>
            <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="text-sm font-semibold text-text-primary">{title}</span>
              {badge && (
                <span
                  className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${badge.className}`}
                >
                  {badge.label}
                </span>
              )}
            </span>
            <span className="text-xs leading-relaxed text-text-muted">{description}</span>
          </button>
        );
      })}
    </div>
  );
}
