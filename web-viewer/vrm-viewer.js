import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import {
  MToonMaterialLoaderPlugin,
  VRMLoaderPlugin,
  VRMUtils,
} from '@pixiv/three-vrm';
import { MToonNodeMaterial } from '@pixiv/three-vrm/nodes';

export const VRM_PRESETS = {
  vrm1: {
    id: 'vrm1',
    label: 'Seed-san (VRM 1.0)',
    versionExpected: '1',
    url: 'https://cdn.jsdelivr.net/gh/vrm-c/vrm-specification@master/samples/Seed-san/vrm/Seed-san.vrm',
    sourceUrl: 'https://github.com/vrm-c/vrm-specification/blob/master/samples/Seed-san/vrm/Seed-san.vrm',
    license: 'VRM Public License 1.0 (VirtualCast, Inc.)',
  },
  vrm0: {
    id: 'vrm0',
    label: 'AliciaSolid (VRM 0.x / 0.51)',
    versionExpected: '0',
    url: 'https://cdn.jsdelivr.net/gh/vrm-c/UniVRM@master/Tests/Models/Alicia_vrm-0.51/AliciaSolid_vrm-0.51.vrm',
    sourceUrl: 'https://github.com/vrm-c/UniVRM/blob/master/Tests/Models/Alicia_vrm-0.51/AliciaSolid_vrm-0.51.vrm',
    license: 'ニコニ立体ちゃんライセンス (DWANGO Co., Ltd.)',
  },
};

function createVrmGltfLoader() {
  const loader = new GLTFLoader();
  loader.crossOrigin = 'anonymous';
  loader.register((parser) => {
    const mtoonMaterialPlugin = new MToonMaterialLoaderPlugin(parser, {
      materialType: MToonNodeMaterial,
    });
    return new VRMLoaderPlugin(parser, {
      mtoonMaterialPlugin,
    });
  });
  return loader;
}

export class VrmViewerSession {
  constructor() {
    this.vrm = null;
    this.rootGroup = new THREE.Group();
    this.rootGroup.name = 'HimorogiVrmWrapper';
    this.swayEnabled = true;
    this.elapsed = 0;
    this.impulseVelocity = 0;
    this.impulsePhase = 0;
    this.restQuaternions = new Map();
    this.lastMaxSpringDeg = 0;
    this.lastAvgSpringDeg = 0;
    this.objectUrls = [];
  }

  async loadFromUrl(url, label, onProgress) {
    const t0 = performance.now();
    const loader = createVrmGltfLoader();
    const gltf = await loader.loadAsync(url, (evt) => {
      if (onProgress && evt.total > 0) {
        onProgress((evt.loaded / evt.total) * 100, evt.loaded, evt.total);
      }
    });
    return this._attachGltf(gltf, label, performance.now() - t0);
  }

  async loadFromFile(file, onProgress) {
    const blobUrl = URL.createObjectURL(file);
    this.objectUrls.push(blobUrl);
    try {
      return await this.loadFromUrl(blobUrl, file.name, onProgress);
    } finally {
      // Keep revoked on dispose; blob URL is already decoded into GPU/CPU buffers after loadAsync.
      URL.revokeObjectURL(blobUrl);
      this.objectUrls = this.objectUrls.filter((u) => u !== blobUrl);
    }
  }

  _attachGltf(gltf, label, loadMs) {
    const vrm = gltf.userData.vrm;
    if (!vrm) {
      throw new Error('Loaded glTF/GLB does not contain VRM extension data (gltf.userData.vrm is undefined).');
    }

    VRMUtils.removeUnnecessaryVertices(gltf.scene);
    VRMUtils.combineSkeletons(gltf.scene);

    const metaVersion = String(vrm.meta?.metaVersion ?? 'unknown');
    const rotatedVrm0 = metaVersion === '0';
    if (rotatedVrm0) {
      VRMUtils.rotateVRM0(vrm);
    }

    // Count MToonNodeMaterial instances to confirm WebGPURenderer-compatible shader path
    let mtoonNodeCount = 0;
    let totalMaterials = 0;
    vrm.scene.traverse((obj) => {
      if (obj.isMesh) {
        obj.frustumCulled = false;
        const mats = Array.isArray(obj.material) ? obj.material : [obj.material];
        for (const m of mats) {
          if (!m) continue;
          totalMaterials += 1;
          if (m instanceof MToonNodeMaterial || m.isMToonNodeMaterial) {
            mtoonNodeCount += 1;
          }
        }
      }
    });

    this.vrm = vrm;
    this.rootGroup.position.set(0, 0, 0);
    this.rootGroup.rotation.set(0, 0, 0);
    this.rootGroup.add(vrm.scene);

    // Capture initial joint quaternions for live SpringBone sway telemetry
    this.restQuaternions.clear();
    const joints = vrm.springBoneManager?.joints ?? [];
    for (const joint of joints) {
      if (joint?.bone) {
        this.restQuaternions.set(joint, joint.bone.quaternion.clone());
      }
    }

    const colliderCount = vrm.springBoneManager?.colliders?.size ?? 0;
    const jointCount = vrm.springBoneManager?.joints?.size ?? 0;
    const box = new THREE.Box3().setFromObject(this.rootGroup);
    const size = new THREE.Vector3();
    const center = new THREE.Vector3();
    box.getSize(size);
    box.getCenter(center);

    return {
      kind: 'vrm',
      label,
      metaVersion,
      rotatedVrm0,
      modelName: vrm.meta?.name || vrm.meta?.title || label,
      jointCount,
      colliderCount,
      mtoonNodeCount,
      totalMaterials,
      sharedThreeOk: vrm.scene instanceof THREE.Object3D,
      loadMs: Math.round(loadMs),
      bounds: { center, size },
    };
  }

  triggerImpulse() {
    this.impulseVelocity = 1.0;
    this.impulsePhase = 0;
  }

  setSwayEnabled(enabled) {
    this.swayEnabled = Boolean(enabled);
    if (!this.swayEnabled) {
      this.rootGroup.position.set(0, 0, 0);
      this.rootGroup.rotation.set(0, 0, 0);
      if (this.vrm?.humanoid) {
        const head = this.vrm.humanoid.getNormalizedBoneNode('head');
        const spine = this.vrm.humanoid.getNormalizedBoneNode('spine');
        if (head) head.rotation.set(0, 0, 0);
        if (spine) spine.rotation.set(0, 0, 0);
      }
    }
  }

  update(deltaSeconds) {
    if (!this.vrm) return;
    const dt = Math.min(Math.max(deltaSeconds, 0), 0.05);
    this.elapsed += dt;

    let offsetX = 0;
    let yaw = 0;
    let headZ = 0;
    let spineY = 0;

    if (this.swayEnabled) {
      offsetX += Math.sin(this.elapsed * 2.1) * 0.14;
      yaw += Math.sin(this.elapsed * 1.4) * 0.24;
      headZ += Math.sin(this.elapsed * 2.1 - 0.5) * 0.16;
      spineY += Math.sin(this.elapsed * 1.4) * 0.14;
    }

    if (this.impulseVelocity > 0.002) {
      this.impulsePhase += dt * 11.0;
      const damp = this.impulseVelocity;
      offsetX += Math.sin(this.impulsePhase) * 0.22 * damp;
      yaw += Math.cos(this.impulsePhase * 0.8) * 0.35 * damp;
      this.impulseVelocity *= Math.exp(-3.2 * dt);
    } else {
      this.impulseVelocity = 0;
    }

    this.rootGroup.position.x = offsetX;
    this.rootGroup.rotation.y = yaw;

    if (this.vrm.humanoid) {
      const head = this.vrm.humanoid.getNormalizedBoneNode('head');
      const spine = this.vrm.humanoid.getNormalizedBoneNode('spine');
      if (head) head.rotation.z = headZ;
      if (spine) spine.rotation.y = spineY;
    }

    this.vrm.update(dt);

    // Measure live SpringBone angular displacement from rest pose
    let maxRad = 0;
    let sumRad = 0;
    let count = 0;
    for (const [joint, restQ] of this.restQuaternions.entries()) {
      if (!joint?.bone) continue;
      const angle = joint.bone.quaternion.angleTo(restQ);
      if (angle > maxRad) maxRad = angle;
      sumRad += angle;
      count += 1;
    }
    this.lastMaxSpringDeg = THREE.MathUtils.radToDeg(maxRad);
    this.lastAvgSpringDeg = count > 0 ? THREE.MathUtils.radToDeg(sumRad / count) : 0;
  }

  dispose() {
    for (const url of this.objectUrls) {
      URL.revokeObjectURL(url);
    }
    this.objectUrls = [];
    if (this.vrm) {
      this.rootGroup.remove(this.vrm.scene);
      VRMUtils.deepDispose(this.vrm.scene);
      this.vrm = null;
    }
    this.restQuaternions.clear();
  }
}