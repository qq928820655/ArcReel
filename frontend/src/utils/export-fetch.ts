/**
 * 按导出清单并发拉取项目文件：公开媒体走免认证端点、受保护文件带 Bearer、内联条目解码解压，
 * 每个文件校验大小与 SHA-256。供 `useProjectExport` 边拉边写 ZIP 用。
 */

import { throwIfNotOk } from "@/api/transport";
import i18n from "@/i18n";
import type { ExportFileEntry, ExportFileManifest } from "@/types";
import { gunzip } from "./gzip";
import { sha256HexAsync } from "./sha256";

export interface ExportFetchOptions {
  /** 清单给的下载地址模板，默认按服务端返回的 `urls` 传入。 */
  urls: ExportFileManifest["urls"];
  /** 拉取受保护文件时附带的 Bearer。 */
  token: string | null;
  signal?: AbortSignal;
  /** 单个文件拉取并校验完成时回调（done 从 1 开始）。 */
  onProgress?: (done: number, total: number, path: string) => void;
  /** 同时在途的请求数，默认 8。 */
  concurrency?: number;
}

const DEFAULT_CONCURRENCY = 8;

function decodeBase64(value: string): Uint8Array {
  const binary = atob(value);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

function encodePath(path: string): string {
  return path
    .split("/")
    .map((part) => encodeURIComponent(part))
    .join("/");
}

/**
 * 把清单给的地址模板（含 `/api/v1` 前缀）里的 `{project}` / `{path}` 换成本次项目的实际值，
 * 返回可 fetch 的地址与是否需要 Bearer。
 */
export function exportEntryUrl(
  urls: ExportFileManifest["urls"],
  projectName: string,
  entry: ExportFileEntry,
): { url: string; needsAuth: boolean } {
  const source = entry.source_path ?? entry.path;
  const template = entry.mode === "protected" ? urls.protected : urls.public;
  const filled = template
    .replace("{project}", encodeURIComponent(projectName))
    .replace("{path}", entry.mode === "protected" ? encodeURIComponent(source) : encodePath(source));
  return { url: filled, needsAuth: entry.mode === "protected" };
}

async function fetchEntryBytes(
  projectName: string,
  entry: ExportFileEntry,
  options: ExportFetchOptions,
): Promise<Uint8Array> {
  if (entry.mode === "inline") {
    if (entry.content_base64 === undefined) {
      throw new Error(i18n.t("errors:export_entry_missing_content", { path: entry.path }));
    }
    const decoded = decodeBase64(entry.content_base64);
    return entry.content_encoding === "gzip" ? gunzip(decoded) : decoded;
  }
  const { url, needsAuth } = exportEntryUrl(options.urls, projectName, entry);
  const headers = new Headers();
  if (needsAuth && options.token) headers.set("Authorization", `Bearer ${options.token}`);
  const response = await fetch(url, { headers, signal: options.signal });
  await throwIfNotOk(response, i18n.t("errors:export_entry_download_failed", { path: entry.path }));
  return new Uint8Array(await response.arrayBuffer());
}

async function verifyEntry(entry: ExportFileEntry, bytes: Uint8Array): Promise<void> {
  if (bytes.length !== entry.size) {
    throw new Error(
      i18n.t("errors:export_entry_size_mismatch", {
        path: entry.path,
        expected: entry.size,
        actual: bytes.length,
      }),
    );
  }
  const digest = await sha256HexAsync(bytes);
  if (digest !== entry.sha256) {
    throw new Error(i18n.t("errors:export_entry_digest_mismatch", { path: entry.path }));
  }
}

/**
 * 并发拉取清单里的全部条目，按清单顺序给出（每个条目含校验过的字节）。
 * 失败时取消其余在途请求并把第一个错误抛给调用方。
 */
export async function* fetchExportEntries(
  projectName: string,
  entries: ExportFileEntry[],
  options: ExportFetchOptions,
): AsyncGenerator<{ entry: ExportFileEntry; bytes: Uint8Array }> {
  const concurrency = Math.max(1, options.concurrency ?? DEFAULT_CONCURRENCY);
  const controller = new AbortController();
  const forwardAbort = () => controller.abort();
  if (options.signal) {
    if (options.signal.aborted) controller.abort();
    else options.signal.addEventListener("abort", forwardAbort, { once: true });
  }
  const pending = new Map<number, Promise<Uint8Array>>();
  const total = entries.length;
  let nextIndex = 0;
  let done = 0;

  const schedule = (index: number) => {
    const entry = entries[index];
    const promise = fetchEntryBytes(projectName, entry, { ...options, signal: controller.signal }).then(async (bytes) => {
      await verifyEntry(entry, bytes);
      return bytes;
    });
    // 任一失败后其余在途请求会被中止，提前挂上处理避免未捕获的拒绝
    promise.catch(() => {});
    pending.set(index, promise);
  };

  const discardPending = () => {
    for (const promise of pending.values()) promise.catch(() => {});
    pending.clear();
  };

  try {
    while (nextIndex < concurrency && nextIndex < total) {
      schedule(nextIndex);
      nextIndex += 1;
    }
    for (let index = 0; index < total; index += 1) {
      const promise = pending.get(index);
      if (!promise) throw new Error("export task order corrupted");
      let bytes: Uint8Array;
      try {
        bytes = await promise;
      } catch (err) {
        discardPending();
        controller.abort();
        throw err;
      } finally {
        pending.delete(index);
      }
      done += 1;
      options.onProgress?.(done, total, entries[index].path);
      if (nextIndex < total && !controller.signal.aborted) {
        schedule(nextIndex);
        nextIndex += 1;
      }
      yield { entry: entries[index], bytes };
    }
  } finally {
    controller.abort();
    discardPending();
    options.signal?.removeEventListener("abort", forwardAbort);
  }
}
