import React, { useEffect, useRef, useState } from "react";
import { Icon } from "./Icon";

export interface FullAreaDropOverlayProps {
  children: React.ReactNode;
  onDropFiles: (files: File[]) => void;
  disabled?: boolean;
  title?: string;
  description?: string;
  className?: string;
  containerTestId?: string;
  overlayTestId?: string;
}

function hasFilePayload(dataTransfer: DataTransfer | null | undefined): boolean {
  if (!dataTransfer) return false;
  if (dataTransfer.files && dataTransfer.files.length > 0) return true;
  if (dataTransfer.types) {
    return Array.from(dataTransfer.types).includes("Files");
  }
  return false;
}

/**
 * Full-area drag-and-drop wrapper that stays invisible during normal browsing
 * and illuminates the entire relative container when files are dragged over it.
 *
 * Uses absolute positioning inside a relative container to stay scoped to its
 * host surface and comply with the overlay design ratchet.
 */
export function FullAreaDropOverlay({
  children,
  onDropFiles,
  disabled = false,
  title = "Drop files to upload",
  description = "Release to upload files here.",
  className = "",
  containerTestId,
  overlayTestId = "full-area-drop-overlay",
}: FullAreaDropOverlayProps) {
  const [isDragging, setIsDragging] = useState(false);
  const dragDepthRef = useRef(0);

  useEffect(() => {
    if (disabled && (dragDepthRef.current > 0 || isDragging)) {
      dragDepthRef.current = 0;
      setIsDragging(false);
    }
  }, [disabled, isDragging]);

  const handleDragEnter = (e: React.DragEvent<HTMLDivElement>) => {
    if (disabled || !hasFilePayload(e.dataTransfer)) return;
    e.preventDefault();
    dragDepthRef.current += 1;
    if (!isDragging) {
      setIsDragging(true);
    }
  };

  const handleDragOver = (e: React.DragEvent<HTMLDivElement>) => {
    if (disabled || !hasFilePayload(e.dataTransfer)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
  };

  const handleDragLeave = (e: React.DragEvent<HTMLDivElement>) => {
    if (disabled) return;
    e.preventDefault();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) {
      setIsDragging(false);
    }
  };

  const handleDrop = (e: React.DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    dragDepthRef.current = 0;
    setIsDragging(false);
    if (disabled) return;
    const files = e.dataTransfer?.files ? Array.from(e.dataTransfer.files) : [];
    if (files.length > 0) {
      onDropFiles(files);
    }
  };

  return (
    <div
      data-testid={containerTestId}
      onDragEnter={handleDragEnter}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
      className={`relative ${className}`}
    >
      {children}

      {isDragging && !disabled && (
        <div
          data-testid={overlayTestId}
          aria-live="polite"
          className="pointer-events-none absolute inset-0 z-30 flex items-center justify-center rounded-xl border-2 border-dashed border-accent-primary bg-accent-primary/10 backdrop-blur-xs p-6 transition-opacity"
        >
          <div className="flex max-w-md flex-col items-center gap-2 rounded-xl border border-border-subtle bg-surface-card/95 px-6 py-5 text-center shadow-lg">
            <span className="flex h-11 w-11 items-center justify-center rounded-full bg-accent-primary/15 text-accent-primary">
              <Icon name="upload" size={22} />
            </span>
            <p className="text-sm font-semibold text-text-primary">{title}</p>
            {description && (
              <p className="text-xs text-text-secondary">{description}</p>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
