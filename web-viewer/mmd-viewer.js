import * as THREE from 'three';

// Standard MMD-to-meter scale (1 MMD unit ≈ 0.08 m) so PMX fits the same 1m studio grid as VRM.
const MMD_TO_METER_SCALE = 0.08;

export const PMX_PRESET = {
  id: 'gene_light',
  label: 'CG-CA Gene Light (PMX, physics OFF)',
  url: 'https://cdn.jsdelivr.net/gh/mmdagent-ex/gene@main/Gene_light.pmx',
  sourceUrl: 'https://github.com/mmdagent-ex/gene',
  license: 'CC-BY 4.0 — CG-CA Gene (c) 2023 by Nagoya Institute of Technology, Moonshot R&D Goal 1 Avatar Symbiotic Society (academic / personal non-commercial design permission)',
};

let cachedMmdModulePromise = null;

async function loadThreeMmdModule() {
  if (!cachedMmdModulePromise) {
    // Isolated dynamic import of MMDLoader only (physics / Ammo.js not loaded).
    cachedMmdModulePromise = import('@takahirox/three-mmd/loaders/MMDLoader.js');
  }
  return cachedMmdModulePromise;
}

function normalizeRelPath(path) {
  return String(path || '')
    .replace(/\\/g, '/')
    .replace(/^\.\//, '')
    .replace(/^\/+/, '')
    .toLowerCase();
}

export class MmdViewerSession {
  constructor() {
    this.mesh = null;
    this.rootGroup = new THREE.Group();
    this.rootGroup.name = 'HimorogiMmdWrapper';
    this.blobUrls = [];
  }

  async loadFromUrl(url, label, onProgress) {
    const t0 = performance.now();
    const { MMDLoader } = await loadThreeMmdModule();
    const loader = new MMDLoader();
    loader.setCrossOrigin('anonymous');

    const mesh = await new Promise((resolve, reject) => {
      loader.load(
        url,
        (loadedMesh) => resolve(loadedMesh),
        (evt) => {
          if (onProgress && evt.total > 0) {
            onProgress((evt.loaded / evt.total) * 100, evt.loaded, evt.total);
          }
        },
        (err) => reject(err instanceof Error ? err : new Error(String(err)))
      );
    });

    return this._attachMesh(mesh, label, performance.now() - t0);
  }

  async loadFromFileList(fileList, onProgress) {
    const files = Array.from(fileList || []);
    const pmxFile = files.find((f) => /\.pm[xd]$/i.test(f.name));
    if (!pmxFile) {
      throw new Error('選択されたファイルの中に .pmx / .pmd が見つかりません。');
    }

    // Build lookup map from relative path & basename to Blob URLs so MMDLoader resolves textures locally.
    const urlByRel = new Map();
    const urlByBase = new Map();
    const pmxRelDir = pmxFile.webkitRelativePath
      ? pmxFile.webkitRelativePath.replace(/\\/g, '/').replace(/[^/]+$/, '')
      : '';

    for (const f of files) {
      const blobUrl = URL.createObjectURL(f);
      this.blobUrls.push(blobUrl);
      const rawRel = (f.webkitRelativePath || f.name).replace(/\\/g, '/');
      const strippedRel = pmxRelDir && rawRel.startsWith(pmxRelDir)
        ? rawRel.slice(pmxRelDir.length)
        : rawRel;
      urlByRel.set(normalizeRelPath(strippedRel), blobUrl);
      urlByRel.set(normalizeRelPath(rawRel), blobUrl);
      urlByBase.set(normalizeRelPath(f.name), blobUrl);
    }

    const knownBlobUrls = new Set(this.blobUrls);
    const manager = new THREE.LoadingManager();
    manager.setURLModifier((requestedUrl) => {
      if (knownBlobUrls.has(requestedUrl) || requestedUrl.startsWith('data:')) {
        return requestedUrl;
      }
      const stripped = requestedUrl.replace(/^blob:https?:\/\/[^/]+\//i, '').replace(/^local-pmx:\/\//, '');
      const cleaned = normalizeRelPath(decodeURIComponent(stripped));
      if (urlByRel.has(cleaned)) return urlByRel.get(cleaned);
      const base = cleaned.split('/').pop();
      if (base && urlByBase.has(base)) return urlByBase.get(base);
      return requestedUrl;
    });

    const t0 = performance.now();
    const { MMDLoader } = await loadThreeMmdModule();
    const loader = new MMDLoader(manager);
    loader.setResourcePath('');
    const pmxKey = normalizeRelPath(pmxFile.name);
    const pmxBlobUrl = urlByBase.get(pmxKey);

    const mesh = await new Promise((resolve, reject) => {
      loader.load(
        pmxBlobUrl,
        (loadedMesh) => resolve(loadedMesh),
        (evt) => {
          if (onProgress && evt.total > 0) {
            onProgress((evt.loaded / evt.total) * 100, evt.loaded, evt.total);
          }
        },
        (err) => reject(err instanceof Error ? err : new Error(String(err)))
      );
    });

    return this._attachMesh(mesh, pmxFile.name, performance.now() - t0);
  }

  _attachMesh(mesh, label, loadMs) {
    mesh.frustumCulled = false;
    this.mesh = mesh;
    this.rootGroup.scale.setScalar(MMD_TO_METER_SCALE);
    this.rootGroup.position.set(0, 0, 0);
    this.rootGroup.rotation.set(0, 0, 0);
    this.rootGroup.add(mesh);
    this.rootGroup.updateMatrixWorld(true);

    const materials = Array.isArray(mesh.material) ? mesh.material : [mesh.material];
    const materialTypes = [...new Set(materials.filter(Boolean).map((m) => m.type || m.constructor?.name || 'Material'))];
    const boneCount = mesh.skeleton?.bones?.length ?? 0;
    const vertexCount = mesh.geometry?.attributes?.position?.count ?? 0;

    const box = new THREE.Box3().setFromObject(this.rootGroup);
    const size = new THREE.Vector3();
    const center = new THREE.Vector3();
    box.getSize(size);
    box.getCenter(center);

    return {
      kind: 'pmx',
      label,
      physics: 'OFF',
      vertexCount,
      boneCount,
      materialCount: materials.length,
      materialTypes,
      sharedThreeOk: mesh instanceof THREE.SkinnedMesh && mesh instanceof THREE.Object3D,
      loadMs: Math.round(loadMs),
      bounds: { center, size },
    };
  }

  update(_deltaSeconds) {
    // Physics intentionally OFF for this spike (SPEC.md item 3).
  }

  dispose() {
    if (this.mesh) {
      this.rootGroup.remove(this.mesh);
      if (this.mesh.geometry) {
        this.mesh.geometry.dispose();
      }
      const mats = Array.isArray(this.mesh.material) ? this.mesh.material : [this.mesh.material];
      for (const m of mats) {
        if (!m) continue;
        for (const key of Object.keys(m)) {
          const val = m[key];
          if (val && typeof val === 'object' && val.isTexture && typeof val.dispose === 'function') {
            val.dispose();
          }
        }
        if (typeof m.dispose === 'function') m.dispose();
      }
      this.mesh = null;
    }
    for (const url of this.blobUrls) {
      URL.revokeObjectURL(url);
    }
    this.blobUrls = [];
  }
}