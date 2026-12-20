/**
 * Himorogi Web Viewer — Pure-JS Model Metadata & Licence Extractor (Phase 5).
 *
 * Extracts metadata and licence information directly from already-loaded files / core
 * without modifying py-core or mutating input buffers:
 *   - VRM 1.0 (extensions.VRMC_vrm.meta + runtime vrm.meta + embedded thumbnail)
 *   - VRM 0.x (extensions.VRM.meta + runtime vrm.meta + embedded thumbnail)
 *   - glTF 2.0 JSON (asset metadata + any VRM extension if present)
 *   - PMX 2.x (binary header JP/EN name & comment + pmx_terms_gate verdict + bundled README/LICENSE)
 */

const GLB_MAGIC = 0x46546c67; // 'glTF'
const GLB_CHUNK_JSON = 0x4e4f534a; // 'JSON'
const GLB_CHUNK_BIN = 0x004e4942; // 'BIN\0'
const PMX_MAGIC = [0x50, 0x4d, 0x58, 0x20]; // 'PMX '

const TEXT_README_RE = /(readme|license|licence|terms|kiyaku|規約|利用規約|読んで|読んて|はじめ|初め)/i;
const TEXT_EXT_RE = /\.(txt|md|markdown|rst|csv|json)$/i;

function decodeUtf8(bytes) {
  try {
    return new TextDecoder('utf-8', { fatal: false }).decode(bytes);
  } catch {
    return '';
  }
}

function decodeTextWithFallback(bytes) {
  if (!bytes || bytes.byteLength === 0) return '';
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    try {
      return new TextDecoder('shift_jis', { fatal: false }).decode(bytes);
    } catch {
      return decodeUtf8(bytes);
    }
  }
}

export function parseGlbOrGltfJson(rawInput) {
  if (!rawInput) return null;
  const bytes = rawInput instanceof Uint8Array ? rawInput : new Uint8Array(rawInput);
  if (bytes.byteLength < 2) return null;

  if (bytes.byteLength >= 20) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const magic = view.getUint32(0, true);
    if (magic === GLB_MAGIC) {
      const version = view.getUint32(4, true);
      const totalLen = view.getUint32(8, true);
      let offset = 12;
      let gltf = null;
      let binSlice = null;

      while (offset + 8 <= bytes.byteLength && offset < totalLen) {
        const chunkLen = view.getUint32(offset, true);
        const chunkType = view.getUint32(offset + 4, true);
        offset += 8;
        if (offset + chunkLen > bytes.byteLength) break;

        if (chunkType === GLB_CHUNK_JSON && !gltf) {
          const jsonText = decodeUtf8(bytes.subarray(offset, offset + chunkLen));
          try {
            gltf = JSON.parse(jsonText);
          } catch {
            return null;
          }
        } else if (chunkType === GLB_CHUNK_BIN && !binSlice) {
          binSlice = { offset, length: chunkLen };
        }
        offset += chunkLen;
      }

      if (!gltf) return null;
      return { isGlb: true, glbVersion: version, gltf, binSlice, bytes };
    }
  }

  const headText = decodeUtf8(bytes.subarray(0, Math.min(bytes.byteLength, 64))).trimStart();
  if (headText.startsWith('{')) {
    try {
      const gltf = JSON.parse(decodeUtf8(bytes));
      return { isGlb: false, glbVersion: null, gltf, binSlice: null, bytes };
    } catch {
      return null;
    }
  }
  return null;
}

export function extractVrmThumbnail(parsed) {
  if (!parsed || !parsed.gltf) return null;
  const gltf = parsed.gltf;

  let imageIndex = null;
  const vrm1Meta = gltf.extensions?.VRMC_vrm?.meta;
  const vrm0Meta = gltf.extensions?.VRM?.meta;

  if (vrm1Meta && Number.isInteger(vrm1Meta.thumbnailImage)) {
    imageIndex = vrm1Meta.thumbnailImage;
  } else if (vrm0Meta && Number.isInteger(vrm0Meta.texture)) {
    const tex = Array.isArray(gltf.textures) ? gltf.textures[vrm0Meta.texture] : null;
    if (tex && Number.isInteger(tex.source)) {
      imageIndex = tex.source;
    }
  }

  if (imageIndex === null || !Array.isArray(gltf.images)) return null;
  const img = gltf.images[imageIndex];
  if (!img) return null;

  if (typeof img.uri === 'string' && img.uri.startsWith('data:')) {
    return { dataUrl: img.uri, bytes: null, mimeType: img.mimeType || 'image/png' };
  }

  if (Number.isInteger(img.bufferView) && parsed.binSlice && Array.isArray(gltf.bufferViews)) {
    const bv = gltf.bufferViews[img.bufferView];
    if (!bv) return null;
    const bvOffset = Number(bv.byteOffset || 0);
    const bvLen = Number(bv.byteLength || 0);
    const start = parsed.binSlice.offset + bvOffset;
    const end = start + bvLen;
    if (bvLen > 0 && end <= parsed.bytes.byteLength) {
      const slice = parsed.bytes.slice(start, end);
      return {
        dataUrl: null,
        bytes: slice,
        mimeType: img.mimeType || 'image/png',
      };
    }
  }
  return null;
}

export function parsePmxHeaderMetadata(rawInput) {
  if (!rawInput) return null;
  const bytes = rawInput instanceof Uint8Array ? rawInput : new Uint8Array(rawInput);
  if (bytes.byteLength < 17) return null;
  for (let i = 0; i < 4; i++) {
    if (bytes[i] !== PMX_MAGIC[i]) return null;
  }

  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const version = Number(view.getFloat32(4, true).toFixed(2));
  const globalsCount = bytes[8];
  if (globalsCount < 1 || 9 + globalsCount > bytes.byteLength) return null;

  const encodingCode = bytes[9];
  const encodingLabel = encodingCode === 0 ? 'UTF-16LE' : encodingCode === 1 ? 'UTF-8' : `unknown(${encodingCode})`;
  const decoder = new TextDecoder(encodingCode === 1 ? 'utf-8' : 'utf-16le', { fatal: false });

  let offset = 9 + globalsCount;
  const fields = [];
  for (let i = 0; i < 4; i++) {
    if (offset + 4 > bytes.byteLength) {
      fields.push('');
      break;
    }
    const len = view.getInt32(offset, true);
    offset += 4;
    if (len < 0 || offset + len > bytes.byteLength) {
      fields.push('');
      break;
    }
    const str = len > 0 ? decoder.decode(bytes.subarray(offset, offset + len)) : '';
    fields.push(str);
    offset += len;
  }

  return {
    isPmx: true,
    pmxVersion: version,
    encoding: encodingLabel,
    nameJP: fields[0] || '',
    nameEN: fields[1] || '',
    commentJP: fields[2] || '',
    commentEN: fields[3] || '',
  };
}

function formatBoolAllow(val) {
  if (val === true) return { text: '許可 (true)', level: 'ok' };
  if (val === false) return { text: '不許可 (false)', level: 'warn' };
  return { text: '未記載', level: '' };
}

function formatVrm1Enum(key, val) {
  if (!val) return { text: '未記載', level: '' };
  const s = String(val);
  const map = {
    avatarPermission: {
      onlyAuthor: ['作者のみ (onlyAuthor)', 'warn'],
      onlySeparatelyLicensedPerson: ['許諾者のみ (onlySeparatelyLicensedPerson)', 'warn'],
      everyone: ['全員許可 (everyone)', 'ok'],
    },
    commercialUsage: {
      personalNonProfit: ['個人非商用のみ (personalNonProfit)', 'warn'],
      personalProfit: ['個人商用可 (personalProfit)', 'ok'],
      corporation: ['法人利用可 (corporation)', 'ok'],
    },
    creditNotation: {
      required: ['クレジット表記必須 (required)', 'warn'],
      unnecessary: ['クレジット表記不要 (unnecessary)', 'ok'],
    },
    modification: {
      prohibited: ['改変禁止 (prohibited)', 'err'],
      allowModification: ['改変可・再配布不可 (allowModification)', 'warn'],
      allowModificationRedistribution: ['改変・再配布可 (allowModificationRedistribution)', 'ok'],
    },
  };
  const found = map[key]?.[s];
  if (found) return { text: found[0], level: found[1] };
  return { text: s, level: '' };
}

function formatVrm0AllowDisallow(val) {
  if (!val) return { text: '未記載', level: '' };
  const s = String(val);
  if (/^allow$/i.test(s)) return { text: '許可 (Allow)', level: 'ok' };
  if (/^disallow$/i.test(s)) return { text: '不許可 (Disallow)', level: 'warn' };
  return { text: s, level: '' };
}

function extractBundledTextExcerpts(files) {
  if (!Array.isArray(files) || files.length === 0) return [];
  const results = [];
  for (const f of files) {
    if (!f || !f.bytes || f.bytes.byteLength === 0) continue;
    const name = String(f.name || f.path || '');
    if (!TEXT_EXT_RE.test(name) && !TEXT_README_RE.test(name)) continue;
    if (/\.(pmx|vrm|glb|png|jpg|jpeg|bmp|tga|dds|sph|spa|vmd|vrma)$/i.test(name)) continue;
    const text = decodeTextWithFallback(f.bytes);
    if (!text.trim()) continue;
    results.push({
      path: f.path || name,
      name,
      byteLength: f.bytes.byteLength,
      isPrimaryDoc: TEXT_README_RE.test(name),
      excerpt: text.length > 3200 ? text.slice(0, 3200) + '\n... (以下省略)' : text,
    });
  }
  results.sort((a, b) => Number(b.isPrimaryDoc) - Number(a.isPrimaryDoc));
  return results.slice(0, 6);
}

export function extractModelMetadata({
  paneLabel = '',
  fileName = '',
  bytes = null,
  pkg = null,
  vrmMeta = null,
  sessionInfo = null,
  pmxGate = null,
} = {}) {
  const effectiveBytes = bytes || pkg?.primaryFile?.bytes || null;
  const effectiveName = fileName || pkg?.name || sessionInfo?.label || '';
  const sampleMeta = pkg?.sampleMeta || null;

  if (pkg?.kind === 'pmx' || sessionInfo?.kind === 'pmx' || /\.pmx$/i.test(effectiveName)) {
    const pmxHeader = effectiveBytes ? parsePmxHeaderMetadata(effectiveBytes) : null;
    const gate = pmxGate?.gateResult || null;
    const dict = pmxGate?.dictLinkResult || null;
    const bundledDocs = extractBundledTextExcerpts(pkg?.files || []);

    const permissions = [];
    if (gate) {
      permissions.push({
        key: 'pmx_terms_gate',
        label: 'PMX 規約ゲート判定',
        value: `${gate.verdict_ja || gate.verdict} (${gate.reason_code || '-'})`,
        level: gate.verdict === 'convertible' ? 'ok' : gate.verdict === 'needs_confirmation' ? 'warn' : 'err',
      });
    }
    if (dict?.summary) {
      const s = dict.summary;
      permissions.push({
        key: 'dict_link',
        label: '規約辞書照合',
        value: `完全一致=${s.exact_sha256_count ?? 0} / 正規化一致=${s.normalized_text_count ?? 0} / 未知=${s.unknown_count ?? 0}`,
        level: s.exact_sha256_count > 0 || s.normalized_text_count > 0 ? 'ok' : '',
      });
    }

    return {
      present: true,
      paneLabel,
      fileName: effectiveName,
      format: pmxHeader ? `PMX ${pmxHeader.pmxVersion}` : 'PMX',
      title: pmxHeader?.nameJP || pmxHeader?.nameEN || effectiveName,
      titleEn: pmxHeader?.nameEN || '',
      version: pmxHeader ? `PMX ${pmxHeader.pmxVersion} (${pmxHeader.encoding})` : '',
      authors: [],
      copyright: '',
      contact: '',
      references: [],
      generator: 'MikuMikuDance / PMX',
      license: {
        name: sampleMeta?.license || (gate ? `PMX 規約ゲート: ${gate.verdict_ja || gate.verdict}` : '同梱 README / モデルコメントを参照'),
        url: sampleMeta?.sourceUrl || '',
        otherLicenseUrl: '',
        thirdPartyLicenses: '',
      },
      permissions,
      pmxInfo: {
        ...(pmxHeader || { pmxVersion: null, encoding: '', nameJP: '', nameEN: '', commentJP: '', commentEN: '' }),
        gateVerdict: gate?.verdict || null,
        gateVerdictJa: gate?.verdict_ja || null,
        gateReasonCode: gate?.reason_code || null,
        gateReason: gate?.reason || '',
        bundledDocs,
      },
      sampleCredit: sampleMeta
        ? { label: sampleMeta.label, sourceUrl: sampleMeta.sourceUrl, license: sampleMeta.license }
        : null,
      thumbnail: null,
    };
  }

  const parsed = effectiveBytes ? parseGlbOrGltfJson(effectiveBytes) : null;
  const gltf = parsed?.gltf || null;
  const vrm1 = gltf?.extensions?.VRMC_vrm?.meta || (vrmMeta?.metaVersion === '1' ? vrmMeta : null);
  const vrm0 = !vrm1 ? (gltf?.extensions?.VRM?.meta || (vrmMeta?.metaVersion === '0' ? vrmMeta : null)) : null;
  const asset = gltf?.asset || {};
  const thumbnail = parsed ? extractVrmThumbnail(parsed) : null;

  if (vrm1) {
    const authors = Array.isArray(vrm1.authors)
      ? vrm1.authors.filter(Boolean)
      : vrm1.author
        ? [String(vrm1.author)]
        : [];
    const references = Array.isArray(vrm1.references) ? vrm1.references.filter(Boolean) : [];

    const avatarPerm = formatVrm1Enum('avatarPermission', vrm1.avatarPermission);
    const violent = formatBoolAllow(vrm1.allowExcessivelyViolentUsage);
    const sexual = formatBoolAllow(vrm1.allowExcessivelySexualUsage);
    const commercial = formatVrm1Enum('commercialUsage', vrm1.commercialUsage);
    const political = formatBoolAllow(vrm1.allowPoliticalOrReligiousUsage);
    const antisocial = formatBoolAllow(vrm1.allowAntisocialOrHateUsage);
    const credit = formatVrm1Enum('creditNotation', vrm1.creditNotation);
    const redist = formatBoolAllow(vrm1.allowRedistribution);
    const modif = formatVrm1Enum('modification', vrm1.modification);

    return {
      present: true,
      paneLabel,
      fileName: effectiveName,
      format: `VRM 1.0 (spec ${gltf?.extensions?.VRMC_vrm?.specVersion || '1.0'})`,
      title: vrm1.name || effectiveName,
      titleEn: '',
      version: vrm1.version || '',
      authors,
      copyright: vrm1.copyrightInformation || asset.copyright || '',
      contact: vrm1.contactInformation || '',
      references,
      generator: asset.generator || '',
      license: {
        name: vrm1.licenseUrl ? 'VRM 1.0 License (licenseUrl 参照)' : 'VRM 1.0 メタデータ',
        url: vrm1.licenseUrl || '',
        otherLicenseUrl: vrm1.otherLicenseUrl || '',
        thirdPartyLicenses: vrm1.thirdPartyLicenses || '',
      },
      permissions: [
        { key: 'avatarPermission', label: 'アバター利用許可範囲', value: avatarPerm.text, level: avatarPerm.level },
        { key: 'commercialUsage', label: '商用利用', value: commercial.text, level: commercial.level },
        { key: 'creditNotation', label: 'クレジット表記', value: credit.text, level: credit.level },
        { key: 'allowRedistribution', label: '再配布', value: redist.text, level: redist.level },
        { key: 'modification', label: '改変', value: modif.text, level: modif.level },
        { key: 'allowExcessivelyViolentUsage', label: '過度な暴力表現', value: violent.text, level: violent.level },
        { key: 'allowExcessivelySexualUsage', label: '過度な性的表現', value: sexual.text, level: sexual.level },
        { key: 'allowPoliticalOrReligiousUsage', label: '政治・宗教利用', value: political.text, level: political.level },
        { key: 'allowAntisocialOrHateUsage', label: '反社会的・ヘイト利用', value: antisocial.text, level: antisocial.level },
      ],
      pmxInfo: null,
      sampleCredit: sampleMeta
        ? { label: sampleMeta.label, sourceUrl: sampleMeta.sourceUrl, license: sampleMeta.license }
        : null,
      thumbnail,
    };
  }

  if (vrm0) {
    const authors = vrm0.author ? [String(vrm0.author)] : [];
    const references = vrm0.reference ? [String(vrm0.reference)] : [];
    const violent = formatVrm0AllowDisallow(vrm0.violentUssageName);
    const sexual = formatVrm0AllowDisallow(vrm0.sexualUssageName);
    const commercial = formatVrm0AllowDisallow(vrm0.commercialUssageName);

    return {
      present: true,
      paneLabel,
      fileName: effectiveName,
      format: `VRM 0.x (spec ${gltf?.extensions?.VRM?.specVersion || '0.0'})`,
      title: vrm0.title || vrm0.name || effectiveName,
      titleEn: '',
      version: vrm0.version || '',
      authors,
      copyright: asset.copyright || '',
      contact: vrm0.contactInformation || '',
      references,
      generator: asset.generator || gltf?.extensions?.VRM?.exporterVersion || '',
      license: {
        name: vrm0.licenseName || '未記載',
        url: vrm0.otherLicenseUrl || '',
        otherLicenseUrl: vrm0.otherPermissionUrl || '',
        thirdPartyLicenses: '',
      },
      permissions: [
        { key: 'allowedUserName', label: 'アバター利用許可範囲', value: vrm0.allowedUserName || '未記載', level: vrm0.allowedUserName === 'Everyone' ? 'ok' : 'warn' },
        { key: 'commercialUssageName', label: '商用利用', value: commercial.text, level: commercial.level },
        { key: 'violentUssageName', label: '暴力表現', value: violent.text, level: violent.level },
        { key: 'sexualUssageName', label: '性的表現', value: sexual.text, level: sexual.level },
        { key: 'licenseName', label: 'ライセンス種別', value: vrm0.licenseName || '未記載', level: '' },
      ],
      pmxInfo: null,
      sampleCredit: sampleMeta
        ? { label: sampleMeta.label, sourceUrl: sampleMeta.sourceUrl, license: sampleMeta.license }
        : null,
      thumbnail,
    };
  }

  if (gltf) {
    return {
      present: true,
      paneLabel,
      fileName: effectiveName,
      format: `glTF ${asset.version || '2.0'} (VRM 拡張なし)`,
      title: effectiveName || 'glTF Model',
      titleEn: '',
      version: asset.version || '',
      authors: [],
      copyright: asset.copyright || '',
      contact: '',
      references: [],
      generator: asset.generator || '',
      license: {
        name: sampleMeta?.license || (asset.copyright ? 'glTF asset.copyright 参照' : '未記載'),
        url: sampleMeta?.sourceUrl || '',
        otherLicenseUrl: '',
        thirdPartyLicenses: '',
      },
      permissions: [],
      pmxInfo: null,
      sampleCredit: sampleMeta
        ? { label: sampleMeta.label, sourceUrl: sampleMeta.sourceUrl, license: sampleMeta.license }
        : null,
      thumbnail: null,
    };
  }

  return {
    present: false,
    paneLabel,
    fileName: effectiveName,
    format: '未読込',
    title: '',
    titleEn: '',
    version: '',
    authors: [],
    copyright: '',
    contact: '',
    references: [],
    generator: '',
    license: { name: '', url: '', otherLicenseUrl: '', thirdPartyLicenses: '' },
    permissions: [],
    pmxInfo: null,
    sampleCredit: null,
    thumbnail: null,
  };
}
