export function TransferProgressBar({
  label,
  progress,
}: {
  label: string;
  progress: number | null;
}) {
  const percent = progress !== null && Number.isFinite(progress)
    ? Math.round(Math.min(1, Math.max(0, progress)) * 100)
    : undefined;
  return (
    <div
      role="progressbar"
      aria-label={label}
      aria-valuenow={percent}
      className="h-2 w-full overflow-hidden rounded-full bg-surface-elevated"
    >
      <div
        className={`h-full rounded-full bg-accent-primary ${percent === undefined
          ? "motion-safe:animate-pulse"
          : "transition-[width] duration-200"}`}
        style={{ width: percent === undefined ? "35%" : `${percent}%` }}
      />
    </div>
  );
}
