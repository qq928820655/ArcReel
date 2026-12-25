/**
 * 流式写 ZIP（ZIP64 + STORE + data descriptor），供浏览器边下载边落盘。
 *
 * 归档布局与 `server/services/project/project_archive.py` 的 `write_export_archive` 对齐：
 * 先写项目根目录条目与 `arcreel-export.json` 信封，再按清单顺序写其余条目，最后写中央目录。
 * 所有条目都用 STORE（清单里的结构文件已内联压缩过，媒体本身不可再压），写完后由
 * `zipfile` 等标准库读取时仍校验 CRC。
 */

import i18n from "@/i18n";
import { crc32 } from "./crc32";

const LOCAL_HEADER_SIGNATURE = 0x04034b50;
const DATA_DESCRIPTOR_SIGNATURE = 0x08074b50;
const CENTRAL_HEADER_SIGNATURE = 0x02014b50;
const EOCD_SIGNATURE = 0x06054b50;
const ZIP64_EOCD_SIGNATURE = 0x06064b50;
const ZIP64_LOCATOR_SIGNATURE = 0x07064b50;
const ZIP64_LIMIT = 0xffffffff;
const ZIP64_VERSION = 45;
const ZIP64_EXTRA_ID = 0x0001;
const FLAG_DATA_DESCRIPTOR = 0x0008;
const FLAG_UTF8 = 0x0800;

/** 写出目标：`FileSystemWritableFileStream` 与内存 Blob 组装都用这一个接口。 */
export interface ZipSink {
  write(chunk: Uint8Array): Promise<void> | void;
  close(): Promise<void> | void;
  /** 中途失败时丢弃已写内容；不提供时由调用方自行清理。 */
  abort?: () => Promise<void> | void;
}

interface CentralRecord {
  nameBytes: Uint8Array;
  crc: number;
  size: number;
  offset: number;
  dosTime: number;
  dosDate: number;
  externalAttr: number;
}

function dosDateTime(date: Date): { dosTime: number; dosDate: number } {
  const year = Math.max(1980, date.getFullYear());
  const dosDate = ((year - 1980) << 9) | ((date.getMonth() + 1) << 5) | date.getDate();
  const dosTime = (date.getHours() << 11) | (date.getMinutes() << 5) | Math.floor(date.getSeconds() / 2);
  return { dosTime, dosDate };
}

function encodeName(name: string): Uint8Array {
  return new TextEncoder().encode(name);
}

function needsUtf8Flag(nameBytes: Uint8Array): boolean {
  for (let i = 0; i < nameBytes.length; i += 1) if (nameBytes[i] >= 0x80) return true;
  return false;
}

function u16(view: DataView, offset: number, value: number): void {
  view.setUint16(offset, value, true);
}

function u32(view: DataView, offset: number, value: number): void {
  view.setUint32(offset, value >>> 0, true);
}

function u64(view: DataView, offset: number, value: number): void {
  view.setBigUint64(offset, BigInt(value), true);
}

function localHeader(
  nameBytes: Uint8Array,
  dosTime: number,
  dosDate: number,
  flags: number,
  zip64: boolean,
): Uint8Array {
  const extra = zip64 ? new Uint8Array(20) : new Uint8Array(0);
  if (zip64) {
    const extraView = new DataView(extra.buffer);
    u16(extraView, 0, ZIP64_EXTRA_ID);
    u16(extraView, 2, 16);
    u64(extraView, 4, 0);
    u64(extraView, 12, 0);
  }
  const header = new Uint8Array(30 + nameBytes.length + extra.length);
  const view = new DataView(header.buffer);
  u32(view, 0, LOCAL_HEADER_SIGNATURE);
  u16(view, 4, zip64 ? ZIP64_VERSION : 20);
  u16(view, 6, flags);
  u16(view, 8, 0);
  u16(view, 10, dosTime);
  u16(view, 12, dosDate);
  u32(view, 14, 0);
  u32(view, 18, 0);
  u32(view, 22, 0);
  u16(view, 26, nameBytes.length);
  u16(view, 28, extra.length);
  header.set(nameBytes, 30);
  header.set(extra, 30 + nameBytes.length);
  return header;
}

function dataDescriptor(crc: number, size: number, zip64: boolean): Uint8Array {
  if (zip64) {
    const descriptor = new Uint8Array(24);
    const view = new DataView(descriptor.buffer);
    u32(view, 0, DATA_DESCRIPTOR_SIGNATURE);
    u32(view, 4, crc);
    u64(view, 8, size);
    u64(view, 16, size);
    return descriptor;
  }
  const descriptor = new Uint8Array(16);
  const view = new DataView(descriptor.buffer);
  u32(view, 0, DATA_DESCRIPTOR_SIGNATURE);
  u32(view, 4, crc);
  u32(view, 8, size);
  u32(view, 12, size);
  return descriptor;
}

function centralHeader(record: CentralRecord, flags: number): Uint8Array {
  const sizeNeedsZip64 = record.size >= ZIP64_LIMIT;
  const offsetNeedsZip64 = record.offset >= ZIP64_LIMIT;
  const extraValues: number[] = [];
  if (sizeNeedsZip64) extraValues.push(record.size, record.size);
  if (offsetNeedsZip64) extraValues.push(record.offset);
  const extra = new Uint8Array(extraValues.length === 0 ? 0 : 4 + extraValues.length * 8);
  if (extra.length > 0) {
    const extraView = new DataView(extra.buffer);
    u16(extraView, 0, ZIP64_EXTRA_ID);
    u16(extraView, 2, extraValues.length * 8);
    extraValues.forEach((value, index) => u64(extraView, 4 + index * 8, value));
  }
  const zip64 = sizeNeedsZip64 || offsetNeedsZip64;
  const header = new Uint8Array(46 + record.nameBytes.length + extra.length);
  const view = new DataView(header.buffer);
  u32(view, 0, CENTRAL_HEADER_SIGNATURE);
  view.setUint8(4, zip64 ? ZIP64_VERSION : 20);
  view.setUint8(5, 3);
  view.setUint8(6, zip64 ? ZIP64_VERSION : 20);
  view.setUint8(7, 0);
  u16(view, 8, flags);
  u16(view, 10, 0);
  u16(view, 12, record.dosTime);
  u16(view, 14, record.dosDate);
  u32(view, 16, record.crc);
  u32(view, 20, sizeNeedsZip64 ? 0xffffffff : record.size);
  u32(view, 24, sizeNeedsZip64 ? 0xffffffff : record.size);
  u16(view, 28, record.nameBytes.length);
  u16(view, 30, extra.length);
  u16(view, 32, 0);
  u16(view, 34, 0);
  u16(view, 36, 0);
  u32(view, 38, record.externalAttr);
  u32(view, 42, offsetNeedsZip64 ? 0xffffffff : record.offset);
  header.set(record.nameBytes, 46);
  header.set(extra, 46 + record.nameBytes.length);
  return header;
}

export class ZipWriter {
  private readonly sink: ZipSink;
  private readonly now: Date;
  private readonly records: CentralRecord[] = [];
  private offset = 0;
  private closed = false;

  constructor(sink: ZipSink, options: { now?: Date } = {}) {
    this.sink = sink;
    this.now = options.now ?? new Date();
  }

  private async write(chunk: Uint8Array): Promise<void> {
    if (chunk.length === 0) return;
    await this.sink.write(chunk);
    this.offset += chunk.length;
  }

  /** 写目录条目：与 Python 侧 `_write_directory_entry` 同形（`0o40755` 权限位，无内容）。 */
  async addDirectory(name: string): Promise<void> {
    const normalized = name.endsWith("/") ? name : `${name}/`;
    const nameBytes = encodeName(normalized);
    const { dosTime, dosDate } = dosDateTime(this.now);
    const flags = needsUtf8Flag(nameBytes) ? FLAG_UTF8 : 0;
    const headerOffset = this.offset;
    await this.write(localHeader(nameBytes, dosTime, dosDate, flags, false));
    this.records.push({
      nameBytes,
      crc: 0,
      size: 0,
      offset: headerOffset,
      dosTime,
      dosDate,
      externalAttr: ((0o40755 & 0xffff) << 16) >>> 0,
    });
  }

  /**
   * 写文件条目。`chunks` 可以是一次性字节，也可以是流式分块；`size` 是清单给出的字节数，
   * 用于在写本地头时决定是否启用 ZIP64，并校验实际写入长度。
   */
  async addFile(
    name: string,
    chunks: Uint8Array | Iterable<Uint8Array> | AsyncIterable<Uint8Array>,
    size: number,
  ): Promise<void> {
    const nameBytes = encodeName(name);
    const { dosTime, dosDate } = dosDateTime(this.now);
    const flags = FLAG_DATA_DESCRIPTOR | (needsUtf8Flag(nameBytes) ? FLAG_UTF8 : 0);
    const zip64 = size >= ZIP64_LIMIT;
    const headerOffset = this.offset;
    await this.write(localHeader(nameBytes, dosTime, dosDate, flags, zip64));
    let crc = 0;
    let written = 0;
    const consume = async (chunk: Uint8Array) => {
      if (chunk.length === 0) return;
      crc = crc32(chunk, crc);
      written += chunk.length;
      await this.write(chunk);
    };
    if (chunks instanceof Uint8Array) {
      await consume(chunks);
    } else if (Symbol.asyncIterator in (chunks as object)) {
      for await (const chunk of chunks as AsyncIterable<Uint8Array>) await consume(chunk);
    } else {
      for (const chunk of chunks as Iterable<Uint8Array>) await consume(chunk);
    }
    if (written !== size) {
      throw new Error(
        i18n.t("errors:export_zip_entry_size_mismatch", { name, expected: size, actual: written }),
      );
    }
    await this.write(dataDescriptor(crc, written, zip64));
    this.records.push({
      nameBytes,
      crc,
      size: written,
      offset: headerOffset,
      dosTime,
      dosDate,
      externalAttr: (0o100644 << 16) >>> 0,
    });
  }

  async close(): Promise<void> {
    if (this.closed) return;
    this.closed = true;
    const centralOffset = this.offset;
    for (const record of this.records) {
      const flags = FLAG_DATA_DESCRIPTOR | (needsUtf8Flag(record.nameBytes) ? FLAG_UTF8 : 0);
      const isDir = record.nameBytes[record.nameBytes.length - 1] === 0x2f;
      await this.write(centralHeader(record, isDir ? (flags & ~FLAG_DATA_DESCRIPTOR) : flags));
    }
    const centralSize = this.offset - centralOffset;
    const count = this.records.length;
    const needsZip64 = count > 0xffff || centralOffset >= ZIP64_LIMIT || centralSize >= ZIP64_LIMIT;
    if (needsZip64) {
      const eocd64Offset = this.offset;
      const eocd64 = new Uint8Array(56);
      const view = new DataView(eocd64.buffer);
      u32(view, 0, ZIP64_EOCD_SIGNATURE);
      u64(view, 4, 44);
      u16(view, 12, ZIP64_VERSION);
      u16(view, 14, ZIP64_VERSION);
      u32(view, 16, 0);
      u32(view, 20, 0);
      u64(view, 24, count);
      u64(view, 32, count);
      u64(view, 40, centralSize);
      u64(view, 48, centralOffset);
      await this.write(eocd64);
      const locator = new Uint8Array(20);
      const locatorView = new DataView(locator.buffer);
      u32(locatorView, 0, ZIP64_LOCATOR_SIGNATURE);
      u32(locatorView, 4, 0);
      u64(locatorView, 8, eocd64Offset);
      u32(locatorView, 16, 1);
      await this.write(locator);
    }
    const eocd = new Uint8Array(22);
    const eocdView = new DataView(eocd.buffer);
    u32(eocdView, 0, EOCD_SIGNATURE);
    u16(eocdView, 4, 0);
    u16(eocdView, 6, 0);
    u16(eocdView, 8, needsZip64 ? 0xffff : count);
    u16(eocdView, 10, needsZip64 ? 0xffff : count);
    u32(eocdView, 12, needsZip64 ? 0xffffffff : centralSize);
    u32(eocdView, 16, needsZip64 ? 0xffffffff : centralOffset);
    u16(eocdView, 20, 0);
    await this.write(eocd);
    await this.sink.close();
  }
}
