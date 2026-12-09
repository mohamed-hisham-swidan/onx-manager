import React, { useCallback, useEffect, useRef, useState } from "react";
import { hasUploadFilePayload } from "@/utils/fileDrag";
import { Icon } from "./Icon";

export interface FullAreaDropOverlayProps {
  children: React.ReactNode;
  onDropFiles: (files: File[]) => void;
  disabled?: boolean;
  scope?: "container" | "window";
  title?: string;
  description?: string;
  className?: string;
  containerTestId?: string;
  overlayTestId?: string;
}

/**
 * Full-area drag-and-drop wrapper that stays invisible during normal browsing
 * and illuminates the entire relative container when files are dragged over it.
 *
 * Container scope is the default; window scope also accepts drops outside the
 * page content, such as over the sidebar.
 */
export function FullAreaDropOverlay({
  children,
  onDropFiles,
  disabled = false,
  scope = "container",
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

  const resetDrag = useCallback(() => {
    dragDepthRef.current = 0;
    setIsDragging(false);
  }, []);

  const handleDragEnter = useCallback((e: DragEvent | React.DragEvent<HTMLDivElement>) => {
    if (disabled || !hasUploadFilePayload(e.dataTransfer)) return;
    e.preventDefault();
    if (++dragDepthRef.current === 1) setIsDragging(true);
  }, [disabled]);

  const handleDragOver = useCallback((e: DragEvent | React.DragEvent<HTMLDivElement>) => {
    if (!e.dataTransfer || !hasUploadFilePayload(e.dataTransfer)) return;
    if (disabled && scope === "container") return;
    e.preventDefault();
    e.dataTransfer.dropEffect = disabled ? "none" : "copy";
  }, [disabled, scope]);

  const handleDragLeave = useCallback((e: DragEvent | React.DragEvent<HTMLDivElement>) => {
    if (dragDepthRef.current === 0) return;
    e.preventDefault();
    if (--dragDepthRef.current === 0) setIsDragging(false);
  }, []);

  const handleDrop = useCallback((e: DragEvent | React.DragEvent<HTMLDivElement>) => {
    if (!hasUploadFilePayload(e.dataTransfer)) return;
    e.preventDefault();
    resetDrag();
    if (!disabled && e.dataTransfer?.files.length) {
      onDropFiles(Array.from(e.dataTransfer.files));
    }
  }, [disabled, onDropFiles, resetDrag]);

  useEffect(() => {
    if (scope !== "window") return;
    window.addEventListener("dragenter", handleDragEnter, true);
    window.addEventListener("dragleave", handleDragLeave, true);
    window.addEventListener("dragover", handleDragOver);
    window.addEventListener("drop", resetDrag, true);
    window.addEventListener("drop", handleDrop);
    return () => {
      window.removeEventListener("dragenter", handleDragEnter, true);
      window.removeEventListener("dragleave", handleDragLeave, true);
      window.removeEventListener("dragover", handleDragOver);
      window.removeEventListener("drop", resetDrag, true);
      window.removeEventListener("drop", handleDrop);
    };
  }, [scope, handleDragEnter, handleDragLeave, handleDragOver, handleDrop, resetDrag]);

  return (
    <div
      data-testid={containerTestId}
      onDragEnter={scope === "container" ? handleDragEnter : undefined}
      onDragOver={scope === "container" ? handleDragOver : undefined}
      onDragLeave={scope === "container" ? handleDragLeave : undefined}
      onDrop={scope === "container" ? handleDrop : undefined}
      className={`relative ${className}`}
    >
      {children}

      {isDragging && !disabled && (
        <div
          data-testid={overlayTestId}
          aria-live="polite"
          className={`pointer-events-none ${scope === "window" ? "fixed" : "absolute rounded-xl"} inset-0 z-30 flex items-center justify-center border-2 border-dashed border-accent-primary bg-accent-primary/10 backdrop-blur-xs p-6 transition-opacity`}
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
