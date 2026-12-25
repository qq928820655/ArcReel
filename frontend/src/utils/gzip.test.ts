import { gzipSync } from "node:zlib";
import { describe, expect, it } from "vitest";
import { gunzip } from "./gzip";

function gzip(text: string, level = 6): Uint8Array {
  return new Uint8Array(gzipSync(new TextEncoder().encode(text), { level }));
}

describe("gunzip", () => {
  it("round-trips empty, short and repetitive payloads", () => {
    for (const text of ["", "a", "hello world", "x".repeat(70000), JSON.stringify({ a: [1, 2, 3] })]) {
      expect(new TextDecoder().decode(gunzip(gzip(text)))).toBe(text);
    }
  });

  it("round-trips binary data with all byte values", () => {
    const bytes = new Uint8Array(4096);
    for (let i = 0; i < bytes.length; i += 1) bytes[i] = (i * 37 + 11) & 0xff;
    const gz = new Uint8Array(gzipSync(bytes));
    expect(gunzip(gz)).toEqual(bytes);
  });

  it("handles a header with a stored file name and comment", () => {
    const gz = new Uint8Array(gzipSync(new TextEncoder().encode("named"), { level: 0 }));
    // 在原始 gzip 头里插入 FNAME 与 FCOMMENT 标志与字段，再重新拼出合法头
    const header = new Uint8Array(10 + 6 + 5);
    header.set(gz.subarray(0, 10));
    header[3] = 0x08 | 0x10;
    header.set(new TextEncoder().encode("a.txt"), 10);
    header[15] = 0;
    header.set(new TextEncoder().encode("note"), 16);
    header[20] = 0;
    const rebuilt = new Uint8Array(header.length + gz.length - 10);
    rebuilt.set(header, 0);
    rebuilt.set(gz.subarray(10), header.length);
    expect(new TextDecoder().decode(gunzip(rebuilt))).toBe("named");
  });

  it("rejects corrupt data and CRC mismatches", () => {
    const gz = gzip("payload");
    expect(() => gunzip(new Uint8Array([0, 1, 2]))).toThrow("gzip");
    const corrupted = gz.slice();
    corrupted[corrupted.length - 5] ^= 0xff;
    expect(() => gunzip(corrupted)).toThrow("CRC");
  });
});
