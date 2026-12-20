/**
 * Himorogi Web Viewer — Unified File Intake (Single File / Folder / ZIP / CDN Samples).
 *
 * Normalizes all input sources into a standard IntakePackage:
 * {
 *   kind: 'vrm' | 'gltf-json' | 'pmx',
 *   name: string,
 *   sourceKind: 'single' | 'folder' | 'zip' | 'sample',
 *   sourceLabel: string,
 *   primaryFile: { path: string, name: string, bytes: Uint8Array },
 *   files: Array<{ path: string, name: string, bytes: Uint8Array }>,
 *   pmxCandidates?: Array<{ path: string, name: string }>,
 *   resourceBaseUrl?: string,
 *   sampleMeta?: { id: string, label: string, sourceUrl: string, license: string },
 * }
 */

import { extractZipEntries } from './zip-utils.js';

export const SAMPLE_MODELS = {
  vrm1: {
    id: 'vrm1',
    kind: 'vrm',
    label: 'Seed-san (VRM 1.0)',
    fileName: 'Seed-san.vrm',
    url: 'https://cdn.jsdelivr.net/gh/vrm-c/vrm-specification@master/samples/Seed-san/vrm/Seed-san.vrm',
    sourceUrl: 'https://github.com/vrm-c/vrm-specification/blob/master/samples/Seed-san/vrm/Seed-san.vrm',
    license: 'VRM Public License 1.0 (VirtualCast, Inc.)',
  },
  vrm0: {
    id: 'vrm0',
    kind: 'vrm',
    label: 'AliciaSolid (VRM 0.x / 0.51)',
    fileName: 'AliciaSolid_vrm-0.51.vrm',
    url: 'https://cdn.jsdelivr.net/gh/vrm-c/UniVRM@master/Tests/Models/Alicia_vrm-0.51/AliciaSolid_vrm-0.51.vrm',
    sourceUrl: 'https://github.com/vrm-c/UniVRM/blob/master/Tests/Models/Alicia_vrm-0.51/AliciaSolid_vrm-0.51.vrm',
    license: 'ニコニ立体ちゃんライセンス (DWANGO Co., Ltd.)',
  },
  pmx_gene: {
    id: 'pmx_gene',
    kind: 'pmx',
    label: 'CG-CA Gene Light (PMX)',
    fileName: 'Gene_light.pmx',
    url: 'https://cdn.jsdelivr.net/gh/mmdagent-ex/gene@main/Gene_light.pmx',
    resourceBaseUrl: 'https://cdn.jsdelivr.net/gh/mmdagent-ex/gene@main/',
    bundledUrls: [
      { name: 'README.md', url: 'https://cdn.jsdelivr.net/gh/mmdagent-ex/gene@main/README.md' },
    ],
    sourceUrl: 'https://github.com/mmdagent-ex/gene',
    license: 'CC-BY 4.0 — CG-CA Gene (c) 2023 by Nagoya Institute of Technology, Moonshot R&D Goal 1 Avatar Symbiotic Society (学術・個人非商用利用の意匠許諾あり)',
  },
  gltf_sample: {
    id: 'gltf_sample',
    kind: 'gltf-json',
    label: 'HimorogiSyntheticSample (glTF JSON)',
    fileName: 'sample_avatar.gltf.json',
    url: './samples/sample_avatar.gltf.json',
    sourceUrl: './samples/sample_avatar.gltf.json',
    license: 'Himorogi 試作オリジナル合成データ（再配布可・第三者権利なし）',
  },
};

function normalizePath(p) {
  return String(p || '')
    .replace(/\\/g, '/')
    .replace(/^\.\//, '')
    .replace(/^\/+/, '');
}

function getExtLower(name) {
  const s = String(name || '').toLowerCase();
  if (s.endsWith('.gltf.json')) return '.gltf.json';
  const dot = s.lastIndexOf('.');
  return dot >= 0 ? s.slice(dot) : '';
}

function isVrmOrGlb(name) {
  const ext = getExtLower(name);
  return ext === '.vrm' || ext === '.glb';
}

function isGltfJson(name) {
  const ext = getExtLower(name);
  return ext === '.gltf' || ext === '.gltf.json' || ext === '.json';
}

function isPmx(name) {
  const ext = getExtLower(name);
  return ext === '.pmx';
}

function isZip(name) {
  return getExtLower(name) === '.zip';
}

async function fileToEntry(file, overridePath = null) {
  const buf = await file.arrayBuffer();
  const relPath = normalizePath(overridePath || file.webkitRelativePath || file.name);
  const name = relPath.split('/').pop() || file.name;
  return {
    path: relPath,
    name,
    bytes: new Uint8Array(buf),
  };
}

function readAllDirectoryEntries(dirReader) {
  return new Promise((resolve, reject) => {
    const all = [];
    const readBatch = () => {
      dirReader.readEntries(
        (batch) => {
          if (!batch || batch.length === 0) {
            resolve(all);
            return;
          }
          all.push(...batch);
          readBatch();
        },
        (err) => reject(err)
      );
    };
    readBatch();
  });
}

async function traverseFileSystemEntry(entry, prefix = '') {
  if (!entry) return [];
  if (entry.isFile) {
    const file = await new Promise((resolve, reject) => {
      entry.file(resolve, reject);
    });
    const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
    return [await fileToEntry(file, rel)];
  }
  if (entry.isDirectory) {
    const reader = entry.createReader();
    const children = await readAllDirectoryEntries(reader);
    const nextPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
    const out = [];
    for (const child of children) {
      if (child.name === '__MACOSX' || child.name === '.DS_Store') continue;
      const sub = await traverseFileSystemEntry(child, nextPrefix);
      out.push(...sub);
    }
    return out;
  }
  return [];
}

function pickPrimaryModelFromEntries(entries, sourceKind, sourceLabel) {
  if (!entries || entries.length === 0) {
    throw new Error('読み込めるファイルが見つかりませんでした。');
  }

  // Prefer VRM / GLB if present
  const vrmFiles = entries.filter((e) => isVrmOrGlb(e.name));
  if (vrmFiles.length > 0) {
    vrmFiles.sort((a, b) => a.path.split('/').length - b.path.split('/').length || a.path.localeCompare(b.path));
    const primary = vrmFiles[0];
    return {
      kind: 'vrm',
      name: primary.name,
      sourceKind,
      sourceLabel,
      primaryFile: primary,
      files: entries,
    };
  }

  // Next, PMX (with bundled textures & readme files preserved!)
  const pmxFiles = entries.filter((e) => isPmx(e.name));
  if (pmxFiles.length > 0) {
    pmxFiles.sort((a, b) => a.path.split('/').length - b.path.split('/').length || a.path.localeCompare(b.path));
    const primary = pmxFiles[0];
    return {
      kind: 'pmx',
      name: primary.name,
      sourceKind,
      sourceLabel,
      primaryFile: primary,
      files: entries,
      pmxCandidates: pmxFiles.map((e) => ({ path: e.path, name: e.name })),
    };
  }

  // Next, glTF JSON (.gltf / .gltf.json / .json)
  const gltfFiles = entries.filter((e) => isGltfJson(e.name));
  if (gltfFiles.length > 0) {
    // Prefer .gltf / .gltf.json over arbitrary .json
    gltfFiles.sort((a, b) => {
      const score = (n) => (n.toLowerCase().endsWith('.gltf') ? 0 : n.toLowerCase().endsWith('.gltf.json') ? 1 : 2);
      return score(a.name) - score(b.name) || a.path.split('/').length - b.path.split('/').length;
    });
    const primary = gltfFiles[0];
    return {
      kind: 'gltf-json',
      name: primary.name,
      sourceKind,
      sourceLabel,
      primaryFile: primary,
      files: entries,
    };
  }

  // Check if user dropped an unsupported .pmd file
  if (entries.some((e) => getExtLower(e.name) === '.pmd')) {
    throw new Error('PMD 形式は規約ゲートおよび Phase 1 対象外です。PMX 2.0/2.1 または VRM / GLB ファイルを選択してください。');
  }

  throw new Error('対応形式（.vrm / .glb / .gltf / .json / .pmx / .zip）のモデルファイルが見つかりませんでした。');
}

/**
 * Intake from a browser DragEvent's DataTransfer (supports single file, folder, and ZIP).
 */
export async function intakeFromDataTransfer(dataTransfer, onProgress) {
  const items = dataTransfer?.items ? Array.from(dataTransfer.items) : [];
  const fsEntries = items
    .map((item) => (typeof item.webkitGetAsEntry === 'function' ? item.webkitGetAsEntry() : null))
    .filter(Boolean);

  if (fsEntries.length > 0) {
    const hasDirectory = fsEntries.some((e) => e.isDirectory);
    if (hasDirectory) {
      if (onProgress) onProgress('フォルダ内ファイルを再帰スキャン中...');
      const allEntries = [];
      for (const entry of fsEntries) {
        const sub = await traverseFileSystemEntry(entry, '');
        allEntries.push(...sub);
      }
      const rootLabel = fsEntries.map((e) => e.name).join(', ');
      return pickPrimaryModelFromEntries(allEntries, 'folder', `フォルダ: ${rootLabel} (${allEntries.length}件)`);
    }
  }

  const files = dataTransfer?.files ? Array.from(dataTransfer.files) : [];
  return intakeFromFileList(files, 'drop', onProgress);
}

/**
 * Intake from a FileList / File[] (file picker or folder picker or non-directory drop).
 */
export async function intakeFromFileList(fileList, origin = 'picker', onProgress) {
  const files = Array.from(fileList || []);
  if (files.length === 0) {
    throw new Error('ファイルが選択されていません。');
  }

  // Single ZIP file -> extract in memory
  if (files.length === 1 && isZip(files[0].name)) {
    const zipFile = files[0];
    if (onProgress) onProgress(`ZIP を展開中: ${zipFile.name} ...`);
    const buf = await zipFile.arrayBuffer();
    const entries = await extractZipEntries(buf);
    return pickPrimaryModelFromEntries(entries, 'zip', `ZIP: ${zipFile.name} (${entries.length}件)`);
  }

  // Check if any file has webkitRelativePath with '/' (folder picker)
  const isFolder = files.some((f) => f.webkitRelativePath && f.webkitRelativePath.includes('/'));
  if (onProgress) {
    onProgress(isFolder ? `フォルダ内 ${files.length} ファイルを読み込み中...` : `ファイルを読み込み中 (${files[0].name})...`);
  }

  const entries = [];
  for (const f of files) {
    if (f.name === '.DS_Store') continue;
    entries.push(await fileToEntry(f));
  }

  const label = isFolder
    ? `フォルダ (${entries.length}件)`
    : files.length === 1
      ? `単一ファイル: ${files[0].name}`
      : `複数ファイル (${entries.length}件)`;

  return pickPrimaryModelFromEntries(entries, isFolder ? 'folder' : 'single', label);
}

/**
 * Fetch a redistributable sample model (CDN for Seed-san / AliciaSolid / Gene Light; local for synthetic glTF).
 */
export async function intakeFromSample(sampleId, onProgress) {
  const sample = SAMPLE_MODELS[sampleId];
  if (!sample) {
    throw new Error(`未知のサンプル ID です: ${sampleId}`);
  }

  if (onProgress) onProgress(`サンプル取得中: ${sample.label} ...`);
  const resp = await fetch(sample.url);
  if (!resp.ok) {
    throw new Error(`サンプル取得失敗 (${sample.label}): HTTP ${resp.status}`);
  }
  const primaryBytes = new Uint8Array(await resp.arrayBuffer());
  const primaryEntry = {
    path: sample.fileName,
    name: sample.fileName,
    bytes: primaryBytes,
  };

  const files = [primaryEntry];

  // For PMX CDN sample (CG-CA Gene Light), also fetch repo README.md / LICENSE so pmx_terms_gate inspects real terms!
  if (sample.bundledUrls && sample.bundledUrls.length > 0) {
    for (const extra of sample.bundledUrls) {
      try {
        const extraResp = await fetch(extra.url);
        if (extraResp.ok) {
          const extraBytes = new Uint8Array(await extraResp.arrayBuffer());
          files.push({
            path: extra.name,
            name: extra.name,
            bytes: extraBytes,
          });
        }
      } catch {
        // Non-fatal if an optional companion file (e.g. LICENSE) is absent
      }
    }
  }

  return {
    kind: sample.kind,
    name: sample.fileName,
    sourceKind: 'sample',
    sourceLabel: `サンプル: ${sample.label}`,
    primaryFile: primaryEntry,
    files,
    resourceBaseUrl: sample.resourceBaseUrl || null,
    sampleMeta: sample,
  };
}

// ============================================================================
// Phase 2: Multi-file Batch Intake Helpers (collects ALL .vrm/.glb/.gltf/.json)
// ============================================================================
function isBatchSupportedModel(name) {
  return isVrmOrGlb(name) || isGltfJson(name);
}

/**
 * Collect all batch-processable model files (.vrm / .glb / .gltf / .gltf.json / .json)
 * from a DragEvent DataTransfer (supports multi-file drop, folder drop, and ZIP drop).
 */
export async function intakeBatchFilesFromDataTransfer(dataTransfer, onProgress) {
  const items = dataTransfer?.items ? Array.from(dataTransfer.items) : [];
  const fsEntries = items
    .map((item) => (typeof item.webkitGetAsEntry === 'function' ? item.webkitGetAsEntry() : null))
    .filter(Boolean);

  if (fsEntries.length > 0 && fsEntries.some((e) => e.isDirectory)) {
    if (onProgress) onProgress('バッチ用フォルダ内ファイルを再帰スキャン中...');
    const allEntries = [];
    for (const entry of fsEntries) {
      const sub = await traverseFileSystemEntry(entry, '');
      allEntries.push(...sub);
    }
    return filterAndExpandBatchEntries(allEntries, onProgress);
  }

  const files = dataTransfer?.files ? Array.from(dataTransfer.files) : [];
  return intakeBatchFilesFromFileList(files, onProgress);
}

/**
 * Collect all batch-processable model files from a FileList / File[].
 * Any dropped/selected .zip is expanded in memory so multiple models inside ZIPs work too.
 */
export async function intakeBatchFilesFromFileList(fileList, onProgress) {
  const files = Array.from(fileList || []);
  const rawEntries = [];
  for (const f of files) {
    if (!f || f.name === '.DS_Store') continue;
    rawEntries.push(await fileToEntry(f));
  }
  return filterAndExpandBatchEntries(rawEntries, onProgress);
}

async function filterAndExpandBatchEntries(rawEntries, onProgress) {
  const collected = [];
  const skipped = [];

  for (const entry of rawEntries) {
    if (isZip(entry.name)) {
      if (onProgress) onProgress(`バッチ ZIP を展開中: ${entry.name} ...`);
      const zipEntries = await extractZipEntries(entry.bytes.buffer.slice(entry.bytes.byteOffset, entry.bytes.byteOffset + entry.bytes.byteLength));
      const zipStem = entry.name.replace(/\.zip$/i, '');
      for (const ze of zipEntries) {
        if (isBatchSupportedModel(ze.name)) {
          collected.push({
            relativePath: `${zipStem}/${ze.path}`,
            name: ze.name,
            bytes: ze.bytes,
          });
        } else {
          skipped.push(`${zipStem}/${ze.path}`);
        }
      }
      continue;
    }

    if (isBatchSupportedModel(entry.name)) {
      collected.push({
        relativePath: entry.path || entry.name,
        name: entry.name,
        bytes: entry.bytes,
      });
    } else {
      skipped.push(entry.path || entry.name);
    }
  }

  return { files: collected, skipped };
}