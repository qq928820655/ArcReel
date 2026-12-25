import { createHash } from "node:crypto";
import { describe, expect, it, vi } from "vitest";
import { sha256Hex, sha256HexAsync } from "./sha256";

function nodeSha256(data: Uint8Array): string {
  return createHash("sha256").update(data).digest("hex");
}

describe("sha256Hex", () => {
  it("matches Node crypto across block boundaries", () => {
    for (const length of [0, 1, 55, 56, 57, 63, 64, 65, 127, 128, 1000, 70000]) {
      const data = new Uint8Array(length);
      for (let i = 0; i < length; i += 1) data[i] = (i * 31 + 7) & 0xff;
      expect(sha256Hex(data)).toBe(nodeSha256(data));
    }
  });
});

describe("sha256HexAsync", () => {
  it("falls back to the pure JS implementation when subtle crypto is unavailable", async () => {
    const data = new TextEncoder().encode("fallback");
    expect(await sha256HexAsync(data)).toBe(nodeSha256(data));
  });

  it("uses crypto.subtle when available", async () => {
    const digest = vi.fn().mockResolvedValue(new Uint8Array(32).fill(0xab));
    vi.stubGlobal("crypto", { subtle: { digest } });
    try {
      const data = new TextEncoder().encode("native");
      expect(await sha256HexAsync(data)).toBe("ab".repeat(32));
      expect(digest).toHaveBeenCalledWith("SHA-256", data);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("falls back when subtle crypto rejects", async () => {
    const digest = vi.fn().mockRejectedValue(new Error("not allowed"));
    vi.stubGlobal("crypto", { subtle: { digest } });
    try {
      const data = new TextEncoder().encode("rejected");
      expect(await sha256HexAsync(data)).toBe(nodeSha256(data));
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
