/**
 * Himorogi Web Viewer — PMX SDEF inspection and SDEF -> BDEF2 fallback (display only).
 *
 * SDEF is normally drawn as it is, by the vendored three-mmd build (see mmd-viewer.js);
 * then this module only counts the vertices ({ convert: false }).
 * The fallback (?sdef=approx, or a device that cannot draw the real one) converts SDEF
 * (type 3) vertices to BDEF2 (type 1) on a DISPLAY COPY ONLY:
 *     - Preserve bone index pair (bone0, bone1) and weight0
 *     - Drop SDEF C / R0 / R1 vectors (36 bytes per SDEF vertex)
 *     - NEVER mutate the caller's original Uint8Array / File
 *     - Return exact vertex statistics so the UI clearly indicates approximate display
 */

const PMX_MAGIC = [0x50, 0x4d, 0x58, 0x20]; // "PMX "
const SDEF_EXTRA_BYTES = 36; // C(12) + R0(12) + R1(12)

function isValidIndexSize(n) {
  return n === 1 || n === 2 || n === 4;
}

/**
 * Inspect and optionally convert SDEF vertices to BDEF2 in a new display-only Uint8Array copy.
 *
 * @param {Uint8Array | ArrayBuffer} rawInput
 * @param {{ convert?: boolean }} [options] convert: false counts the vertices and leaves SDEF as it is
 * @returns {{
 *   bytes: Uint8Array,
 *   isPmx: boolean,
 *   version: number | null,
 *   converted: boolean,
 *   sdefVertexCount: number,
 *   totalVertexCount: number,
 *   deformCounts: { BDEF1: number, BDEF2: number, BDEF4: number, SDEF: number, QDEF: number },
 *   bytesRemoved: number,
 *   note: string,
 * }}
 */
export function preprocessPmxSdefToBdef2(rawInput, { convert = true } = {}) {
  const src = rawInput instanceof Uint8Array
    ? rawInput
    : new Uint8Array(rawInput);

  // Always return a fresh copy so the original buffer can never be mutated downstream.
  const makeUnchanged = (note, extra = {}) => {
    const copy = new Uint8Array(src.byteLength);
    copy.set(src);
    return {
      bytes: copy,
      isPmx: false,
      version: null,
      converted: false,
      sdefVertexCount: 0,
      totalVertexCount: 0,
      deformCounts: { BDEF1: 0, BDEF2: 0, BDEF4: 0, SDEF: 0, QDEF: 0 },
      bytesRemoved: 0,
      note,
      ...extra,
    };
  };

  if (src.byteLength < 17) {
    return makeUnchanged('ファイル長が PMX ヘッダ未満のため前処理をスキップしました。');
  }
  for (let i = 0; i < 4; i++) {
    if (src[i] !== PMX_MAGIC[i]) {
      return makeUnchanged('PMX 2.x ヘッダではないため SDEF 前処理をスキップしました。');
    }
  }

  const view = new DataView(src.buffer, src.byteOffset, src.byteLength);
  const version = view.getFloat32(4, true);
  const globalsCount = src[8];
  if (globalsCount < 8 || 9 + globalsCount > src.byteLength) {
    return makeUnchanged('PMX globals 領域が不正のため SDEF 前処理をスキップしました。', { isPmx: true, version });
  }

  const additionalVec4Count = src[10];
  const boneIndexSize = src[14];
  if (additionalVec4Count > 4 || !isValidIndexSize(boneIndexSize)) {
    return makeUnchanged('PMX globals 値（追加UV数またはボーンIndexサイズ）が不正のためスキップしました。', {
      isPmx: true,
      version,
    });
  }

  let offset = 9 + globalsCount;
  // Skip 4 model info text buffers (nameJP, nameEN, commentJP, commentEN)
  for (let i = 0; i < 4; i++) {
    if (offset + 4 > src.byteLength) {
      return makeUnchanged('PMX モデル情報テキスト領域が途中で終端しました。', { isPmx: true, version });
    }
    const textLen = view.getInt32(offset, true);
    offset += 4;
    if (textLen < 0 || offset + textLen > src.byteLength) {
      return makeUnchanged('PMX モデル情報テキスト長が不正です。', { isPmx: true, version });
    }
    offset += textLen;
  }

  if (offset + 4 > src.byteLength) {
    return makeUnchanged('PMX 頂点数フィールドが読み取れません。', { isPmx: true, version });
  }
  const vertexCount = view.getInt32(offset, true);
  offset += 4;
  if (vertexCount < 0) {
    return makeUnchanged('PMX 頂点数が負値です。', { isPmx: true, version });
  }

  const vertexSectionStart = offset;
  const fixedPrefixBytes = 32 + additionalVec4Count * 16; // pos(12) + norm(12) + uv(8) + addVec4
  const deformCounts = { BDEF1: 0, BDEF2: 0, BDEF4: 0, SDEF: 0, QDEF: 0 };

  // Pass 1: validate vertex section & count deform types
  let scanPos = vertexSectionStart;
  for (let i = 0; i < vertexCount; i++) {
    const wtPos = scanPos + fixedPrefixBytes;
    if (wtPos >= src.byteLength) {
      return makeUnchanged(`PMX 頂点 #${i} の解析中にファイル終端に到達しました。`, { isPmx: true, version });
    }
    const wt = src[wtPos];
    let payloadBytes = 0;
    if (wt === 0) {
      deformCounts.BDEF1 += 1;
      payloadBytes = boneIndexSize;
    } else if (wt === 1) {
      deformCounts.BDEF2 += 1;
      payloadBytes = boneIndexSize * 2 + 4;
    } else if (wt === 2) {
      deformCounts.BDEF4 += 1;
      payloadBytes = boneIndexSize * 4 + 16;
    } else if (wt === 3) {
      deformCounts.SDEF += 1;
      payloadBytes = boneIndexSize * 2 + 4 + SDEF_EXTRA_BYTES;
    } else if (wt === 4) {
      deformCounts.QDEF += 1;
      payloadBytes = boneIndexSize * 4 + 16;
    } else {
      return makeUnchanged(`未対応の PMX ウェイト変形方式 (${wt}) が頂点 #${i} に含まれています。`, {
        isPmx: true,
        version,
      });
    }
    scanPos = wtPos + 1 + payloadBytes + 4; // +4 for edgeScale
    if (scanPos > src.byteLength) {
      return makeUnchanged(`PMX 頂点 #${i} のペイロードがファイル終端を超えています。`, { isPmx: true, version });
    }
  }

  const vertexSectionEnd = scanPos;
  const sdefCount = deformCounts.SDEF;

  if (sdefCount === 0) {
    return makeUnchanged('SDEF 頂点は 0 件のため近似変換なしで表示します。', {
      isPmx: true,
      version,
      totalVertexCount: vertexCount,
      deformCounts,
    });
  }

  if (!convert) {
    return makeUnchanged(`SDEF ${sdefCount.toLocaleString()} 頂点 / 全 ${vertexCount.toLocaleString()} 頂点を、そのまま SDEF で表示します。`, {
      isPmx: true,
      version,
      sdefVertexCount: sdefCount,
      totalVertexCount: vertexCount,
      deformCounts,
    });
  }

  // Pass 2: build display-only copy with SDEF (3) rewritten to BDEF2 (1), dropping C/R0/R1 (36B)
  const bytesRemoved = sdefCount * SDEF_EXTRA_BYTES;
  const out = new Uint8Array(src.byteLength - bytesRemoved);

  // Copy header + model info + vertexCount verbatim
  out.set(src.subarray(0, vertexSectionStart), 0);

  let readPos = vertexSectionStart;
  let writePos = vertexSectionStart;
  const bdef2PayloadBytes = boneIndexSize * 2 + 4;

  for (let i = 0; i < vertexCount; i++) {
    // Copy position + normal + uv + additionalVec4
    out.set(src.subarray(readPos, readPos + fixedPrefixBytes), writePos);
    readPos += fixedPrefixBytes;
    writePos += fixedPrefixBytes;

    const wt = src[readPos];
    readPos += 1;

    if (wt === 3) {
      // Rewrite SDEF (3) -> BDEF2 (1), keep bone0, bone1, weight0, drop 36 bytes (C, R0, R1)
      out[writePos] = 1;
      writePos += 1;
      out.set(src.subarray(readPos, readPos + bdef2PayloadBytes), writePos);
      readPos += bdef2PayloadBytes + SDEF_EXTRA_BYTES;
      writePos += bdef2PayloadBytes;
    } else {
      out[writePos] = wt;
      writePos += 1;
      let payloadBytes = 0;
      if (wt === 0) payloadBytes = boneIndexSize;
      else if (wt === 1) payloadBytes = bdef2PayloadBytes;
      else payloadBytes = boneIndexSize * 4 + 16; // BDEF4 or QDEF

      out.set(src.subarray(readPos, readPos + payloadBytes), writePos);
      readPos += payloadBytes;
      writePos += payloadBytes;
    }

    // Copy edgeScale (4 bytes)
    out.set(src.subarray(readPos, readPos + 4), writePos);
    readPos += 4;
    writePos += 4;
  }

  // Copy remaining PMX sections (surfaces, textures, materials, bones, morphs, display frames, physics) verbatim
  out.set(src.subarray(vertexSectionEnd), writePos);

  return {
    bytes: out,
    isPmx: true,
    version,
    converted: true,
    sdefVertexCount: sdefCount,
    totalVertexCount: vertexCount,
    deformCounts,
    bytesRemoved,
    note: `近似表示（表示専用コピー）: SDEF ${sdefCount.toLocaleString()} 頂点 / 全 ${vertexCount.toLocaleString()} 頂点を BDEF2 へ近似変換（ボーン対・ウェイト保持、C/R0/R1 除去、原ファイル未変更）。`,
  };
}