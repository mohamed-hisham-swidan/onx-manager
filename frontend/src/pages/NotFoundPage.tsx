import { Link, useNavigate } from "react-router-dom";
import { BrandLogo } from "@/components/brand/BrandLogo";
import { Button } from "@/components/ui/Button";

export function NotFoundPage() {
  const navigate = useNavigate();

  return (
    <div className="flex min-h-[60vh] items-center justify-center px-4 py-12">
      <div className="w-full max-w-md rounded-xl border border-border-subtle bg-surface-card p-8 text-center shadow-xs space-y-5">
        <div className="flex flex-col items-center gap-3">
          <BrandLogo variant="mark" size="md" aria-hidden />
          <span className="inline-flex items-center rounded-full border border-border-subtle bg-surface-muted px-2.5 py-0.5 font-mono text-xs font-semibold text-text-muted">
            404
          </span>
        </div>

        <div className="space-y-1.5">
          <h1 className="text-xl font-bold tracking-tight text-text-primary">
            Page not found
          </h1>
          <p className="text-sm text-text-muted">
            The route you requested does not exist or has been moved.
          </p>
        </div>

        <div className="flex flex-wrap items-center justify-center gap-2.5 pt-1">
          <Button
            type="button"
            variant="outline"
            size="sm"
            icon="chevron-left"
            onClick={() => navigate(-1)}
          >
            Go Back
          </Button>
          <Link
            to="/"
            className="inline-flex items-center justify-center rounded-lg bg-accent-primary px-4 py-2 text-xs font-medium text-accent-contrast-text transition-colors hover:bg-accent-hover active:bg-accent-active focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus"
          >
            Back to Dashboard
          </Link>
        </div>
      </div>
    </div>
  );
}
