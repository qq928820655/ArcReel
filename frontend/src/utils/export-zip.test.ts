import { afterEach, describe, expect, it, vi } from "vitest";
import { canStreamToDisk, pickExportSink, writeExportZip } from "./export-zip";
import { sha256Hex } from "./sha256";
import type { ExportFileEntry, ExportFileManifest } from "@/types";

const URLS: ExportFileManifest["urls"] = {
  public: "/api/v1/files/{project}/{path}",
  protected: "/api/v1/projects/{project}/file-view/content?path={path}&download=1",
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

function manifestWith(entries: ExportFileEntry[]): ExportFileManifest {
  return {
    project_name: "demo",
    scope: "current",
    manifest: { format_version: 2, project_name: "demo" },
    entries,
    download_name: "demo-20261225-120000.zip",
    urls: URLS,
    diagnostics: { blocking: [], auto_fixed: [], warnings: [] },
  };
}

function memorySink() {
  const parts: Uint8Array[] = [];
  let aborted = false;
  let closed = false;
  return {
    sink: {
      write(chunk: Uint8Array) {
        parts.push(chunk.slice());
      },
      close() {
        closed = true;
      },
      abort() {
        aborted = true;
      },
    },
    bytes() {
      const total = parts.reduce((n, part) => n + part.length, 0);
      const out = new Uint8Array(total);
      let offset = 0;
      for (const part of parts) {
        out.set(part, offset);
        offset += part.length;
      }
      return out;
    },
    get aborted() {
      return aborted;
    },
    get closed() {
      return closed;
    },
  };
}

/** 从中央目录里读出所有条目名，顺序与写入顺序一致。 */
function centralNames(bytes: Uint8Array): string[] {
  const view = new DataView(bytes.buffer, bytes.byteOffset);
  const eocd = bytes.length - 22;
  const count = view.getUint16(eocd + 10, true);
  let offset = view.getUint32(eocd + 16, true);
  const decoder = new TextDecoder();
  const names: string[] = [];
  for (let i = 0; i < count; i += 1) {
    if (view.getUint32(offset, true) !== 0x02014b50) throw new Error("bad central header");
    const nameLength = view.getUint16(offset + 28, true);
    const extraLength = view.getUint16(offset + 30, true);
    const commentLength = view.getUint16(offset + 32, true);
    names.push(decoder.decode(bytes.subarray(offset + 46, offset + 46 + nameLength)));
    offset += 46 + nameLength + extraLength + commentLength;
  }
  return names;
}

describe("canStreamToDisk / pickExportSink", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("reports unsupported when the browser has no file picker", async () => {
    expect(canStreamToDisk()).toBe(false);
    await expect(pickExportSink("demo.zip")).resolves.toEqual({ kind: "unsupported" });
  });

  it("treats a user cancellation as cancelled and a picker error as unsupported", async () => {
    const cancel = vi.fn().mockRejectedValue(new DOMException("cancel", "AbortError"));
    vi.stubGlobal("showSaveFilePicker", cancel);
    await expect(pickExportSink("demo.zip")).resolves.toEqual({ kind: "cancelled" });

    const broken = vi.fn().mockRejectedValue(new Error("denied"));
    vi.stubGlobal("showSaveFilePicker", broken);
    await expect(pickExportSink("demo.zip")).resolves.toEqual({ kind: "unsupported" });
  });

  it("returns the writable sink from the picker", async () => {
    const sink = memorySink();
    const picker = vi.fn().mockResolvedValue({ createWritable: vi.fn().mockResolvedValue(sink.sink) });
    vi.stubGlobal("showSaveFilePicker", picker);

    const picked = await pickExportSink("demo.zip");
    expect(picker).toHaveBeenCalledWith(expect.objectContaining({ suggestedName: "demo.zip" }));
    expect(picked).toEqual({ kind: "sink", sink: sink.sink });
  });
});

describe("writeExportZip", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("writes the envelope first, then files in manifest order with parent directories", async () => {
    const sink = memorySink();
    const manifest = manifestWith([
      inlineEntry("project.json", "{}"),
      inlineEntry("characters/Hero.png", "hero"),
      inlineEntry("characters/sub/Ref.png", "ref"),
      inlineEntry("output/final.mp4", "mp4"),
    ]);
    await writeExportZip(manifest, sink.sink, { token: null });

    expect(sink.closed).toBe(true);
    expect(centralNames(sink.bytes())).toEqual([
      "demo/",
      "demo/arcreel-export.json",
      "demo/project.json",
      "demo/characters/",
      "demo/characters/Hero.png",
      "demo/characters/sub/",
      "demo/characters/sub/Ref.png",
      "demo/output/",
      "demo/output/final.mp4",
    ]);
  });

  it("aborts the sink when a downloaded entry fails verification", async () => {
    const sink = memorySink();
    const bad = inlineEntry("project.json", "{}");
    bad.sha256 = "0".repeat(64);
    vi.stubGlobal("fetch", vi.fn());

    await expect(writeExportZip(manifestWith([bad]), sink.sink, { token: null })).rejects.toThrow("摘要不符");
    expect(sink.aborted).toBe(true);
    expect(sink.closed).toBe(false);
  });
});
