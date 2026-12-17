import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor, within, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Routes, Route, useLocation, useNavigate } from "react-router-dom";
import { queryKeys } from "@/services/queryClient";
import { useEffect } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ServerFilesPage } from "./ServerFilesPage";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import * as serversUtils from "@/server_manager/components/servers/serversUtils";
import { useAuthStore } from "@/stores/authStore";
import { toast } from "@/stores/toastStore";
import type { FileItem, FileContentResponse } from "@/server_manager/types";
import type { CurrentUserResponse } from "@/types";

const filesUser = {
  user_id: "u1",
  username: "admin",
  email: null,
  display_name: "Admin",
  is_active: true,
  roles: ["owner"],
  permissions: ["admin:full"],
  created_at: "",
  last_login_at: null,
} satisfies CurrentUserResponse;

const mockFilesList: FileItem[] = [
  {
    name: "server.properties",
    is_dir: false,
    size: 1024,
    path: "server.properties",
    modified_at: new Date(Date.now() - 120_000).toISOString(),
    file_class: "B",
    editable: true,
  },
  {
    name: "world",
    is_dir: true,
    size: 0,
    path: "world",
    modified_at: new Date(Date.now() - 300_000).toISOString(),
    editable: false,
  },
];

const mockFileContent: FileContentResponse = {
  path: "server.properties",
  content: "server-port=25565\nmotd=A Minecraft Server\nmax-players=20",
};

let currentFileList: FileItem[] = [];
let listServerFilesMock: ReturnType<typeof vi.fn>;
let readServerFileContentMock: ReturnType<typeof vi.fn>;
let writeServerFileContentMock: ReturnType<typeof vi.fn>;
let mkdirServerDirectoryMock: ReturnType<typeof vi.fn>;
let deleteServerFileMock: ReturnType<typeof vi.fn>;
let uploadServerFileMock: ReturnType<typeof vi.fn>;
let downloadServerFileMock: ReturnType<typeof vi.fn>;
let createServerCommitMock: ReturnType<typeof vi.fn>;
let listLiveStateFilesMock: ReturnType<typeof vi.fn>;
let readLiveStateFileContentMock: ReturnType<typeof vi.fn>;
let writeLiveStateFileContentMock: ReturnType<typeof vi.fn>;

vi.mock("@/services/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/services/api")>();
  return {
    ...actual,
    createAuthenticatedApi: () => ({
      listServerFiles: listServerFilesMock,
      readServerFileContent: readServerFileContentMock,
      writeServerFileContent: writeServerFileContentMock,
      listLiveStateFiles: listLiveStateFilesMock,
      readLiveStateFileContent: readLiveStateFileContentMock,
      writeLiveStateFileContent: writeLiveStateFileContentMock,
      mkdirServerDirectory: mkdirServerDirectoryMock,
      deleteServerFile: (...args: unknown[]) => deleteServerFileMock(...args),
      uploadServerFile: (...args: unknown[]) => uploadServerFileMock(...args),
      downloadServerFile: (...args: unknown[]) => downloadServerFileMock(...args),
      createServerCommit: createServerCommitMock,
      scanLiveChanges: async () => ({
        changes: [{ path: "server.properties", change: "modified" }],
        suggested_message: "Change server properties",
      }),
    }),
  };
});

vi.mock("@/stores/toastStore", () => ({
  toast: vi.fn(),
  useToastStore: vi.fn(() => ({ toasts: [], dismiss: vi.fn() })),
}));

function renderPage(
  serverId = "srv-1",
  initialEntries = [`/servers/${serverId}/files`],
  branchCtx?: {
    branch: string;
    setBranch: (b: string) => void;
    selectedDataTemplateId: string;
    setSelectedDataTemplateId: (id: string) => void;
    gitBacked: boolean;
    serverMode?: "simple" | "advanced";
    isMainProtected?: boolean;
  },
) {
  const qc = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  qc.setQueryData(["auth", "me"], filesUser);
  const content = (
    <Routes>
      <Route path="/servers/:serverId/files" element={<ServerFilesPage />} />
    </Routes>
  );
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={initialEntries}>
        {branchCtx ? (
          <ServerBranchContext.Provider value={branchCtx}>{content}</ServerBranchContext.Provider>
        ) : (
          content
        )}
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("ServerFilesPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.removeItem("onx_files_split_ratio");
    currentFileList = [...mockFilesList];
    listServerFilesMock = vi.fn().mockImplementation(() => Promise.resolve([...currentFileList]));
    readServerFileContentMock = vi.fn().mockResolvedValue(mockFileContent);
    writeServerFileContentMock = vi.fn().mockResolvedValue({ path: "server.properties", content: "updated" });
    deleteServerFileMock = vi.fn().mockResolvedValue(undefined);
    uploadServerFileMock = vi.fn().mockResolvedValue({ name: "uploaded.txt", path: "uploaded.txt", is_dir: false, size: 5 });
    downloadServerFileMock = vi.fn().mockResolvedValue(new Blob(["png-bytes"], { type: "image/png" }));
    createServerCommitMock = vi.fn().mockResolvedValue({
      commit_id: "c".repeat(40),
      branch_name: "dev",
      files: ["server.properties"],
    });
    listLiveStateFilesMock = vi.fn().mockResolvedValue({
      items: [
        { name: "plugins", path: "/plugins", is_dir: true, size: 0, modified_at: 1_700_000_000, file_class: "C", is_dynamic_class_c: false, writable: false },
        { name: "whitelist.json", path: "/whitelist.json", is_dir: false, size: 2048, modified_at: 1_700_000_000, file_class: "C", is_dynamic_class_c: true, writable: true },
      ],
    });
    readLiveStateFileContentMock = vi.fn().mockResolvedValue({
      server_id: "srv-1",
      path: "/whitelist.json",
      content: "whitelist content",
      encoding: "utf-8",
      size: 17,
      is_dynamic_class_c: true,
    });
    writeLiveStateFileContentMock = vi.fn().mockResolvedValue({
      status: "ok",
      server_id: "srv-1",
      path: "/whitelist.json",
      rcon_flushed: true,
      rcon_reloaded: true,
      reload_command: "whitelist reload",
    });
    mkdirServerDirectoryMock = vi.fn().mockImplementation((_serverId, path) => {
      const name = path.split("/").pop();
      const newFolder: FileItem = { name, is_dir: true, size: 0, path };
      currentFileList.push(newFolder);
      return Promise.resolve(newFolder);
    });
  });

  afterEach(() => {
    act(() => useAuthStore.setState({ user: null }));
    vi.restoreAllMocks();
  });

  it("downloads a file from the selected branch on click, not on drag", async () => {
    useAuthStore.setState({ user: { ...filesUser, auth_type: "cookie" } });
    const name = "notes : ü+.txt";
    currentFileList.push({ name, path: `config/${name}`, is_dir: false, size: 12 });
    renderPage("srv-1", ["/servers/srv-1/files?branch=dev%2Fconfig"]);

    const row = await screen.findByRole("row", { name: /notes : ü\+\.txt/ });
    const download = within(row).getByRole("button", { name: "Download" });
    expect(row).not.toHaveAttribute("draggable");
    expect(download).not.toHaveAttribute("draggable");
    const dataTransfer = { setData: vi.fn() };
    fireEvent.dragStart(download, { dataTransfer });
    expect(dataTransfer.setData).not.toHaveBeenCalled();
    expect(downloadServerFileMock).not.toHaveBeenCalled();

    fireEvent.click(download);
    expect(downloadServerFileMock).toHaveBeenCalledWith("srv-1", `config/${name}`, "dev/config");
  });

  it("keeps the selected runtime branch and logs scope when dragging a log", async () => {
    useAuthStore.setState({ user: { ...filesUser, auth_type: "cookie" } });
    listServerFilesMock.mockResolvedValue([{ name: "latest.log", path: "logs/latest.log", is_dir: false, size: 20 }]);
    renderPage("srv-1", ["/servers/srv-1/files?tab=logs&branch=dev"]);

    const row = await screen.findByTestId("log-row-logs/latest.log");
    const dataTransfer = { setData: vi.fn() };
    const download = within(row).getByRole("button", { name: "Download latest.log" });
    expect(download).toHaveAttribute("draggable", "true");
    fireEvent.dragStart(download, { dataTransfer });
    expect(dataTransfer.setData).toHaveBeenCalledWith(
      "DownloadURL",
      `application/octet-stream:latest.log:${window.location.origin}/api/v1/servers/srv-1/files/download?path=logs%2Flatest.log&branch=dev&scope=logs`,
    );
  });

  it("ISS-044: opening a file shows actual file content, not a JSON wrapper", async () => {
    renderPage();
    expect(await screen.findByText("server.properties")).toBeInTheDocument();
    fireEvent.click(screen.getByText("server.properties"));

    await waitFor(() => {
      const textarea = screen.getByRole("textbox") as HTMLTextAreaElement;
      expect(textarea.value).toBe("server-port=25565\nmotd=A Minecraft Server\nmax-players=20");
    });
    expect(readServerFileContentMock).toHaveBeenCalledWith("srv-1", "server.properties");
  });

  it("ISS-045: saving a file issues PUT request and keeps editor open", async () => {
    const user = userEvent.setup();
    renderPage();

    expect(await screen.findByText("server.properties")).toBeInTheDocument();
    fireEvent.click(screen.getByText("server.properties"));

    const textarea = (await screen.findByRole("textbox")) as HTMLTextAreaElement;
    const saveButton = screen.getByRole("button", { name: /^save$/i });
    expect(saveButton).toBeDisabled();

    await user.clear(textarea);
    await user.type(textarea, "motd=Brand New Server");
    expect(screen.getByTestId("editor-unsaved-badge")).toBeInTheDocument();
    expect(saveButton).toBeEnabled();

    await user.click(saveButton);

    await waitFor(() => {
      expect(writeServerFileContentMock).toHaveBeenCalledWith(
        "srv-1",
        "server.properties",
        "motd=Brand New Server",
      );
    });

    // Editor stays open after save and clears dirty indicator
    expect(screen.getByText("Editing: server.properties")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByTestId("editor-unsaved-badge")).not.toBeInTheDocument();
    });
  });

  it.each(["close", "switch"])("preserves the original save target on editor %s", async (action) => {
    let finish!: () => void;
    writeServerFileContentMock.mockReturnValueOnce(new Promise<void>((resolve) => { finish = resolve; }));
    const qc = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    qc.setQueryData(["auth", "me"], filesUser);
    function Navigation() {
      const navigate = useNavigate();
      return <button onClick={() => navigate(`/servers/${action === "switch" ? "srv-2" : "srv-1"}/files`)}>Leave editor</button>;
    }
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-1/files?file=server.properties"]}>
          <Navigation />
          <Routes><Route path="/servers/:serverId/files" element={<ServerFilesPage />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.change(await screen.findByDisplayValue(/server-port=25565/), { target: { value: "motd=first" } });
    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(writeServerFileContentMock).toHaveBeenCalledWith("srv-1", "server.properties", "motd=first"));
    fireEvent.click(screen.getByText("Leave editor"));
    const row = await screen.findByText("server.properties");
    if (action === "switch") {
      fireEvent.click(row);
      fireEvent.change(await screen.findByDisplayValue(/server-port=25565/), { target: { value: "motd=second" } });
    }
    await act(async () => finish());
    expect(qc.getQueryData(queryKeys.files.content("srv-1", "server.properties"))).toMatchObject({ content: "motd=first" });
    if (action === "switch") {
      expect(screen.getByDisplayValue("motd=second")).toBeInTheDocument();
      expect(screen.getByTestId("editor-unsaved-badge")).toBeInTheDocument();
      expect(qc.getQueryData(queryKeys.files.content("srv-2", "server.properties"))).toMatchObject(mockFileContent);
    } else {
      expect(screen.queryByText("Editing: server.properties")).not.toBeInTheDocument();
    }
  });

  it("preserves newer unsaved edits when an earlier save settles after reopening the same file", async () => {
    let finish!: () => void;
    writeServerFileContentMock.mockReturnValueOnce(new Promise<void>((resolve) => { finish = resolve; }));
    const qc = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    qc.setQueryData(["auth", "me"], filesUser);
    function Navigation() {
      const navigate = useNavigate();
      return <button onClick={() => navigate("/servers/srv-1/files")}>Leave editor</button>;
    }
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-1/files?file=server.properties"]}>
          <Navigation />
          <Routes><Route path="/servers/:serverId/files" element={<ServerFilesPage />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.change(await screen.findByDisplayValue(/server-port=25565/), { target: { value: "motd=first" } });
    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(writeServerFileContentMock).toHaveBeenCalledWith("srv-1", "server.properties", "motd=first"));
    fireEvent.click(screen.getByText("Leave editor"));
    fireEvent.click(await screen.findByText("server.properties"));
    fireEvent.change(await screen.findByDisplayValue(/server-port=25565/), { target: { value: "motd=second" } });
    await act(async () => finish());
    expect(qc.getQueryData(queryKeys.files.content("srv-1", "server.properties"))).toMatchObject({ content: "motd=first" });
    expect(screen.getByDisplayValue("motd=second")).toBeInTheDocument();
    expect(screen.getByTestId("editor-unsaved-badge")).toBeInTheDocument();
  });

  it("supports Ctrl+S save and unsaved-changes discard guard on Back/Cancel", async () => {
    const user = userEvent.setup();
    renderPage("srv-1", ["/servers/srv-1/files?file=server.properties"]);

    const textarea = (await screen.findByRole("textbox")) as HTMLTextAreaElement;
    await user.type(textarea, "\npvp=true");
    expect(screen.getByTestId("editor-unsaved-badge")).toBeInTheDocument();

    fireEvent.keyDown(textarea, { key: "s", ctrlKey: true });
    await waitFor(() => {
      expect(writeServerFileContentMock).toHaveBeenCalled();
    });

    // Make another edit and attempt Cancel -> ConfirmDialog guard
    await user.type(textarea, "\nview-distance=10");
    await user.click(screen.getByRole("button", { name: /^cancel$/i }));

    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Discard unsaved changes?")).toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: "Keep Editing" }));
    expect(screen.getByText("Editing: server.properties")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^cancel$/i }));
    const confirmDialog = await screen.findByRole("dialog");
    await user.click(within(confirmDialog).getByRole("button", { name: "Discard" }));
    await waitFor(() => {
      expect(screen.queryByText("Editing: server.properties")).not.toBeInTheDocument();
    });
  });

  it("ISS-046: creating a folder via modal issues the correct full path", async () => {
    const user = userEvent.setup();
    currentFileList = [];
    renderPage();

    await user.click(await screen.findByRole("button", { name: /new folder/i }));
    const dialog = await screen.findByRole("dialog");
    await user.type(within(dialog).getByLabelText("Folder name"), "config");
    await user.click(within(dialog).getByRole("button", { name: /^create$/i }));

    await waitFor(() => {
      expect(mkdirServerDirectoryMock).toHaveBeenCalledWith("srv-1", "config");
    });
    expect(await screen.findByText("config")).toBeInTheDocument();
  });

  it("creates a new file via New File modal using PUT /content and opens editor", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /new file/i }));
    const dialog = await screen.findByRole("dialog");
    await user.type(within(dialog).getByLabelText("File name"), "ops.json");
    await user.click(within(dialog).getByRole("button", { name: /create & edit/i }));

    await waitFor(() => {
      expect(writeServerFileContentMock).toHaveBeenCalledWith(
        "srv-1",
        "ops.json",
        "",
        undefined,
        { createOnly: true },
      );
    });
    expect(await screen.findByText("Editing: ops.json")).toBeInTheDocument();
  });

  it("ISS-050: opening an unlisted binary file renders binary fallback UI", async () => {
    currentFileList = [{ name: "custom.bin", is_dir: false, size: 2048, path: "custom.bin" }];
    readServerFileContentMock = vi.fn().mockResolvedValue({ path: "custom.bin", content: "", is_binary: true });
    renderPage();

    fireEvent.click(await screen.findByText("custom.bin"));
    expect(await screen.findByText("Binary File")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /download file/i })).toBeInTheDocument();
  });

  it("renders inline image preview for server-icon.png and revokes object URL on unmount", async () => {
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    const createObjectUrlMock = vi.fn().mockReturnValue("blob:http://localhost/icon-1");
    const revokeObjectUrlMock = vi.fn();
    Object.defineProperty(URL, "createObjectURL", { writable: true, configurable: true, value: createObjectUrlMock });
    Object.defineProperty(URL, "revokeObjectURL", { writable: true, configurable: true, value: revokeObjectUrlMock });

    try {
      currentFileList = [{ name: "server-icon.png", is_dir: false, size: 4096, path: "server-icon.png" }];
      const { unmount } = renderPage();

      fireEvent.click(await screen.findByText("server-icon.png"));
      expect(await screen.findByTestId("image-preview-card")).toBeInTheDocument();
      expect(screen.getByRole("img", { name: "server-icon.png" })).toHaveAttribute("src", "blob:http://localhost/icon-1");
      expect(downloadServerFileMock).toHaveBeenCalledWith("srv-1", "server-icon.png");
      expect(createObjectUrlMock).toHaveBeenCalled();

      unmount();
      expect(revokeObjectUrlMock).toHaveBeenCalledWith("blob:http://localhost/icon-1");
    } finally {
      Object.defineProperty(URL, "createObjectURL", { writable: true, configurable: true, value: origCreate });
      Object.defineProperty(URL, "revokeObjectURL", { writable: true, configurable: true, value: origRevoke });
    }
  });

  it("displays Modified column and formatted timestamps in file listing", async () => {
    renderPage();
    expect(await screen.findByText("server.properties")).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Modified" })).toBeInTheDocument();
    expect(screen.getAllByText(/ago|just now/).length).toBeGreaterThanOrEqual(1);
  });

  it("renders ForbiddenState for viewer role lacking canFiles permission", async () => {
    vi.spyOn(serversUtils, "useFleetPermissions").mockReturnValue({
      canCreate: false,
      canImport: false,
      canDelete: false,
      canPower: () => false,
      canConsole: () => false,
      canWrite: () => false,
      canFiles: () => false,
      canManagePlugins: () => false,
      canViewExposure: () => false,
    });

    renderPage();
    expect(await screen.findByText("Access Denied")).toBeInTheDocument();
    expect(listServerFilesMock).not.toHaveBeenCalled();
  });

  it("renders ErrorState with working Try Again retry button on list failure", async () => {
    listServerFilesMock.mockRejectedValueOnce(new Error("Network timeout"));
    renderPage();

    expect(await screen.findByText("Network timeout")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /try again/i }));
    expect(await screen.findByText("server.properties")).toBeInTheDocument();
  });

  it("preserves backend 403 branch/Class-B error message in mutation toast", async () => {
    const user = userEvent.setup();
    const { ApiError } = await import("@/services/api");
    writeServerFileContentMock.mockRejectedValueOnce(
      new ApiError(403, "PERMISSION_DENIED", "Only Class-B configuration files can be edited on an Advanced branch"),
    );

    renderPage("srv-1", ["/servers/srv-1/files?file=random.txt&branch=dev"]);
    const textarea = await screen.findByRole("textbox");
    await user.type(textarea, "abc");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => {
      expect(toast).toHaveBeenCalledWith(
        "error",
        "Failed to save file",
        "Only Class-B configuration files can be edited on an Advanced branch",
      );
    });
  });

  it("supports selection checkboxes on BOTH files and folders and bulk delete", async () => {
    const user = userEvent.setup();
    renderPage();

    expect(await screen.findByText("server.properties")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Select server.properties" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Select world" })).toBeInTheDocument();

    await user.click(screen.getByRole("checkbox", { name: "Select all" }));
    await user.click(screen.getByRole("button", { name: /delete selected \(2\)/i }));

    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));

    await waitFor(() => {
      expect(deleteServerFileMock).toHaveBeenCalledWith("srv-1", "server.properties");
      expect(deleteServerFileMock).toHaveBeenCalledWith("srv-1", "world");
    });
  });

  it("prompts overwrite confirmation when uploading or dropping an existing file", async () => {
    const user = userEvent.setup();
    renderPage();
    expect(await screen.findByText("server.properties")).toBeInTheDocument();

    const dropzone = screen.getByTestId("files-dropzone");
    const dupFile = new File(["motd=new"], "server.properties", { type: "text/plain" });
    fireEvent.drop(dropzone, { dataTransfer: { files: [dupFile], types: ["Files"] } });

    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Overwrite Existing Files?")).toBeInTheDocument();
    expect(uploadServerFileMock).not.toHaveBeenCalled();

    await user.click(within(dialog).getByRole("button", { name: "Overwrite" }));
    await waitFor(() => {
      expect(uploadServerFileMock).toHaveBeenCalledWith("srv-1", "", dupFile);
    });
  });

  it("guards double-deletion and keeps Cancel/Escape disabled while pending", async () => {
    let resolveDelete: () => void = () => {};
    deleteServerFileMock.mockImplementationOnce(() => new Promise<void>((resolve) => { resolveDelete = () => resolve(); }));
    renderPage();
    expect(await screen.findByText("server.properties")).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("button", { name: /^Delete / })[0]);
    const dialog = screen.getByRole("dialog");
    const confirmBtn = within(dialog).getByRole("button", { name: "Delete" });
    const cancelBtn = within(dialog).getByRole("button", { name: "Cancel" });
    fireEvent.click(confirmBtn);

    await waitFor(() => expect(dialog).toHaveAttribute("aria-busy", "true"));
    expect(confirmBtn).toBeDisabled();
    expect(cancelBtn).toBeDisabled();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    await act(async () => { resolveDelete(); });
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("enforces readOnly on main branch and non-main Live State (hiding RCON & Save)", async () => {
    const { unmount } = renderPage("srv-1", ["/servers/srv-1/files?file=server.properties&branch=main"], {
      branch: "main",
      setBranch: vi.fn(),
      selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
      gitBacked: true,
      isMainProtected: true,
    });
    const textarea = await screen.findByRole("textbox");
    expect(textarea).toHaveAttribute("readonly");
    expect(screen.getByTestId("editor-readonly-pill")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^save$/i })).not.toBeInTheDocument();
    unmount();

    renderPage(
      "srv-1",
      ["/servers/srv-1/files?view=live-state&file=%2Fwhitelist.json&branch=dev"],
      { branch: "dev", setBranch: vi.fn(), selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), gitBacked: true },
    );
    const liveTextarea = await screen.findByRole("textbox");
    expect(liveTextarea).toHaveAttribute("readonly");
    expect(screen.queryByLabelText("RCON Reload Command")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save Live State" })).not.toBeInTheDocument();
  });

  it("allows editing on main branch view when main is not protected", async () => {
    renderPage("srv-1", ["/servers/srv-1/files?file=server.properties&branch=main"], {
      branch: "main",
      setBranch: vi.fn(),
      selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
      gitBacked: true,
      isMainProtected: false,
    });
    const textarea = await screen.findByRole("textbox");
    expect(textarea).not.toHaveAttribute("readonly");
    expect(screen.queryByTestId("editor-readonly-pill")).not.toBeInTheDocument();
  });

  it("Live State view supports search filtering, formatBytes, parent '..' row, and skips standard readServerFileContent", async () => {
    const user = userEvent.setup();
    useAuthStore.setState({ user: { ...filesUser, auth_type: "cookie" } });
    renderPage("srv-1", ["/servers/srv-1/files?view=live-state&path=%2Fplugins"]);

    expect(await screen.findByText("whitelist.json")).toBeInTheDocument();
    const liveRow = screen.getByRole("row", { name: /whitelist\.json/ });
    expect(within(liveRow).queryByRole("button", { name: "Download" })).not.toBeInTheDocument();
    expect(screen.getAllByText("2.0 KB").length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText(/Read-Only Binary/i)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Navigate to parent directory" })).toBeInTheDocument();

    // Filter works in Live State
    const table = screen.getByRole("table");
    expect(within(table).getByText("plugins")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Filter current directory"), "white");
    expect(within(table).getByText("whitelist.json")).toBeInTheDocument();
    expect(within(table).queryByText("plugins")).not.toBeInTheDocument();

    // Open Live State file: must NOT fire readServerFileContent
    await user.click(screen.getByText("whitelist.json"));
    expect(await screen.findByText("Editing: whitelist.json")).toBeInTheDocument();
    expect(readLiveStateFileContentMock).toHaveBeenCalledWith("srv-1", "/whitelist.json");
    expect(readServerFileContentMock).not.toHaveBeenCalled();

    const saveBtn = screen.getByRole("button", { name: "Save Live State" });
    expect(saveBtn).toBeDisabled();
    await user.type(screen.getByRole("textbox"), "!");
    expect(saveBtn).toBeEnabled();
    await user.click(saveBtn);

    await waitFor(() => {
      expect(writeLiveStateFileContentMock).toHaveBeenCalledWith(
        "srv-1",
        expect.objectContaining({ path: "/whitelist.json", content: "whitelist content!", reload_command: null }),
      );
    });
  });

  it("displays liveStateContentError message instead of swallowing it", async () => {
    readLiveStateFileContentMock.mockRejectedValueOnce(new Error("Live state file exceeds 2 MB limit"));
    renderPage("srv-1", ["/servers/srv-1/files?view=live-state&file=%2Fwhitelist.json"]);

    expect(await screen.findByText("Failed to load file")).toBeInTheDocument();
    expect(screen.getByText("Live state file exceeds 2 MB limit")).toBeInTheDocument();
  });

  it("saves and commits branch changes through CommitBranchModal", async () => {
    const user = userEvent.setup();
    renderPage("srv-1", ["/servers/srv-1/files?branch=dev"]);

    expect(await screen.findByText("server.properties")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /save & commit/i }));

    const dialog = await screen.findByRole("dialog");
    const message = await within(dialog).findByDisplayValue("Change server properties");
    expect(within(dialog).getByText("server.properties")).toBeInTheDocument();
    await user.clear(message);
    await user.type(within(dialog).getByLabelText("Commit message"), "Update properties");
    await user.click(within(dialog).getByRole("button", { name: /^commit$/i }));

    await waitFor(() => {
      expect(createServerCommitMock).toHaveBeenCalledWith("srv-1", {
        message: "Update properties",
        branch_name: "dev",
      });
    });
  });

  it("renders unified Logs & Crashes tab in Simple & Advanced modes and filters levels in LogFileViewer", async () => {
    const user = userEvent.setup();
    listServerFilesMock.mockImplementation((_srv: string, _path?: string, _branch?: string, scope?: string) => {
      if (scope === "logs") {
        return Promise.resolve([
          {
            name: "crash-2026-11-24.txt",
            path: "crash-reports/crash-2026-11-24.txt",
            is_dir: false,
            size: 1024,
            modified_at: new Date().toISOString(),
            editable: false,
            log_category: "crash_report",
          },
          {
            name: "latest.log",
            path: "logs/latest.log",
            is_dir: false,
            size: 2048,
            modified_at: new Date().toISOString(),
            editable: false,
            log_category: "server_log",
          },
          {
            name: "essentials.log",
            path: "plugins/Essentials/essentials.log",
            is_dir: false,
            size: 512,
            modified_at: new Date().toISOString(),
            editable: false,
            log_category: "plugin_log",
          },
        ]);
      }
      return Promise.resolve([...currentFileList]);
    });
    readServerFileContentMock.mockImplementation((_srv: string, path: string, _branch?: string, scope?: string) => {
      if (scope === "logs") {
        return Promise.resolve({
          path,
          content: [
            "[12:00:00] [Server thread/INFO]: [Essentials] Loaded plugin",
            "[12:00:01] [Server thread/WARN]: Low memory warning",
            "[12:00:02] [Server thread/ERROR]: NullPointerException in tick",
          ].join("\n"),
          is_binary: false,
          truncated: false,
        });
      }
      return Promise.resolve(mockFileContent);
    });

    renderPage("srv-1", ["/servers/srv-1/files?tab=logs"]);

    expect(await screen.findByText("All Files")).toBeInTheDocument();
    expect(screen.getByText("Logs & Crashes")).toBeInTheDocument();
    expect(await screen.findByText("crash-2026-11-24.txt")).toBeInTheDocument();
    expect(screen.getByText("latest.log")).toBeInTheDocument();
    expect(screen.getByText("essentials.log")).toBeInTheDocument();

    // Filter by Crash Reports category
    await user.click(screen.getByTestId("logs-category-crash_report"));
    expect(screen.getByText("crash-2026-11-24.txt")).toBeInTheDocument();
    expect(screen.queryByText("latest.log")).not.toBeInTheDocument();

    await user.click(screen.getByTestId("logs-category-all"));
    await user.click(screen.getByText("latest.log"));

    expect(await screen.findByTestId("log-file-viewer")).toBeInTheDocument();
    expect(screen.getByTestId("log-viewer-readonly-badge")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^save$/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^delete$/i })).not.toBeInTheDocument();

    // Level filtering in LogFileViewer
    expect(screen.getByText(/Loaded plugin/)).toBeInTheDocument();
    await user.click(screen.getByTestId("log-viewer-filter-error"));
    expect(screen.getByText(/NullPointerException in tick/)).toBeInTheDocument();
    expect(screen.queryByText(/Loaded plugin/)).not.toBeInTheDocument();
  });

  it("supports Split View toggle (default OFF -> ON) with side-by-side navigation and unsaved guard", async () => {
    const user = userEvent.setup();
    currentFileList = [
      ...mockFilesList,
      {
        name: "bukkit.yml",
        is_dir: false,
        size: 512,
        path: "bukkit.yml",
        modified_at: new Date().toISOString(),
        file_class: "B",
        editable: true,
      },
    ];
    readServerFileContentMock.mockImplementation((_srv: string, path: string) =>
      Promise.resolve({ path, content: `content of ${path}`, is_binary: false }),
    );

    renderPage();
    expect(await screen.findByText("server.properties")).toBeInTheDocument();

    // Default OFF
    expect(screen.queryByTestId("files-split-workspace")).not.toBeInTheDocument();
    const toggleBtn = screen.getByTestId("files-split-view-toggle");
    expect(toggleBtn).toHaveAttribute("aria-pressed", "false");

    // Toggle ON -> shows placeholder
    await user.click(toggleBtn);
    expect(screen.getByTestId("files-split-workspace")).toBeInTheDocument();
    expect(screen.getByTestId("files-split-placeholder")).toBeInTheDocument();

    // Open server.properties in right pane while left pane stays visible
    await user.click(screen.getByText("server.properties"));
    expect(await screen.findByText("Editing: server.properties")).toBeInTheDocument();
    expect(screen.getByText("bukkit.yml")).toBeInTheDocument();

    // Dirty edit + click bukkit.yml triggers unsaved-changes ConfirmDialog
    const textarea = await screen.findByLabelText("Code Editor");
    await user.type(textarea, "\nextra=1");
    await user.click(screen.getByText("bukkit.yml"));

    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Discard unsaved changes?")).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Discard" }));

    expect(await screen.findByText("Editing: bukkit.yml")).toBeInTheDocument();

    // Clicking X on a clean file closes the file while preserving Split View explorer
    await user.click(screen.getByTestId("editor-close-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("files-split-placeholder")).toBeInTheDocument();
    });
    expect(screen.getByTestId("files-split-workspace")).toBeInTheDocument();
    expect(screen.getByTestId("files-split-view-toggle")).toHaveAttribute("aria-pressed", "true");

    // Open file in Split View, make it dirty, clicking the SAME file preserves dirty edits
    await user.click(screen.getByText("server.properties"));
    const dirtyEditor = await screen.findByLabelText("Code Editor");
    await user.type(dirtyEditor, "\nunsaved=true");
    await user.click(
      within(screen.getByTestId("files-split-left-pane")).getByText("server.properties"),
    );
    expect((screen.getByLabelText("Code Editor") as HTMLTextAreaElement).value).toContain("unsaved=true");

    // Click X -> ConfirmDialog guard, Keep Editing retains editor, Discard returns to split placeholder
    await user.click(screen.getByTestId("editor-close-btn"));

    const closeDialog = await screen.findByRole("dialog");
    expect(within(closeDialog).getByText("Discard unsaved changes?")).toBeInTheDocument();
    await user.click(within(closeDialog).getByRole("button", { name: "Keep Editing" }));
    expect(screen.getByTestId("files-split-workspace")).toBeInTheDocument();

    await user.click(screen.getByTestId("editor-close-btn"));
    const confirmCloseDialog = await screen.findByRole("dialog");
    await user.click(within(confirmCloseDialog).getByRole("button", { name: "Discard" }));
    await waitFor(() => {
      expect(screen.getByTestId("files-split-placeholder")).toBeInTheDocument();
    });
  });

  it("closes open log while preserving Split View explorer when clicking X in LogFileViewer", async () => {
    const user = userEvent.setup();
    listServerFilesMock.mockImplementation((_srv: string, _path?: string, _branch?: string, scope?: string) => {
      if (scope === "logs") {
        return Promise.resolve([
          {
            name: "latest.log",
            path: "logs/latest.log",
            is_dir: false,
            size: 512,
            modified_at: new Date().toISOString(),
            editable: false,
            log_category: "server_log",
          },
        ]);
      }
      return Promise.resolve([...currentFileList]);
    });
    readServerFileContentMock.mockImplementation((_srv: string, path: string, _branch?: string, scope?: string) => {
      if (scope === "logs") {
        return Promise.resolve({
          path,
          content: "[12:00:00] [Server thread/INFO]: Server started",
          is_binary: false,
        });
      }
      return Promise.resolve(mockFileContent);
    });

    renderPage("srv-1", ["/servers/srv-1/files?tab=logs"]);
    expect(await screen.findByText("latest.log")).toBeInTheDocument();

    await user.click(screen.getByTestId("files-split-view-toggle"));
    expect(screen.getByTestId("files-split-workspace")).toBeInTheDocument();

    await user.click(screen.getByText("latest.log"));
    expect(await screen.findByTestId("log-file-viewer")).toBeInTheDocument();

    await user.click(screen.getByTestId("log-viewer-close-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("files-split-placeholder")).toBeInTheDocument();
    });
    expect(screen.getByTestId("files-split-workspace")).toBeInTheDocument();
    expect(screen.getByTestId("files-split-view-toggle")).toHaveAttribute("aria-pressed", "true");
  });

  it("blocks drag-and-drop on main branch and Logs & Crashes while allowing working branch upload", async () => {
    const { unmount } = renderPage(
      "srv-1",
      ["/servers/srv-1/files?branch=main"],
      { branch: "main", setBranch: vi.fn(), selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), gitBacked: true, isMainProtected: true },
    );
    expect(await screen.findByText("server.properties")).toBeInTheDocument();
    const dropzoneMain = screen.getByTestId("files-dropzone");
    const file = new File(["enabled: true\n"], "app.yml", { type: "text/yaml" });
    fireEvent.dragEnter(dropzoneMain, { dataTransfer: { files: [file], types: ["Files"] } });
    expect(await screen.findByTestId("files-drop-blocked-notice")).toBeInTheDocument();
    fireEvent.drop(dropzoneMain, { dataTransfer: { files: [file], types: ["Files"] } });
    expect(uploadServerFileMock).not.toHaveBeenCalled();
    unmount();

    // Working branch allows upload
    renderPage(
      "srv-1",
      ["/servers/srv-1/files?branch=dev"],
      { branch: "dev", setBranch: vi.fn(), selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), gitBacked: true },
    );
    expect(await screen.findByText("server.properties")).toBeInTheDocument();
    const dropzoneDev = screen.getByTestId("files-dropzone");
    fireEvent.drop(dropzoneDev, { dataTransfer: { files: [file], types: ["Files"] } });
    await waitFor(() => {
      expect(uploadServerFileMock).toHaveBeenCalledWith("srv-1", "", file, "dev");
    });
  });

  it("hides 5-class badges and Git jargon in Simple Mode while keeping them in Advanced Mode", async () => {
    currentFileList = [
      { name: "paper.jar", is_dir: false, size: 1024, path: "paper.jar", file_class: "A", editable: false },
      { name: "onx-jars.lock.json", is_dir: false, size: 256, path: "onx-jars.lock.json", file_class: "A", editable: false },
      { name: "server.properties", is_dir: false, size: 512, path: "server.properties", file_class: "B", editable: true },
      { name: "whitelist.json", is_dir: false, size: 256, path: "whitelist.json", file_class: "C", editable: true },
      { name: "cache.tmp", is_dir: false, size: 128, path: "cache.tmp", file_class: "E", editable: true },
    ];
    listServerFilesMock.mockImplementation((_srv: string, _path?: string, _branch?: string, scope?: string) => {
      if (scope === "logs") {
        return Promise.resolve([
          {
            name: "latest.log",
            path: "logs/latest.log",
            is_dir: false,
            size: 512,
            modified_at: new Date().toISOString(),
            editable: false,
            log_category: "server_log",
          },
        ]);
      }
      return Promise.resolve([...currentFileList]);
    });

    // Simple Mode: no Class A/B/C/E badges and no Git mention in Logs banner
    const { unmount: unmountSimple } = renderPage(
      "srv-1",
      ["/servers/srv-1/files"],
      { branch: "main", setBranch: vi.fn(), selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), gitBacked: false, serverMode: "simple" },
    );
    expect(await screen.findByText("paper.jar")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "Select onx-jars.lock.json" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Delete paper.jar" })).toBeEnabled();
    expect(screen.queryByText("Managed Binary")).not.toBeInTheDocument();
    expect(screen.queryByText("Managed Lockfile")).not.toBeInTheDocument();
    expect(screen.queryByText("Class A")).not.toBeInTheDocument();
    expect(screen.queryByText("Class B")).not.toBeInTheDocument();
    expect(screen.queryByText("Class C")).not.toBeInTheDocument();
    expect(screen.queryByText("Class E")).not.toBeInTheDocument();
    unmountSimple();

    const { unmount: unmountSimpleLogs } = renderPage(
      "srv-1",
      ["/servers/srv-1/files?tab=logs"],
      { branch: "main", setBranch: vi.fn(), selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), gitBacked: false, serverMode: "simple" },
    );
    expect(await screen.findByText("Read-only view of live runtime logs.")).toBeInTheDocument();
    expect(screen.queryByText(/Git/i)).not.toBeInTheDocument();
    unmountSimpleLogs();

    // Advanced Mode: Class A/C/E badges and Git banner copy are shown
    const { unmount: unmountAdv } = renderPage(
      "srv-1",
      ["/servers/srv-1/files?branch=dev"],
      { branch: "dev", setBranch: vi.fn(), selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), gitBacked: true, serverMode: "advanced" },
    );
    expect(await screen.findByText("paper.jar")).toBeInTheDocument();
    expect(screen.getByText("Managed Binary")).toBeInTheDocument();
    expect(screen.getByText("Managed Binary")).toHaveAttribute(
      "title",
      "Managed by ONX (read-only in Files)",
    );
    expect(screen.getByText("Managed Lockfile")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete paper.jar" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete onx-jars.lock.json" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("checkbox", { name: "Select all" }));
    expect(screen.getByRole("checkbox", { name: "Select server.properties" })).toBeChecked();
    expect(screen.queryByRole("checkbox", { name: "Select paper.jar" })).not.toBeInTheDocument();
    expect(screen.getByText("Managed Lockfile")).toHaveAttribute(
      "title",
      "Managed by ONX (read-only in Files)",
    );
    expect(screen.getAllByText("Live Data").length).toBeGreaterThan(0);
    expect(screen.getByText("Class E")).toBeInTheDocument();
    unmountAdv();

    renderPage(
      "srv-1",
      ["/servers/srv-1/files?tab=logs&branch=dev"],
      { branch: "dev", setBranch: vi.fn(), selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), gitBacked: true, serverMode: "advanced" },
    );
    expect(await screen.findByText("Read-only view of live runtime logs (not tracked in Git)")).toBeInTheDocument();
  });

  it("renders resizable Split View separator with 43% default, keyboard/drag clamping, double-click reset, and localStorage persistence", async () => {
    const user = userEvent.setup();
    const { unmount } = renderPage();
    expect(await screen.findByText("server.properties")).toBeInTheDocument();

    await user.click(screen.getByTestId("files-split-view-toggle"));
    const workspace = screen.getByTestId("files-split-workspace");
    const leftPane = screen.getByTestId("files-split-left-pane");
    const separator = screen.getByRole("separator", {
      name: "Resize file explorer and editor panes",
    });

    expect(separator).toHaveAttribute("aria-orientation", "vertical");
    expect(separator).toHaveAttribute("aria-valuemin", "38");
    expect(separator).toHaveAttribute("aria-valuemax", "68");
    expect(separator).toHaveAttribute("aria-valuenow", "43");
    expect(leftPane).toHaveStyle({ width: "43%" });

    // Keyboard ArrowRight / ArrowLeft / Home
    fireEvent.keyDown(separator, { key: "ArrowRight" });
    expect(separator).toHaveAttribute("aria-valuenow", "45");
    expect(leftPane).toHaveStyle({ width: "45%" });
    expect(window.localStorage.getItem("onx_files_split_ratio")).toBe("45");

    fireEvent.keyDown(separator, { key: "ArrowLeft" });
    expect(separator).toHaveAttribute("aria-valuenow", "43");

    // Pointer drag with clamping (beyond 68% max -> 68%, below 38% min -> 38%)
    vi.spyOn(workspace, "getBoundingClientRect").mockReturnValue({
      x: 0,
      y: 0,
      left: 0,
      top: 0,
      right: 1000,
      bottom: 500,
      width: 1000,
      height: 500,
      toJSON: () => ({}),
    });
    fireEvent.pointerDown(separator, { button: 0, clientX: 430 });
    fireEvent.pointerMove(window, { clientX: 850 });
    expect(separator).toHaveAttribute("aria-valuenow", "68");
    expect(leftPane).toHaveStyle({ width: "68%" });

    fireEvent.pointerMove(window, { clientX: 100 });
    expect(separator).toHaveAttribute("aria-valuenow", "38");
    expect(leftPane).toHaveStyle({ width: "38%" });
    expect(leftPane.className).toContain("min-w-[400px]");

    fireEvent.pointerMove(window, { clientX: 520 });
    fireEvent.pointerUp(window);
    expect(separator).toHaveAttribute("aria-valuenow", "52");
    expect(window.localStorage.getItem("onx_files_split_ratio")).toBe("52");

    // Persists across remount
    unmount();
    renderPage();
    expect(await screen.findByText("server.properties")).toBeInTheDocument();
    await user.click(screen.getByTestId("files-split-view-toggle"));
    const remountedSeparator = screen.getByRole("separator", {
      name: "Resize file explorer and editor panes",
    });
    expect(remountedSeparator).toHaveAttribute("aria-valuenow", "52");
    expect(screen.getByTestId("files-split-left-pane")).toHaveStyle({ width: "52%" });

    // Double-click resets back to default 43%
    fireEvent.doubleClick(remountedSeparator);
    expect(remountedSeparator).toHaveAttribute("aria-valuenow", "43");
    expect(screen.getByTestId("files-split-left-pane")).toHaveStyle({ width: "43%" });
    expect(window.localStorage.getItem("onx_files_split_ratio")).toBe("43");

    // Home key also resets to 43% after nudging
    fireEvent.keyDown(remountedSeparator, { key: "ArrowRight" });
    expect(remountedSeparator).toHaveAttribute("aria-valuenow", "45");
    fireEvent.keyDown(remountedSeparator, { key: "Home" });
    expect(remountedSeparator).toHaveAttribute("aria-valuenow", "43");
  });

  it("opens rows with editable=false or writable=false strictly in read-only mode", async () => {
    const user = userEvent.setup();
    currentFileList = [
      {
        name: "locked.conf",
        path: "locked.conf",
        is_dir: false,
        size: 128,
        editable: false,
      },
    ];
    readServerFileContentMock.mockResolvedValueOnce({
      path: "locked.conf",
      content: "readonly=true",
      is_binary: false,
    });

    const { unmount } = renderPage();
    await user.click(await screen.findByText("locked.conf"));

    const branchTextarea = await screen.findByRole("textbox");
    expect(branchTextarea).toHaveAttribute("readonly");
    expect(screen.queryByRole("button", { name: /^save$/i })).not.toBeInTheDocument();
    unmount();

    listLiveStateFilesMock.mockResolvedValueOnce({
      items: [
        {
          name: "world-data.json",
          path: "/world/world-data.json",
          is_dir: false,
          size: 64,
          modified_at: 1_700_000_000,
          file_class: "C",
          is_dynamic_class_c: true,
          writable: false,
        },
      ],
    });
    readLiveStateFileContentMock.mockResolvedValueOnce({
      server_id: "srv-1",
      path: "/world/world-data.json",
      content: '{"ok":true}',
      encoding: "utf-8",
      size: 11,
      is_dynamic_class_c: true,
    });

    renderPage("srv-1", ["/servers/srv-1/files?view=live-state"]);
    await user.click(await screen.findByText("world-data.json"));
    const liveTextarea = await screen.findByRole("textbox");
    expect(liveTextarea).toHaveAttribute("readonly");
    expect(screen.queryByRole("button", { name: "Save Live State" })).not.toBeInTheDocument();
  });

  it("allows Logs-only users to render and query Logs without being blocked by !canAccessFiles", async () => {
    vi.spyOn(serversUtils, "useFleetPermissions").mockReturnValue({
      canFiles: () => false,
      canViewLogs: () => true,
    } as unknown as ReturnType<typeof serversUtils.useFleetPermissions>);

    listServerFilesMock.mockImplementation((_srv: string, _path?: string, _branch?: string, scope?: string) => {
      if (scope === "logs") {
        return Promise.resolve([
          {
            name: "latest.log",
            path: "logs/latest.log",
            is_dir: false,
            size: 256,
            modified_at: new Date().toISOString(),
            editable: false,
            log_category: "server_log",
          },
        ]);
      }
      return Promise.resolve([]);
    });

    renderPage("srv-1", ["/servers/srv-1/files"]);
    expect(await screen.findByText("latest.log")).toBeInTheDocument();
    expect(screen.queryByText("Access Denied")).not.toBeInTheDocument();
    expect(screen.queryByTestId("files-view-switcher")).not.toBeInTheDocument();
  });

  it("blocks New File collision in modal and reports partial bulk delete results honestly", async () => {
    const user = userEvent.setup();
    renderPage();

    // New File collision guard blocks overwriting existing server.properties
    await user.click(await screen.findByRole("button", { name: /new file/i }));
    const newDialog = await screen.findByRole("dialog");
    await user.type(within(newDialog).getByLabelText("File name"), "server.properties");
    await user.click(within(newDialog).getByRole("button", { name: /create & edit/i }));
    expect(within(newDialog).getByText(/already exists/i)).toBeInTheDocument();
    expect(writeServerFileContentMock).not.toHaveBeenCalled();
    await user.click(within(newDialog).getByRole("button", { name: "Cancel" }));

    // Partial bulk delete: server.properties succeeds, world fails -> world stays selected
    deleteServerFileMock.mockImplementation((_srv: string, path: string) => {
      if (path === "world") return Promise.reject(new Error("Directory locked"));
      return Promise.resolve();
    });

    await user.click(screen.getByRole("checkbox", { name: "Select all" }));
    await user.click(screen.getByRole("button", { name: /delete selected \(2\)/i }));
    const confirmDialog = await screen.findByRole("dialog");
    await user.click(within(confirmDialog).getByRole("button", { name: /^delete$/i }));

    await waitFor(() => {
      expect(toast).toHaveBeenCalledWith(
        "error",
        "Partial delete completed",
        expect.stringContaining("world"),
      );
    });
    expect(screen.getByRole("checkbox", { name: "Select server.properties" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select world" })).toBeChecked();
  });

  it("jumps to the highlighted entry page, marks the row, and strips highlight from the URL", async () => {
    currentFileList = [
      ...Array.from({ length: 55 }, (_, i) => ({
        name: `a-mod-${String(i).padStart(2, "0")}.jar`,
        path: `mods/a-mod-${String(i).padStart(2, "0")}.jar`,
        is_dir: false,
        size: 100,
        modified_at: new Date(Date.now() - 60_000).toISOString(),
        editable: false,
      })),
      {
        name: "z-mod.jar",
        path: "mods/z-mod.jar",
        is_dir: false,
        size: 100,
        modified_at: new Date(Date.now() - 60_000).toISOString(),
        editable: false,
      },
    ];
    let capturedSearch = "";
    function LocationProbe() {
      const { search } = useLocation();
      useEffect(() => {
        capturedSearch = search;
      }, [search]);
      return null;
    }
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    qc.setQueryData(["auth", "me"], filesUser);
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-1/files?path=mods&highlight=z-mod.jar"]}>
          <LocationProbe />
          <Routes>
            <Route path="/servers/:serverId/files" element={<ServerFilesPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const row = await screen.findByRole("row", { name: /z-mod\.jar/ });
    expect(row).toHaveAttribute("data-highlighted", "true");
    expect(within(row).getByTestId("files-highlight-indicator")).toBeInTheDocument();
    expect(screen.queryByText("a-mod-00.jar")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(capturedSearch).not.toContain("highlight=");
      expect(capturedSearch).toContain("path=mods");
    });
  });

  it("keeps the highlight pagination jump when a branch switch lands on a cached listing", async () => {
    currentFileList = [
      ...Array.from({ length: 55 }, (_, i) => ({
        name: `a-mod-${String(i).padStart(2, "0")}.jar`,
        path: `mods/a-mod-${String(i).padStart(2, "0")}.jar`,
        is_dir: false,
        size: 100,
        modified_at: new Date(Date.now() - 60_000).toISOString(),
        editable: false,
      })),
      {
        name: "z-mod.jar",
        path: "mods/z-mod.jar",
        is_dir: false,
        size: 100,
        modified_at: new Date(Date.now() - 60_000).toISOString(),
        editable: false,
      },
    ];
    let capturedSearch = "";
    function BranchSwitchProbe() {
      const navigate = useNavigate();
      const { search } = useLocation();
      useEffect(() => {
        capturedSearch = search;
      }, [search]);
      return (
        <button
          type="button"
          onClick={() =>
            navigate("/servers/srv-1/files?path=mods&branch=dev&highlight=z-mod.jar")
          }
        >
          switch-branch-reveal
        </button>
      );
    }
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    qc.setQueryData(["auth", "me"], filesUser);
    qc.setQueryData(queryKeys.files.list("srv-1", "mods", "dev"), [...currentFileList]);
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-1/files?path=mods"]}>
          <BranchSwitchProbe />
          <ServerBranchContext.Provider
            value={{ branch: "main", setBranch: vi.fn(), selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), gitBacked: true, serverMode: "advanced" }}
          >
            <Routes>
              <Route path="/servers/:serverId/files" element={<ServerFilesPage />} />
            </Routes>
          </ServerBranchContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("a-mod-00.jar")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "switch-branch-reveal" }));

    const row = await screen.findByRole("row", { name: /z-mod\.jar/ });
    expect(row).toHaveAttribute("data-highlighted", "true");
    expect(screen.queryByText("a-mod-00.jar")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(capturedSearch).not.toContain("highlight=");
      expect(capturedSearch).toContain("branch=dev");
    });
  });
});
