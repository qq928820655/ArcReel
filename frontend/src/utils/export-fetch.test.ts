import { afterEach, describe, expect, it, vi } from "vitest";
import { exportEntryUrl, fetchExportEntries } from "./export-fetch";
import { sha256Hex } from "./sha256";
import type { ExportFileEntry, ExportFileManifest } from "@/types";

const URLS: ExportFileManifest["urls"] = {
  public: "/api/v1/files/{project}/{path}",
  protected: "/api/v1/projects/{project}/file-view/content?path={path}&download=1",
};

function entry(overrides: Partial<ExportFileEntry> & Pick<ExportFileEntry, "path">): ExportFileEntry {
  return {
    size: 0,
    sha256: sha256Hex(new Uint8Array()),
    mode: "public",
    ...overrides,
  };
}

function okResponse(bytes: Uint8Array): Response {
  return {
    ok: true,
    status: 200,
    arrayBuffer: async () => bytes.slice().buffer,
  } as unknown as Response;
}

describe("exportEntryUrl", () => {
  it("encodes public media paths per segment and leaves them without auth", () => {
    const target = exportEntryUrl(URLS, "proj a", entry({ path: "characters/主角 一.png" }));
    expect(target).toEqual({
      url: "/api/v1/files/proj%20a/characters/%E4%B8%BB%E8%A7%92%20%E4%B8%80.png",
      needsAuth: false,
    });
  });

  it("uses the protected endpoint with the source path for protected entries", () => {
    const target = exportEntryUrl(URLS, "demo", entry({ path: "output/final.mp4", mode: "protected" }));
    expect(target).toEqual({
      url: "/api/v1/projects/demo/file-view/content?path=output%2Ffinal.mp4&download=1",
      needsAuth: true,
    });
  });

  it("downloads memory sidecar entries from their source path", () => {
    const target = exportEntryUrl(
      URLS,
      "demo",
      entry({ path: "arcreel-memory/MEMORY.md", source_path: ".arcreel/memory/MEMORY.md", mode: "protected" }),
    );
    expect(target.url).toContain(encodeURIComponent(".arcreel/memory/MEMORY.md"));
  });
});

describe("fetchExportEntries", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("verifies inline bytes and returns entries in manifest order", async () => {
    const payload = new TextEncoder().encode("hello");
    const entries: ExportFileEntry[] = [
      entry({ path: "a.txt", mode: "inline", size: payload.length, sha256: sha256Hex(payload), content_base64: btoa("hello") }),
      entry({ path: "b.txt", mode: "inline", size: payload.length, sha256: sha256Hex(payload), content_base64: btoa("hello") }),
    ];
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    const received: string[] = [];
    for await (const item of fetchExportEntries("demo", entries, { urls: URLS, token: null })) {
      received.push(item.entry.path);
    }
    expect(received).toEqual(["a.txt", "b.txt"]);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("sends Bearer only for protected entries and rejects a digest mismatch", async () => {
    const bytes = new TextEncoder().encode("secret");
    const entries: ExportFileEntry[] = [
      entry({ path: "output/final.mp4", mode: "protected", size: bytes.length, sha256: sha256Hex(bytes) }),
      entry({ path: "public/a.png", mode: "public", size: 0, sha256: "0".repeat(64) }),
    ];
    const fetchMock = vi.fn(async (url: string, _init?: RequestInit) => {
      if (url.includes("file-view/content")) return okResponse(bytes);
      return okResponse(new Uint8Array());
    });
    vi.stubGlobal("fetch", fetchMock);

    const iterator = fetchExportEntries("demo", entries, { urls: URLS, token: "tok" });
    await expect(iterator.next()).resolves.toMatchObject({ value: { entry: entries[0] } });
    await expect(iterator.next()).rejects.toThrow("摘要不符");
    const protectedCall = fetchMock.mock.calls.find(([url]) => String(url).includes("file-view/content"));
    expect(new Headers(protectedCall?.[1]?.headers).get("Authorization")).toBe("Bearer tok");
    const publicCall = fetchMock.mock.calls.find(([url]) => String(url).includes("/files/"));
    expect(new Headers(publicCall?.[1]?.headers).get("Authorization")).toBeNull();
  });
});
