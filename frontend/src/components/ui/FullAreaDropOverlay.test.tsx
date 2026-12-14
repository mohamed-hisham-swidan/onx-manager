import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { FullAreaDropOverlay } from "./FullAreaDropOverlay";

function createFileDragEvent(files: File[]) {
  return {
    dataTransfer: {
      types: ["Files"],
      files,
      dropEffect: "copy",
    },
  };
}

describe("FullAreaDropOverlay", () => {
  it("stays invisible normally, shows overlay without flickering across child dragenter/dragleave, and invokes onDropFiles", () => {
    const onDropFiles = vi.fn();
    render(
      <FullAreaDropOverlay
        containerTestId="drop-container"
        overlayTestId="drop-overlay"
        onDropFiles={onDropFiles}
        title="Drop files to upload"
      >
        <div data-testid="child-node">Content</div>
      </FullAreaDropOverlay>,
    );

    expect(screen.queryByTestId("drop-overlay")).not.toBeInTheDocument();

    const container = screen.getByTestId("drop-container");
    const child = screen.getByTestId("child-node");
    const file = new File(["jar"], "sodium.jar", { type: "application/java-archive" });

    // Enter container -> depth 1 -> visible
    fireEvent.dragEnter(container, createFileDragEvent([file]));
    expect(screen.getByTestId("drop-overlay")).toBeInTheDocument();

    // Enter child -> depth 2, leave child -> depth 1 -> still visible (no flicker!)
    fireEvent.dragEnter(child, createFileDragEvent([file]));
    fireEvent.dragLeave(child, createFileDragEvent([file]));
    expect(screen.getByTestId("drop-overlay")).toBeInTheDocument();

    // Drop -> hides overlay and calls onDropFiles
    fireEvent.drop(container, createFileDragEvent([file]));
    expect(screen.queryByTestId("drop-overlay")).not.toBeInTheDocument();
    expect(onDropFiles).toHaveBeenCalledTimes(1);
    expect(onDropFiles).toHaveBeenCalledWith([file]);
  });

  it("ignores a panel drag-out without blocking external files with download metadata", () => {
    const onDropFiles = vi.fn();
    render(
      <FullAreaDropOverlay containerTestId="drop-container" onDropFiles={onDropFiles}>
        <div>Content</div>
      </FullAreaDropOverlay>,
    );
    const container = screen.getByTestId("drop-container");
    const file = new File(["jar"], "sodium.jar");
    const internal = createFileDragEvent([file]);
    internal.dataTransfer.types.push("downloadurl", "application/x-onx-file-download");

    expect(fireEvent.dragEnter(container, internal)).toBe(true);
    expect(fireEvent.dragOver(container, internal)).toBe(true);
    expect(screen.queryByTestId("full-area-drop-overlay")).not.toBeInTheDocument();
    expect(fireEvent.drop(container, internal)).toBe(true);
    expect(onDropFiles).not.toHaveBeenCalled();

    const external = createFileDragEvent([file]);
    external.dataTransfer.types.push("downloadurl");
    fireEvent.dragEnter(container, external);
    expect(screen.getByTestId("full-area-drop-overlay")).toBeInTheDocument();
    fireEvent.drop(container, external);
    expect(onDropFiles).toHaveBeenCalledTimes(1);
    expect(onDropFiles).toHaveBeenCalledWith([file]);
  });

  it("blocks overlay and drop handler when disabled", () => {
    const onDropFiles = vi.fn();
    render(
      <FullAreaDropOverlay
        containerTestId="drop-container"
        overlayTestId="drop-overlay"
        onDropFiles={onDropFiles}
        disabled
      >
        <div>Locked content</div>
      </FullAreaDropOverlay>,
    );

    const container = screen.getByTestId("drop-container");
    const file = new File(["jar"], "sodium.jar", { type: "application/java-archive" });

    fireEvent.dragEnter(container, createFileDragEvent([file]));
    expect(screen.queryByTestId("drop-overlay")).not.toBeInTheDocument();

    fireEvent.drop(container, createFileDragEvent([file]));
    expect(onDropFiles).not.toHaveBeenCalled();
  });
});
