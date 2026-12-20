/**
 * Himorogi Web Viewer — Pure-JS ZIP Reader & Writer (zero external dependencies).
 *
 * Reader:
 *  - Supports STORE (method 0) and DEFLATE (method 8 via DecompressionStream('deflate-raw')).
 *  - Handles UTF-8 (bit 11 flag) and Japanese Shift-JIS (CP932) filenames cleanly.
 *  - Ignores macOS metadata directories (__MACOSX/) and normalizes paths.
 *
 * Writer:
 *  - Produces standard PKZIP archives (STORE + IEEE 802.3 CRC32 + UTF-8 flag 0x0800).
 *  - Fast and memory-safe even for large 20–100 MB VRM binaries.
 */

const CRC32_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) {
      c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    }
    table[i] = c >>> 0;
  }
  return table;
})();

export function crc32(bytes) {
  let c = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) {
    c = CRC32_TABLE[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
  }
  return (c ^ 0xffffffff) >>> 0;
}

const utf8Encoder = new TextEncoder();
const utf8DecoderStrict = new TextDecoder('utf-8', { fatal: true });
const utf8DecoderLoose = new TextDecoder('utf-8');
let shiftJisDecoder = null;
try {
  shiftJisDecoder = new TextDecoder('shift_jis');
} catch {
  shiftJisDecoder = null;
}

function decodeZipFilename(nameBytes, isUtf8Flag) {
  if (isUtf8Flag) {
    return utf8DecoderLoose.decode(nameBytes);
  }
  try {
    return utf8DecoderStrict.decode(nameBytes);
  } catch {
    if (shiftJisDecoder) {
      return shiftJisDecoder.decode(nameBytes);
    }
    return utf8DecoderLoose.decode(nameBytes);
  }
}

function sanitizeZipPath(rawPath) {
  const normalized = String(rawPath || '')
    .replace(/\\/g, '/')
    .replace(/^\/+/, '');
  const parts = [];
  for (const seg of normalized.split('/')) {
    if (!seg || seg === '.') continue;
    if (seg === '..') {
      if (parts.length > 0) parts.pop();
      continue;
    }
    parts.push(seg);
  }
  return parts.join('/');
}

async function inflateRawBytes(compressedBytes) {
  if (typeof DecompressionStream === 'undefined') {
    throw new Error('このブラウザは DecompressionStream("deflate-raw") に未対応のため、DEFLATE 圧縮 ZIP を展開できません。');
  }
  const ds = new DecompressionStream('deflate-raw');
  const writer = ds.writable.getWriter();
  const writePromise = writer.write(compressedBytes).then(() => writer.close());

  const reader = ds.readable.getReader();
  const chunks = [];
  let totalLen = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    totalLen += value.byteLength;
  }
  await writePromise;

  const out = new Uint8Array(totalLen);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out;
}

function findEocdOffset(view) {
  const len = view.byteLength;
  if (len < 22) return -1;
  const minOffset = Math.max(0, len - 22 - 65535);
  for (let pos = len - 22; pos >= minOffset; pos--) {
    if (view.getUint32(pos, true) === 0x06054b50) {
      const commentLen = view.getUint16(pos + 20, true);
      if (pos + 22 + commentLen === len) {
        return pos;
      }
    }
  }
  return -1;
}

/**
 * Extract all non-directory files from a ZIP ArrayBuffer or Uint8Array.
 * Returns array of { path: string, name: string, bytes: Uint8Array }.
 */
export async function extractZipEntries(inputBuffer) {
  const u8 = inputBuffer instanceof Uint8Array
    ? inputBuffer
    : new Uint8Array(inputBuffer);
  const view = new DataView(u8.buffer, u8.byteOffset, u8.byteLength);

  const eocdOffset = findEocdOffset(view);
  if (eocdOffset < 0) {
    throw new Error('ZIP の End of Central Directory が見つかりません（破損または非 ZIP ファイル）。');
  }

  const totalEntries = view.getUint16(eocdOffset + 10, true);
  const cdSize = view.getUint32(eocdOffset + 12, true);
  const cdOffset = view.getUint32(eocdOffset + 16, true);

  if (totalEntries === 0xffff || cdSize === 0xffffffff || cdOffset === 0xffffffff) {
    throw new Error('ZIP64 形式の大容量アーカイブは Phase 1 の軽量 ZIP リーダーでは未対応です。展開したフォルダを直接ドロップしてください。');
  }

  const entries = [];
  let ptr = cdOffset;
  const cdEnd = cdOffset + cdSize;

  for (let i = 0; i < totalEntries && ptr < cdEnd; i++) {
    if (ptr + 46 > u8.byteLength || view.getUint32(ptr, true) !== 0x02014b50) {
      throw new Error(`ZIP Central Directory ヘッダが不正です (entry #${i})。`);
    }

    const flags = view.getUint16(ptr + 8, true);
    const method = view.getUint16(ptr + 10, true);
    const compressedSize = view.getUint32(ptr + 20, true);
    const uncompressedSize = view.getUint32(ptr + 24, true);
    const nameLen = view.getUint16(ptr + 28, true);
    const extraLen = view.getUint16(ptr + 30, true);
    const commentLen = view.getUint16(ptr + 32, true);
    const localHeaderOffset = view.getUint32(ptr + 42, true);

    const nameBytes = u8.subarray(ptr + 46, ptr + 46 + nameLen);
    const rawName = decodeZipFilename(nameBytes, (flags & 0x0800) !== 0);
    ptr += 46 + nameLen + extraLen + commentLen;

    // Skip directories and macOS resource fork artifacts
    if (rawName.endsWith('/') || rawName.endsWith('\\')) continue;
    const cleanPath = sanitizeZipPath(rawName);
    if (!cleanPath || cleanPath.startsWith('__MACOSX/') || cleanPath.endsWith('/.DS_Store') || cleanPath === '.DS_Store') {
      continue;
    }

    if ((flags & 0x0001) !== 0) {
      throw new Error(`パスワード保護（暗号化）された ZIP エントリが含まれています: ${cleanPath}`);
    }

    if (localHeaderOffset + 30 > u8.byteLength || view.getUint32(localHeaderOffset, true) !== 0x04034b50) {
      throw new Error(`ZIP ローカルヘッダが不正です: ${cleanPath}`);
    }

    const lNameLen = view.getUint16(localHeaderOffset + 26, true);
    const lExtraLen = view.getUint16(localHeaderOffset + 28, true);
    const dataStart = localHeaderOffset + 30 + lNameLen + lExtraLen;
    const dataEnd = dataStart + compressedSize;
    if (dataEnd > u8.byteLength) {
      throw new Error(`ZIP データ範囲がファイル末尾を超えています: ${cleanPath}`);
    }

    const compressedSlice = u8.subarray(dataStart, dataEnd);
    let fileBytes;
    if (method === 0) {
      fileBytes = new Uint8Array(compressedSlice.byteLength);
      fileBytes.set(compressedSlice);
    } else if (method === 8) {
      fileBytes = await inflateRawBytes(compressedSlice);
    } else {
      throw new Error(`未対応の ZIP 圧縮方式 (method=${method}) が含まれています: ${cleanPath}`);
    }

    if (uncompressedSize > 0 && fileBytes.byteLength !== uncompressedSize) {
      // Allow minor discrepancy only if zero, otherwise warn via error
      throw new Error(`ZIP 展開サイズ不一致 (${cleanPath}: expected ${uncompressedSize}, got ${fileBytes.byteLength})`);
    }

    const baseName = cleanPath.split('/').pop() || cleanPath;
    entries.push({
      path: cleanPath,
      name: baseName,
      bytes: fileBytes,
    });
  }

  return entries;
}

function getDosDateTime(date = new Date()) {
  const year = Math.max(1980, Math.min(2107, date.getFullYear()));
  const dosTime =
    ((date.getHours() & 0x1f) << 11) |
    ((date.getMinutes() & 0x3f) << 5) |
    ((date.getSeconds() >> 1) & 0x1f);
  const dosDate =
    (((year - 1980) & 0x7f) << 9) |
    (((date.getMonth() + 1) & 0x0f) << 5) |
    (date.getDate() & 0x1f);
  return { dosTime, dosDate };
}

/**
 * Create a standard ZIP Blob from an array of { name: string, data: Uint8Array | string }.
 * Uses STORE (method 0) with valid CRC32 and UTF-8 flag (0x0800).
 */
export function createZipBlob(entries) {
  const { dosTime, dosDate } = getDosDateTime();
  const normalized = entries.map((entry) => {
    const cleanName = sanitizeZipPath(entry.name);
    const nameBytes = utf8Encoder.encode(cleanName);
    const dataBytes = typeof entry.data === 'string'
      ? utf8Encoder.encode(entry.data)
      : entry.data instanceof Uint8Array
        ? entry.data
        : new Uint8Array(entry.data);
    return {
      nameBytes,
      dataBytes,
      crc: crc32(dataBytes),
    };
  });

  let localTotal = 0;
  let cdTotal = 0;
  for (const item of normalized) {
    localTotal += 30 + item.nameBytes.length + item.dataBytes.length;
    cdTotal += 46 + item.nameBytes.length;
  }

  const out = new Uint8Array(localTotal + cdTotal + 22);
  const view = new DataView(out.buffer);
  const offsets = [];
  let pos = 0;

  // 1. Local file headers + file data
  for (const item of normalized) {
    offsets.push(pos);
    view.setUint32(pos + 0, 0x04034b50, true); // Local file header signature
    view.setUint16(pos + 4, 20, true);         // Version needed (2.0)
    view.setUint16(pos + 6, 0x0800, true);     // UTF-8 filename flag
    view.setUint16(pos + 8, 0, true);          // Method: STORE
    view.setUint16(pos + 10, dosTime, true);
    view.setUint16(pos + 12, dosDate, true);
    view.setUint32(pos + 14, item.crc, true);
    view.setUint32(pos + 18, item.dataBytes.length, true);
    view.setUint32(pos + 22, item.dataBytes.length, true);
    view.setUint16(pos + 26, item.nameBytes.length, true);
    view.setUint16(pos + 28, 0, true);         // Extra field length
    pos += 30;
    out.set(item.nameBytes, pos);
    pos += item.nameBytes.length;
    out.set(item.dataBytes, pos);
    pos += item.dataBytes.length;
  }

  // 2. Central directory records
  const cdStart = pos;
  for (let i = 0; i < normalized.length; i++) {
    const item = normalized[i];
    view.setUint32(pos + 0, 0x02014b50, true); // Central directory signature
    view.setUint16(pos + 4, 20, true);         // Version made by
    view.setUint16(pos + 6, 20, true);         // Version needed
    view.setUint16(pos + 8, 0x0800, true);     // UTF-8 filename flag
    view.setUint16(pos + 10, 0, true);         // Method: STORE
    view.setUint16(pos + 12, dosTime, true);
    view.setUint16(pos + 14, dosDate, true);
    view.setUint32(pos + 16, item.crc, true);
    view.setUint32(pos + 20, item.dataBytes.length, true);
    view.setUint32(pos + 24, item.dataBytes.length, true);
    view.setUint16(pos + 28, item.nameBytes.length, true);
    view.setUint16(pos + 30, 0, true);         // Extra len
    view.setUint16(pos + 32, 0, true);         // Comment len
    view.setUint16(pos + 34, 0, true);         // Disk start
    view.setUint16(pos + 36, 0, true);         // Internal attrs
    view.setUint32(pos + 38, 0, true);         // External attrs
    view.setUint32(pos + 42, offsets[i], true);
    pos += 46;
    out.set(item.nameBytes, pos);
    pos += item.nameBytes.length;
  }

  // 3. End of central directory
  view.setUint32(pos + 0, 0x06054b50, true);
  view.setUint16(pos + 4, 0, true);
  view.setUint16(pos + 6, 0, true);
  view.setUint16(pos + 8, normalized.length, true);
  view.setUint16(pos + 10, normalized.length, true);
  view.setUint32(pos + 12, cdTotal, true);
  view.setUint32(pos + 16, cdStart, true);
  view.setUint16(pos + 20, 0, true);

  return new Blob([out], { type: 'application/zip' });
}