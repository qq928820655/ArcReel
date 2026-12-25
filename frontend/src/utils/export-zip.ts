/**
 * 项目导出：走 `/export/manifest` 清单并发拉取条目，边拉边写 ZIP（ZIP64 + STORE）。
 *
 * 归档布局与服务端 `write_export_archive` 对齐：项目根目录条目 → `arcreel-export.json`
 * 信封 → 清单顺序的其余文件 → 中央目录。浏览器支持 File System Access API 时流式写盘，
 * 不支持时调用方回退到服务端单流导出。
 */

import type { ExportFileManifest } from "@/types";
import { fetchExportEntries } from "./export-fetch";
import { ZipWriter, type ZipSink } from "./zip-stream";

const ARCHIVE_MANIFEST_NAME = "arcreel-export.json";

/** 流式写盘能力探测：`showSaveFilePicker` 只存在于安全上下文（https 或 localhost）。 */
export function canStreamToDisk(): boolean {
  return typeof (globalThis as { showSaveFilePicker?: unknown }).showSaveFilePicker === "function";
}

interface SaveFilePickerOptions {
  suggestedName?: string;
  types?: { description: string; accept: Record<string, string[]> }[];
}

type SaveFilePicker = (options: SaveFilePickerOptions) => Promise<{
  createWritable(): Promise<ZipSink>;
}>;

export type PickSinkResult =
  | { kind: "sink"; sink: ZipSink }
  | { kind: "cancelled" }
  | { kind: "unsupported" };

/**
 * 弹系统保存框拿到可写文件。用户取消返回 `cancelled`（静默结束）；保存框不可用或被浏览器拒绝
 * 返回 `unsupported`，由调用方回退到服务端单流导出。
 */
export async function pickExportSink(downloadName: string): Promise<PickSinkResult> {
  const picker = (globalThis as { showSaveFilePicker?: SaveFilePicker }).showSaveFilePicker;
  if (!picker) return { kind: "unsupported" };
  try {
    const handle = await picker({
      suggestedName: downloadName,
      types: [{ description: "ZIP archive", accept: { "application/zip": [".zip"] } }],
    });
    return { kind: "sink", sink: await handle.createWritable() };
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") return { kind: "cancelled" };
    return { kind: "unsupported" };
  }
}

/** 把清单里的文件写成 ZIP；`sink` 由调用方给出（流式写盘）。 */
export async function writeExportZip(
  manifest: ExportFileManifest,
  sink: ZipSink,
  options: {
    token: string | null;
    signal?: AbortSignal;
    onProgress?: (done: number, total: number, path: string) => void;
  },
): Promise<void> {
  const projectName = manifest.project_name;
  const writer = new ZipWriter(sink);
  const envelope = new TextEncoder().encode(JSON.stringify(manifest.manifest, null, 2));
  const emittedDirectories = new Set<string>();
  const ensureDirectory = async (path: string): Promise<void> => {
    if (!path || emittedDirectories.has(path)) return;
    const slash = path.lastIndexOf("/");
    if (slash > 0) await ensureDirectory(path.slice(0, slash));
    emittedDirectories.add(path);
    await writer.addDirectory(`${projectName}/${path}`);
  };
  try {
    await writer.addDirectory(projectName);
    await writer.addFile(`${projectName}/${ARCHIVE_MANIFEST_NAME}`, envelope, envelope.length);
    for await (const { entry, bytes } of fetchExportEntries(projectName, manifest.entries, {
      urls: manifest.urls,
      token: options.token,
      signal: options.signal,
      onProgress: options.onProgress,
    })) {
      const slash = entry.path.lastIndexOf("/");
      if (slash > 0) await ensureDirectory(entry.path.slice(0, slash));
      await writer.addFile(`${projectName}/${entry.path}`, bytes, bytes.length);
    }
    await writer.close();
  } catch (err) {
    await sink.abort?.();
    throw err;
  }
}
