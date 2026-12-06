import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { SidePanel } from "./SidePanel";
import { useOperationStore } from "@/operations/stores/operationStore";
import { useUIStore } from "@/stores/uiStore";

describe("SidePanel", () => {
  beforeEach(() => {
    useOperationStore.getState().reset();
    useUIStore.setState({ rightPanelCount: 0 });
  });

  it("renders as complementary side panel and tracks rightPanelCount on open/close", () => {
    const onClose = vi.fn();
    const { rerender, unmount } = render(
      <SidePanel open={false} onClose={onClose} title="Runtime Info" panelTestId="test-side-panel">
        <div>Body</div>
      </SidePanel>,
    );

    expect(screen.queryByTestId("test-side-panel")).not.toBeInTheDocument();
    expect(useUIStore.getState().rightPanelCount).toBe(0);

    rerender(
      <SidePanel open={true} onClose={onClose} title="Runtime Info" panelTestId="test-side-panel">
        <div>Body</div>
      </SidePanel>,
    );

    const panel = screen.getByRole("complementary", { name: "Runtime Info" });
    expect(panel).toBeInTheDocument();
    expect(panel).toHaveAttribute("data-testid", "test-side-panel");
    expect(useUIStore.getState().rightPanelCount).toBe(1);

    fireEvent.keyDown(window, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);

    unmount();
    expect(useUIStore.getState().rightPanelCount).toBe(0);
  });

  it("respects closeOnEscape=false and closeOnBackdrop=false", () => {
    const onClose = vi.fn();
    const { container } = render(
      <SidePanel
        open
        onClose={onClose}
        title="Install Modpack"
        closeOnEscape={false}
        closeOnBackdrop={false}
      >
        <div>Busy</div>
      </SidePanel>,
    );

    fireEvent.keyDown(window, { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();

    const backdrop = container.querySelector('[aria-hidden="true"]');
    expect(backdrop).not.toBeNull();
    expect(backdrop?.className).toContain("lg:hidden");
    fireEvent.click(backdrop!);
    expect(onClose).not.toHaveBeenCalled();
  });

  it("disables Hide button and blocks Escape and backdrop dismissal when disableClose is true", () => {
    const onClose = vi.fn();
    render(
      <SidePanel
        open
        onClose={onClose}
        title="Install Modpack"
        closeButtonTestId="hide-panel-btn"
        disableClose
        closeOnEscape
        closeOnBackdrop
      >
        <div>Body</div>
      </SidePanel>,
    );

    const hideBtn = screen.getByTestId("hide-panel-btn");
    expect(hideBtn).toBeDisabled();

    fireEvent.click(hideBtn);
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();
  });

  it("closes an open OperationDrawer when SidePanel opens to prevent z-stacking", () => {
    useOperationStore.setState({ activeDrawerId: "op-existing" });
    const onClose = vi.fn();

    render(
      <SidePanel open onClose={onClose} title="Diagnostics">
        <div>Content</div>
      </SidePanel>,
    );

    expect(useOperationStore.getState().activeDrawerId).toBeNull();
  });
});
