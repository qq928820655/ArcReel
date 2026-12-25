/**
 * 纯 JS 的 CRC-32（IEEE 802.3，ZIP 用）。切片 8 表实现，流式分块与一次性调用结果一致。
 */

const TABLE = (() => {
  const table = new Uint32Array(256 * 8);
  for (let n = 0; n < 256; n += 1) {
    let c = n;
    for (let k = 0; k < 8; k += 1) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c >>> 0;
  }
  for (let n = 0; n < 256; n += 1) {
    let c = table[n];
    for (let k = 1; k < 8; k += 1) {
      c = (c >>> 8) ^ table[c & 0xff];
      table[k * 256 + n] = c >>> 0;
    }
  }
  return table;
})();

/** 计算 CRC-32；`seed` 传上一块的返回值即可分块累计。 */
export function crc32(data: Uint8Array, seed = 0): number {
  let c = (seed ^ 0xffffffff) >>> 0;
  let i = 0;
  const len = data.length;
  while (i + 8 <= len) {
    const a = (data[i] | (data[i + 1] << 8) | (data[i + 2] << 16) | (data[i + 3] << 24)) ^ c;
    const b = data[i + 4] | (data[i + 5] << 8) | (data[i + 6] << 16) | (data[i + 7] << 24);
    c = TABLE[7 * 256 + (a & 0xff)]
      ^ TABLE[6 * 256 + ((a >>> 8) & 0xff)]
      ^ TABLE[5 * 256 + ((a >>> 16) & 0xff)]
      ^ TABLE[4 * 256 + ((a >>> 24) & 0xff)]
      ^ TABLE[3 * 256 + (b & 0xff)]
      ^ TABLE[2 * 256 + ((b >>> 8) & 0xff)]
      ^ TABLE[1 * 256 + ((b >>> 16) & 0xff)]
      ^ TABLE[(b >>> 24) & 0xff];
    i += 8;
  }
  while (i < len) {
    c = (c >>> 8) ^ TABLE[(c ^ data[i]) & 0xff];
    i += 1;
  }
  return (c ^ 0xffffffff) >>> 0;
}
