/**
 * gzip 解压（DEFLATE 的 stored / fixed / dynamic 三种块）。
 *
 * 导出清单的内联条目在服务端 gzip 压缩后随 JSON 携带，浏览器里解压不能只靠
 * `DecompressionStream`（jsdom 与非安全上下文没有），这里给出纯 JS 实现。
 * 有原生 `DecompressionStream` 时调用方可以优先走原生，当前实现先保证行为一致与可测。
 */

import { crc32 } from "./crc32";

const MAX_BITS = 15;

class BitReader {
  private readonly buf: Uint8Array;
  private pos = 0;
  private bitBuf = 0;
  private bitCnt = 0;

  constructor(buf: Uint8Array) {
    this.buf = buf;
  }

  private fill(n: number): void {
    while (this.bitCnt < n) {
      if (this.pos >= this.buf.length) throw new Error("deflate stream truncated");
      this.bitBuf = (this.bitBuf | (this.buf[this.pos++] << this.bitCnt)) >>> 0;
      this.bitCnt += 8;
    }
  }

  readBits(n: number): number {
    if (n === 0) return 0;
    this.fill(n);
    const value = this.bitBuf & ((1 << n) - 1);
    this.bitBuf >>>= n;
    this.bitCnt -= n;
    return value;
  }

  align(): void {
    const drop = this.bitCnt & 7;
    this.bitBuf >>>= drop;
    this.bitCnt -= drop;
  }

  readBytes(len: number, out: Uint8Array, outOffset: number): void {
    this.align();
    let remaining = len;
    let offset = outOffset;
    while (remaining > 0 && this.bitCnt >= 8) {
      out[offset++] = this.bitBuf & 0xff;
      this.bitBuf >>>= 8;
      this.bitCnt -= 8;
      remaining -= 1;
    }
    if (remaining > 0) {
      if (this.pos + remaining > this.buf.length) throw new Error("deflate stream truncated");
      out.set(this.buf.subarray(this.pos, this.pos + remaining), offset);
      this.pos += remaining;
    }
  }
}

class Huffman {
  private readonly counts = new Uint16Array(MAX_BITS + 1);
  private readonly symbols: Uint16Array;

  constructor(lengths: Uint8Array) {
    const counts = this.counts;
    for (let i = 0; i < lengths.length; i += 1) {
      const len = lengths[i];
      if (len > MAX_BITS) throw new Error("invalid code length");
      counts[len] += 1;
    }
    counts[0] = 0;
    const offsets = new Uint16Array(MAX_BITS + 1);
    for (let len = 1; len <= MAX_BITS; len += 1) offsets[len] = offsets[len - 1] + counts[len - 1];
    const symbols = new Uint16Array(lengths.length);
    for (let sym = 0; sym < lengths.length; sym += 1) {
      const len = lengths[sym];
      if (len !== 0) symbols[offsets[len]++] = sym;
    }
    this.symbols = symbols;
  }

  decode(reader: BitReader): number {
    let code = 0;
    let first = 0;
    let index = 0;
    for (let len = 1; len <= MAX_BITS; len += 1) {
      code |= reader.readBits(1);
      const count = this.counts[len];
      if (code - count < first) return this.symbols[index + (code - first)];
      index += count;
      first += count;
      first <<= 1;
      code <<= 1;
    }
    throw new Error("invalid huffman code");
  }
}

class OutputBuffer {
  bytes: Uint8Array;
  length = 0;

  constructor(initialSize: number) {
    this.bytes = new Uint8Array(Math.max(initialSize, 1024));
  }

  ensure(extra: number): void {
    if (this.length + extra <= this.bytes.length) return;
    let capacity = this.bytes.length;
    while (capacity < this.length + extra) capacity *= 2;
    const next = new Uint8Array(capacity);
    next.set(this.bytes.subarray(0, this.length));
    this.bytes = next;
  }

  push(byte: number): void {
    this.ensure(1);
    this.bytes[this.length] = byte;
    this.length += 1;
  }

  copyMatch(distance: number, length: number): void {
    if (distance <= 0 || distance > this.length) throw new Error("invalid deflate distance");
    this.ensure(length);
    const start = this.length - distance;
    for (let i = 0; i < length; i += 1) this.bytes[this.length + i] = this.bytes[start + i];
    this.length += length;
  }

  slice(): Uint8Array {
    return this.bytes.slice(0, this.length);
  }
}

const LENGTH_BASE = [
  3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31,
  35, 43, 51, 59, 67, 83, 99, 115, 131, 163, 195, 227, 258,
];
const LENGTH_EXTRA = [
  0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2,
  3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0,
];
const DISTANCE_BASE = [
  1, 2, 3, 4, 5, 7, 9, 13, 17, 25, 33, 49, 65, 97, 129, 193,
  257, 385, 513, 769, 1025, 1537, 2049, 3073, 4097, 6145, 8193, 12289, 16385, 24577,
];
const DISTANCE_EXTRA = [
  0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6,
  7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13, 13,
];
const CODE_LENGTH_ORDER = [16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15];

let fixedLiteralTree: Huffman | null = null;
let fixedDistanceTree: Huffman | null = null;

function fixedTrees(): { literal: Huffman; distance: Huffman } {
  if (!fixedLiteralTree || !fixedDistanceTree) {
    const literalLengths = new Uint8Array(288);
    literalLengths.fill(8, 0, 144);
    literalLengths.fill(9, 144, 256);
    literalLengths.fill(7, 256, 280);
    literalLengths.fill(8, 280, 288);
    fixedLiteralTree = new Huffman(literalLengths);
    fixedDistanceTree = new Huffman(new Uint8Array(32).fill(5));
  }
  return { literal: fixedLiteralTree, distance: fixedDistanceTree };
}

function readDynamicTrees(reader: BitReader): { literal: Huffman; distance: Huffman } {
  const hlit = reader.readBits(5) + 257;
  const hdist = reader.readBits(5) + 1;
  const hclen = reader.readBits(4) + 4;
  if (hlit > 286 || hdist > 32) throw new Error("invalid dynamic block header");
  const codeLengths = new Uint8Array(19);
  for (let i = 0; i < hclen; i += 1) codeLengths[CODE_LENGTH_ORDER[i]] = reader.readBits(3);
  const codeLengthTree = new Huffman(codeLengths);
  const lengths = new Uint8Array(hlit + hdist);
  let index = 0;
  while (index < lengths.length) {
    const symbol = codeLengthTree.decode(reader);
    if (symbol < 16) {
      lengths[index] = symbol;
      index += 1;
    } else if (symbol === 16) {
      if (index === 0) throw new Error("invalid repeat code");
      const repeat = 3 + reader.readBits(2);
      if (index + repeat > lengths.length) throw new Error("invalid repeat length");
      const previous = lengths[index - 1];
      for (let i = 0; i < repeat; i += 1) lengths[index++] = previous;
    } else if (symbol === 17) {
      const repeat = 3 + reader.readBits(3);
      if (index + repeat > lengths.length) throw new Error("invalid repeat length");
      index += repeat;
    } else if (symbol === 18) {
      const repeat = 11 + reader.readBits(7);
      if (index + repeat > lengths.length) throw new Error("invalid repeat length");
      index += repeat;
    } else {
      throw new Error("invalid code length symbol");
    }
  }
  return {
    literal: new Huffman(lengths.subarray(0, hlit)),
    distance: new Huffman(lengths.subarray(hlit)),
  };
}

function inflateBlock(
  reader: BitReader,
  output: OutputBuffer,
  literalTree: Huffman,
  distanceTree: Huffman,
): void {
  for (;;) {
    const symbol = literalTree.decode(reader);
    if (symbol < 256) {
      output.push(symbol);
      continue;
    }
    if (symbol === 256) return;
    if (symbol > 285) throw new Error("invalid length symbol");
    const lengthIndex = symbol - 257;
    const length = LENGTH_BASE[lengthIndex] + reader.readBits(LENGTH_EXTRA[lengthIndex]);
    const distanceSymbol = distanceTree.decode(reader);
    if (distanceSymbol > 29) throw new Error("invalid distance symbol");
    const distance = DISTANCE_BASE[distanceSymbol] + reader.readBits(DISTANCE_EXTRA[distanceSymbol]);
    output.copyMatch(distance, length);
  }
}

function inflateRaw(data: Uint8Array, initialSize: number): Uint8Array {
  const reader = new BitReader(data);
  const output = new OutputBuffer(initialSize);
  let final = false;
  while (!final) {
    final = reader.readBits(1) === 1;
    const blockType = reader.readBits(2);
    if (blockType === 0) {
      reader.align();
      const length = reader.readBits(16);
      const inverse = reader.readBits(16);
      if ((length ^ 0xffff) !== inverse) throw new Error("invalid stored block length");
      output.ensure(length);
      reader.readBytes(length, output.bytes, output.length);
      output.length += length;
    } else if (blockType === 1) {
      const { literal, distance } = fixedTrees();
      inflateBlock(reader, output, literal, distance);
    } else if (blockType === 2) {
      const { literal, distance } = readDynamicTrees(reader);
      inflateBlock(reader, output, literal, distance);
    } else {
      throw new Error("invalid deflate block type");
    }
  }
  return output.slice();
}

function readUint32LE(data: Uint8Array, offset: number): number {
  return (data[offset] | (data[offset + 1] << 8) | (data[offset + 2] << 16) | (data[offset + 3] << 24)) >>> 0;
}

/** 解压 gzip 数据并校验 CRC-32 与原始长度。 */
export function gunzip(data: Uint8Array): Uint8Array {
  if (data.length < 18) throw new Error("gzip stream too short");
  if (data[0] !== 0x1f || data[1] !== 0x8b) throw new Error("invalid gzip magic");
  if (data[2] !== 8) throw new Error("unsupported gzip compression method");
  const flags = data[3];
  let offset = 10;
  if (flags & 0x04) {
    if (offset + 2 > data.length) throw new Error("gzip header truncated");
    const extraLength = data[offset] | (data[offset + 1] << 8);
    offset += 2 + extraLength;
  }
  if (flags & 0x08) {
    while (offset < data.length && data[offset] !== 0) offset += 1;
    offset += 1;
  }
  if (flags & 0x10) {
    while (offset < data.length && data[offset] !== 0) offset += 1;
    offset += 1;
  }
  if (flags & 0x02) offset += 2;
  const trailerStart = data.length - 8;
  if (offset > trailerStart) throw new Error("gzip header truncated");
  const expectedCrc = readUint32LE(data, trailerStart);
  const expectedSize = readUint32LE(data, trailerStart + 4);
  const inflated = inflateRaw(data.subarray(offset, trailerStart), expectedSize);
  if (crc32(inflated) !== expectedCrc) throw new Error("gzip CRC mismatch");
  if ((inflated.length >>> 0) !== expectedSize) throw new Error("gzip size mismatch");
  return inflated;
}
