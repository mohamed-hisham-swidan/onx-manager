import { useState } from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { ServerExposureMethodSelector } from "./ServerExposureMethodSelector";
import type { ExposureMethodType, ServerExposureResponse, AgentStatusResponse } from "@/types";

const mockExposure: ServerExposureResponse = {
  server_id: "srv-123",
  method: "playit",
  desired_state: "ENABLED",
  aggregate_status: "ACTIVE",
  has_cloudflare_credentials: false,
  cloudflare_tunnel_id: null,
  error_code: null,
  error_message: null,
  targets: [
    {
      id: "tgt-1",
      exposure_id: "exp-1",
      protocol: "tcp",
      service_type: "java",
      local_port: 25565,
      public_address: "foo.ply.gg:12345",
      status: "ACTIVE",
      error_code: null,
      error_message: null,
      dashboard_url: null,
      setup_instructions: null,
    },
  ],
};

const mockAgent: AgentStatusResponse = {
  claimed: true,
  process_status: "RUNNING",
  desired_agent_running: true,
  last_health_at: null,
  claim_active: false,
  claim_expires_at: null,
};

describe("ServerExposureMethodSelector modal behavior (FIX-3)", () => {
  function renderSelector(onSelectMethod = vi.fn()) {
    return render(
      <ServerExposureMethodSelector
        exposure={mockExposure}
        agent={mockAgent}
        draftMethod="playit"
        onSelectMethod={onSelectMethod}
        onSaveExposure={vi.fn()}
        onGenerateClaim={vi.fn()}
        onResetAgent={vi.fn()}
      />
    );
  }

  it("renders brand images for playit and Cloudflare method cards", () => {
    const { container } = renderSelector();
    expect(container.querySelector('img[alt="playit.gg"]')).not.toBeNull();
    expect(container.querySelector('img[alt="Cloudflare"]')).not.toBeNull();
    expect(container.querySelector('img[alt="playit.gg"]')?.getAttribute("src")).toContain(
      "assets/providers/playit.png",
    );
    expect(container.querySelector('img[alt="Cloudflare"]')?.getAttribute("src")).toContain(
      "assets/providers/cloudflare.png",
    );
  });

  function renderSelectorHarness(
    onSelectMethod = vi.fn(),
    onSaveExposure = vi.fn(),
  ) {
    function Harness() {
      const [draftMethod, setDraftMethod] = useState<ExposureMethodType>("playit");
      return (
        <ServerExposureMethodSelector
          exposure={mockExposure}
          agent={mockAgent}
          draftMethod={draftMethod}
          onSelectMethod={(method) => {
            setDraftMethod(method);
            onSelectMethod(method);
          }}
          onSaveExposure={onSaveExposure}
          onGenerateClaim={vi.fn()}
          onResetAgent={vi.fn()}
        />
      );
    }
    const utils = render(<Harness />);
    return { onSelectMethod, onSaveExposure, ...utils };
  }

  function openApplyConfirmation() {
    fireEvent.click(screen.getByText("Not Exposed"));
    fireEvent.click(screen.getByRole("button", { name: "Save & Disable Exposure" }));
    return screen.getByRole("dialog");
  }

  it("selecting a method card applies immediately without a confirmation dialog", () => {
    const { onSelectMethod, onSaveExposure } = renderSelectorHarness();

    fireEvent.click(screen.getByText("Cloudflare TCP"));

    expect(onSelectMethod).toHaveBeenCalledWith("cloudflare_tcp");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByText(/Switch exposure method/i)).not.toBeInTheDocument();
    expect(screen.queryByPlaceholderText('Type "SWITCH"')).not.toBeInTheDocument();
    expect(onSaveExposure).not.toHaveBeenCalled();
  });

  it("asks for confirmation on Apply, focuses inside the dialog, and supports Escape", async () => {
    const { onSaveExposure } = renderSelectorHarness();

    const dialog = openApplyConfirmation();
    expect(dialog).toBeInTheDocument();
    expect(screen.getByText("Disable exposure?")).toBeInTheDocument();
    expect(
      screen.getByText("This removes the current public route and disconnects players using it."),
    ).toBeInTheDocument();
    expect(onSaveExposure).not.toHaveBeenCalled();

    await waitFor(() => {
      expect(dialog.contains(document.activeElement)).toBe(true);
    });

    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(onSaveExposure).not.toHaveBeenCalled();
  });

  it("does not close on content click, but closes on backdrop click without saving", async () => {
    const { onSaveExposure } = renderSelectorHarness();

    const dialog = openApplyConfirmation();
    expect(dialog).toBeInTheDocument();

    fireEvent.click(dialog);
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    const backdrop = document.querySelector(".fixed.inset-0.bg-surface-overlay")!;
    expect(backdrop).toBeInTheDocument();
    fireEvent.click(backdrop);
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(onSaveExposure).not.toHaveBeenCalled();
  });

  it("Cancel closes without saving and Disable confirms immediately without typed text", async () => {
    const { onSelectMethod, onSaveExposure } = renderSelectorHarness();

    openApplyConfirmation();
    const disableBtn = screen.getByRole("button", { name: "Disable" });
    expect(disableBtn).not.toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    // Selection already applied as the draft; only the save was cancelled.
    expect(onSelectMethod).toHaveBeenCalledWith("none");
    expect(onSaveExposure).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Save & Disable Exposure" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Disable" }));

    expect(onSaveExposure).toHaveBeenCalledTimes(1);
    expect(onSaveExposure).toHaveBeenCalledWith({
      method: "none",
      desired_state: "DISABLED",
    });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("shows the shared playit agent running state with Host Agent Settings link", () => {
    renderSelector();

    expect(screen.getByText("Shared agent: running")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Host Agent Settings/i })).toHaveAttribute(
      "href",
      "/settings?tab=access",
    );
    expect(
      screen.getByRole("button", { name: "Save & Apply playit.gg Exposure" }),
    ).toHaveTextContent("Reapply");
    expect(screen.queryByRole("button", { name: "Authorize with playit.gg" })).not.toBeInTheDocument();
  });

  function renderPortForward(
    exposureOverrides: Partial<ServerExposureResponse>,
    onSaveExposure = vi.fn(),
  ) {
    const baseTarget = mockExposure.targets[0];
    const utils = render(
      <ServerExposureMethodSelector
        exposure={{
          ...mockExposure,
          method: "port_forward",
          desired_state: "ENABLED",
          aggregate_status: "ACTIVE",
          allocated_game_port: 25565,
          targets: [{ ...baseTarget, public_address: null }],
          ...exposureOverrides,
        }}
        agent={mockAgent}
        draftMethod="port_forward"
        onSelectMethod={vi.fn()}
        onSaveExposure={onSaveExposure}
        onGenerateClaim={vi.fn()}
        onResetAgent={vi.fn()}
      />,
    );
    return { onSaveExposure, ...utils };
  }

  it("prefills manual Public address and External port and saves them with router guidance", () => {
    const { onSaveExposure, container } = renderPortForward({
      upnp_status: "MANUAL",
      base_domain: "manual.example.com",
      subdomain_prefix: "",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "manual.example.com:25599",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    expect(screen.getByLabelText(/Public address/i)).toHaveValue("manual.example.com");
    expect(screen.getByLabelText(/External port/i)).toHaveValue("25599");
    expect(screen.getByText(/Manual setup\./i)).toBeInTheDocument();
    expect(container.textContent).toContain("25599 on your router to the server host");
    expect(container.textContent).toContain("port 25565");
    const portForwardCard = screen.getByRole("button", { name: /Port Forward/i });
    expect(portForwardCard.querySelector("svg")).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSaveExposure).toHaveBeenCalledWith(
      expect.objectContaining({
        method: "port_forward",
        desired_state: "ENABLED",
        hostname: "manual.example.com",
        external_port: 25599,
      }),
    );
  });

  it("leaves Public address blank for UPnP auto-detect, validates input, and saves the external port", () => {
    const { onSaveExposure } = renderPortForward({ upnp_status: null, base_domain: null });

    const publicAddress = screen.getByLabelText(/Public address/i);
    expect(publicAddress).toHaveValue("");
    expect(publicAddress).toHaveAttribute("placeholder", "Auto-detect via UPnP");
    expect(screen.getByText(/Leave the address blank for UPnP/i)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/External port/i), { target: { value: "25599" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSaveExposure).toHaveBeenCalledWith(
      expect.objectContaining({
        method: "port_forward",
        hostname: undefined,
        external_port: 25599,
      }),
    );

    fireEvent.change(publicAddress, { target: { value: "999.999.999.999:25599" } });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Enter an IPv4 address or domain without a port.",
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("saves a DNS alias as subdomain_prefix and base_domain when the manual host is blank", () => {
    const { onSaveExposure } = renderPortForward({ upnp_status: null, base_domain: null });

    fireEvent.change(screen.getByLabelText(/DNS alias/i), {
      target: { value: "play.example.com" },
    });
    expect(screen.getByRole("checkbox", { name: /SRV helper/i })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSaveExposure).toHaveBeenCalledWith(
      expect.objectContaining({
        method: "port_forward",
        hostname: undefined,
        subdomain_prefix: "play",
        base_domain: "example.com",
      }),
    );
  });
});
