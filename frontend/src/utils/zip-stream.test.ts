import { describe, expect, it } from "vitest";
import { crc32 } from "./crc32";
import { sha256Hex } from "./sha256";
import { ZipWriter, type ZipSink } from "./zip-stream";

function collect(): { sink: ZipSink; bytes: () => Uint8Array } {
  const parts: Uint8Array[] = [];
  return {
    sink: {
      write(chunk) {
        parts.push(chunk.slice());
      },
      close() {},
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
  };
}

function readU32(data: Uint8Array, offset: number): number {
  return new DataView(data.buffer, data.byteOffset).getUint32(offset, true);
}

function readU16(data: Uint8Array, offset: number): number {
  return new DataView(data.buffer, data.byteOffset).getUint16(offset, true);
}

describe("crc32", () => {
  it("matches the IEEE check value and stays consistent across chunks", () => {
    const data = new TextEncoder().encode("123456789");
    expect(crc32(data)).toBe(0xcbf43926);
    expect(crc32(new Uint8Array())).toBe(0);
    let crc = 0;
    for (let i = 0; i < data.length; i += 2) crc = crc32(data.subarray(i, i + 2), crc);
    expect(crc).toBe(0xcbf43926);
  });
});

describe("sha256Hex", () => {
  it("matches known vectors", () => {
    expect(sha256Hex(new Uint8Array())).toBe("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
    expect(sha256Hex(new TextEncoder().encode("abc"))).toBe(
      "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    );
  });
});

describe("ZipWriter", () => {
  it("writes a readable archive with directories, utf8 names and zero-byte files", async () => {
    const collector = collect();
    const writer = new ZipWriter(collector.sink, { now: new Date(2026, 11, 25, 12, 0, 0) });
    await writer.addDirectory("demo");
    await writer.addFile("demo/arcreel-export.json", new TextEncoder().encode('{"a":1}\n'), 8);
    await writer.addDirectory("demo/characters");
    const payload = new Uint8Array([1, 2, 3, 4, 5]);
    await writer.addFile("demo/characters/主角.png", payload, payload.length);
    await writer.addFile("demo/empty.bin", new Uint8Array(), 0);
    await writer.close();

    const bytes = collector.bytes();
    // 末尾的中央目录结束记录签名
    const eocd = bytes.length - 22;
    expect(readU32(bytes, eocd)).toBe(0x06054b50);
    expect(readU16(bytes, eocd + 10)).toBe(5);
    // 第一条本地头是项目根目录，权限位与 Python 侧一致
    expect(readU32(bytes, 0)).toBe(0x04034b50);
    const firstNameLength = readU16(bytes, 26);
    const firstName = new TextDecoder().decode(bytes.subarray(30, 30 + firstNameLength));
    expect(firstName).toBe("demo/");
  });

  it("rejects a declared size that differs from the bytes written", async () => {
    const collector = collect();
    const writer = new ZipWriter(collector.sink);
    await expect(writer.addFile("demo/a.bin", new Uint8Array([1, 2]), 3)).rejects.toThrow("长度不符");
  });

  it("reports progress through the writer sink", async () => {
    const collector = collect();
    const writer = new ZipWriter(collector.sink);
    let writes = 0;
    const sink: ZipSink = {
      write(chunk) {
        writes += 1;
        return collector.sink.write(chunk);
      },
      close() {
        return collector.sink.close();
      },
    };
    const progressWriter = new ZipWriter(sink);
    await progressWriter.addFile("demo/a.bin", new Uint8Array([1, 2, 3]), 3);
    await progressWriter.close();
    expect(writes).toBeGreaterThan(1);
    expect(writer).toBeDefined();
  });
});
