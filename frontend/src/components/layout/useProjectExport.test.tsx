import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { API } from "@/api";
import { useAppStore } from "@/stores/app-store";
import { sha256Hex } from "@/utils/sha256";
import type { ExportDiagnostics, ExportFileEntry, ExportFileManifest } from "@/types";
import { useProjectExport } from "./useProjectExport";

const CLEAN: ExportDiagnostics = { blocking: [], auto_fixed: [], warnings: [] };
const WARNED: ExportDiagnostics = {
  blocking: [],
  auto_fixed: [{ code: "current_asset_restored_from_version", message: "修复视频引用" }],
  warnings: [],
};

function inlineEntry(path: string, text: string): ExportFileEntry {
  const bytes = new TextEncoder().encode(text);
  return {
    path,
    size: bytes.length,
    sha256: sha256Hex(bytes),
    mode: "inline",
    content_base64: btoa(text),
  };
}

function manifestWith(diagnostics: ExportDiagnostics): ExportFileManifest {
  return {
    project_name: "demo",
    scope: "current",
    manifest: { format_version: 2, project_name: "demo" },
    entries: [inlineEntry("project.json", "{}")],
    download_name: "demo-20260101-080000.zip",
    urls: {
      public: "/api/v1/files/{project}/{path}",
      protected: "/api/v1/projects/{project}/file-view/content?path={path}&download=1",
    },
    diagnostics,
  };
}

function memorySink() {
  let closed = false;
  let aborted = false;
  const sink = {
    write: vi.fn(),
    close: vi.fn(() => {
      closed = true;
    }),
    abort: vi.fn(() => {
      aborted = true;
    }),
  };
  return {
    sink,
    get closed() {
      return closed;
    },
    get aborted() {
      return aborted;
    },
  };
}

function installPicker(sink: ReturnType<typeof memorySink>) {
  const picker = vi.fn().mockResolvedValue({ createWritable: vi.fn().mockResolvedValue(sink.sink) });
  vi.stubGlobal("showSaveFilePicker", picker);
  return picker;
}

function Harness({ onReady }: { onReady: (handle: ReturnType<typeof useProjectExport>) => void }) {
  const handle = useProjectExport();
  onReady(handle);
  return <>{handle.element}</>;
}

async function renderAndExport() {
  let handle: ReturnType<typeof useProjectExport> | null = null;
  render(<Harness onReady={(h) => (handle = h)} />);
  act(() => handle!.open("demo"));
  const dialog = await screen.findByRole("dialog", { name: "选择导出范围" });
  await act(async () => {
    dialog.querySelector<HTMLButtonElement>("button:last-of-type")?.click();
  });
  return () => handle!;
}

describe("useProjectExport", () => {
  beforeEach(() => {
    useAppStore.setState(useAppStore.getInitialState(), true);
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("streams the manifest to the picked file and reports diagnostics", async () => {
    const memory = memorySink();
    const picker = installPicker(memory);
    vi.spyOn(API, "getExportFileManifest").mockResolvedValue(manifestWith(WARNED));
    const token = vi.spyOn(API, "requestExportToken");

    const handle = await renderAndExport();

    await waitFor(() => expect(API.getExportFileManifest).toHaveBeenCalledWith("demo", "current"));
    await waitFor(() => expect(memory.closed).toBe(true));
    expect(picker).toHaveBeenCalledWith(
      expect.objectContaining({ suggestedName: expect.stringMatching(/^demo-\d{8}-\d{6}\.zip$/) }),
    );
    expect(token).not.toHaveBeenCalled();
    await waitFor(() => {
      expect(useAppStore.getState().toast?.text).toContain("项目 ZIP 已导出");
    });
    expect(useAppStore.getState().toast?.text).toContain("1 条诊断");
    expect(await screen.findByRole("dialog", { name: "导出诊断" })).toBeInTheDocument();
    expect(handle().exporting).toBeNull();
  });

  it("stays silent when the save dialog is cancelled", async () => {
    const picker = vi.fn().mockRejectedValue(new DOMException("cancel", "AbortError"));
    vi.stubGlobal("showSaveFilePicker", picker);
    const manifestSpy = vi.spyOn(API, "getExportFileManifest");
    const tokenSpy = vi.spyOn(API, "requestExportToken");

    const handle = await renderAndExport();

    await waitFor(() => expect(picker).toHaveBeenCalled());
    expect(manifestSpy).not.toHaveBeenCalled();
    expect(tokenSpy).not.toHaveBeenCalled();
    expect(useAppStore.getState().toast).toBeNull();
    expect(handle().exporting).toBeNull();
  });

  it("falls back to the server stream when the picker is unavailable", async () => {
    vi.stubGlobal("showSaveFilePicker", vi.fn().mockRejectedValue(new Error("denied")));
    const tokenSpy = vi.spyOn(API, "requestExportToken").mockResolvedValue({
      download_token: "tok",
      expires_in: 300,
      diagnostics: CLEAN,
    });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    await renderAndExport();

    await waitFor(() => expect(tokenSpy).toHaveBeenCalledWith("demo", "current"));
    expect(click).toHaveBeenCalled();
    expect(useAppStore.getState().toast).toBeNull();
  });

  it("aborts the picked file and records a notification when the manifest fails", async () => {
    const memory = memorySink();
    installPicker(memory);
    vi.spyOn(API, "getExportFileManifest").mockRejectedValue(new Error("manifest failed"));

    await renderAndExport();

    await waitFor(() => expect(memory.aborted).toBe(true));
    expect(memory.closed).toBe(false);
    await waitFor(() => {
      expect(useAppStore.getState().workspaceNotifications[0]?.text).toContain("导出失败");
    });
  });
});
