/**
 * Himorogi Web Viewer — Phase 4 SpringBone 3D Visualizer, Raycast Picker & Live Preview.
 *
 * WebGPURenderer-compatible (Three.js r186 + @pixiv/three-vrm 3.7.0):
 *  - Colour-codes SpringBone chains by Himorogi's 7 categories (+ exclude / unclassified)
 *  - Highlights selected chain with brighter accent & thicker joints/segments
 *  - Supports accurate 3D viewport click selection via THREE.Raycaster
 *  - Renders VRM SpringBone Sphere & Capsule colliders (toggleable ON/OFF)
 *  - Applies real-time stiffness / gravityPower / dragForce / hitRadius preview
 *    to live VRMSpringBoneJoints while preserving original settings for reset
 */

import * as THREE from 'three';
import {
  CHAIN_OVERRIDE_EXCLUDE,
  DEFAULT_SPRINGBONE_BOUNDS,
  DEFAULT_SPRINGBONE_PRESETS,
  SPRINGBONE_BOUNDED_PARAMS,
  classifyChainVisualHint,
  clampParam,
  getCategoryStyle,
} from './overrides-schema.js';

const UP_AXIS = new THREE.Vector3(0, 1, 0);
const _matInvRoot = new THREE.Matrix4();
const _matLocal = new THREE.Matrix4();
const _posA = new THREE.Vector3();
const _posB = new THREE.Vector3();
const _mid = new THREE.Vector3();
const _dir = new THREE.Vector3();
const _quat = new THREE.Quaternion();
const _scale = new THREE.Vector3();

const SHARED_UNIT_SPHERE = new THREE.SphereGeometry(1, 12, 10);
const SHARED_UNIT_CYLINDER = new THREE.CylinderGeometry(1, 1, 1, 8, 1, false);
const SHARED_WIRE_SPHERE = new THREE.SphereGeometry(1, 14, 10);
const SHARED_WIRE_CYLINDER = new THREE.CylinderGeometry(1, 1, 1, 12, 1, true);

function createOverlayMaterial(colorHexOrInt, opacity = 0.88, wireframe = false) {
  return new THREE.MeshBasicMaterial({
    color: colorHexOrInt,
    transparent: true,
    opacity,
    wireframe,
    depthTest: false,
    depthWrite: false,
  });
}

function getObjectWorldPosition(obj, outVec) {
  obj.updateWorldMatrix(true, false);
  return outVec.setFromMatrixPosition(obj.matrixWorld);
}

/**
 * Inspect live VRM scene skeleton & VRMSpringBoneManager to produce
 * immediate runtime chain + bone tree info (even before Pyodide boots).
 */
export function inspectVrmRuntimeSpringBones(vrm, presetsConfig = null) {
  if (!vrm || !vrm.scene) {
    return {
      nodes: [],
      runtimeChains: [],
      colliderCount: 0,
      jointCount: 0,
    };
  }

  // Build humanoid bone reverse lookup: Object3D -> humanoidBoneName
  const objToHumanoid = new Map();
  const humanBones = vrm.humanoid?.humanBones || {};
  for (const [boneName, rec] of Object.entries(humanBones)) {
    const rawNode = rec?.node || vrm.humanoid?.getRawBoneNode?.(boneName);
    if (rawNode) objToHumanoid.set(rawNode, boneName);
    const normNode = vrm.humanoid?.getNormalizedBoneNode?.(boneName);
    if (normNode && !objToHumanoid.has(normNode)) objToHumanoid.set(normNode, boneName);
  }

  // Traverse vrm.scene to build node hierarchy
  const objToIdx = new Map();
  const nodes = [];
  const visit = (obj, parentIdx) => {
    // Skip non-bone helper meshes unless they have children or are humanoid/joint
    const idx = nodes.length;
    objToIdx.set(obj, idx);
    const rec = {
      index: idx,
      name: obj.name || `node_${idx}`,
      parent: parentIdx,
      children: [],
      humanoidBone: objToHumanoid.get(obj) || null,
      isBone: Boolean(obj.isBone),
      isMesh: Boolean(obj.isMesh),
    };
    nodes.push(rec);
    if (parentIdx >= 0) {
      nodes[parentIdx].children.push(idx);
    }
    for (const child of obj.children || []) {
      visit(child, idx);
    }
  };
  visit(vrm.scene, -1);

  // Inspect live springBoneManager joints
  const sbMgr = vrm.springBoneManager;
  const joints = sbMgr?.joints ? Array.from(sbMgr.joints) : [];
  const jointByBone = new Map();
  for (const j of joints) {
    if (j?.bone) jointByBone.set(j.bone, j);
  }

  // Find root joints (parent is not another springbone joint)
  const visitedJoints = new Set();
  const runtimeChains = [];
  let chainSeq = 0;

  const findNearestHumanoidAncestor = (obj) => {
    let cur = obj?.parent;
    while (cur) {
      if (objToHumanoid.has(cur)) return objToHumanoid.get(cur);
      cur = cur.parent;
    }
    return null;
  };

  for (const joint of joints) {
    if (!joint?.bone) continue;
    const parentBone = joint.bone.parent;
    if (parentBone && jointByBone.has(parentBone)) continue;
    if (visitedJoints.has(joint)) continue;

    // Walk down chain
    const chainJoints = [];
    const chainObjs = [];
    const nodeNames = [];
    let cur = joint;
    while (cur && cur.bone && !visitedJoints.has(cur)) {
      visitedJoints.add(cur);
      chainJoints.push(cur);
      chainObjs.push(cur.bone);
      nodeNames.push(cur.bone.name || `joint_${chainSeq}_${chainObjs.length}`);
      const nextChild = cur.child;
      if (nextChild && jointByBone.has(nextChild)) {
        cur = jointByBone.get(nextChild);
      } else {
        if (nextChild && nextChild !== cur.bone) {
          chainObjs.push(nextChild);
          nodeNames.push(nextChild.name || `${nodeNames[nodeNames.length - 1]}_end`);
        }
        break;
      }
    }

    const rootName = nodeNames[0] || `chain_${chainSeq}`;
    const anchorHumanoid = findNearestHumanoidAncestor(chainObjs[0]);
    const hint = classifyChainVisualHint(nodeNames, anchorHumanoid, presetsConfig, '');
    const s0 = chainJoints[0]?.settings || {};

    runtimeChains.push({
      id: `runtime:${rootName}:${chainSeq}`,
      rootBoneName: rootName,
      name: rootName,
      source: 'existing',
      autoCategory: hint.category,
      matchMethod: hint.method,
      matchedKeywords: hint.matchedKeywords,
      anchorHumanoidBone: anchorHumanoid,
      nodeNames,
      jointCount: chainObjs.length,
      chainLengthM: null,
      lengthTier: null,
      rationale: hint.category
        ? `既存 VRM SpringBone（ルールヒント: ${hint.category} / ${hint.method}）`
        : '既存 VRM SpringBone（カテゴリ未推定・手動付け替え可能）',
      rootSettings: {
        stiffness: Number(s0.stiffness ?? 1.0),
        gravityPower: Number(s0.gravityPower ?? 0.0),
        dragForce: Number(s0.dragForce ?? 0.4),
        hitRadius: Number(s0.hitRadius ?? 0.02),
      },
    });
    chainSeq += 1;
  }

  return {
    nodes,
    runtimeChains,
    colliderCount: sbMgr?.colliders?.size ?? 0,
    jointCount: joints.length,
  };
}

export class SpringBoneVisualizer {
  constructor(vrm, rootGroup) {
    this.vrm = vrm;
    this.rootGroup = rootGroup;

    this.overlayRoot = new THREE.Group();
    this.overlayRoot.name = 'HimorogiSpringBoneOverlayRoot';
    this.chainGroup = new THREE.Group();
    this.chainGroup.name = 'HimorogiSpringBoneChains';
    this.colliderGroup = new THREE.Group();
    this.colliderGroup.name = 'HimorogiSpringBoneColliders';

    this.overlayRoot.add(this.chainGroup);
    this.overlayRoot.add(this.colliderGroup);
    this.rootGroup.add(this.overlayRoot);

    this.showChains = false;
    this.showColliders = false;
    this.chainGroup.visible = false;
    this.colliderGroup.visible = false;

    this.selectedRootName = null;
    this.chainVisuals = []; // [{ chain, objects, spheres, segments, mats }]
    this.pickMeshes = [];
    this.colliderVisuals = []; // [{ collider, holder, materials }]
    this.disposableMaterials = [];

    // Map bone name -> Object3D[] for resolving Pyodide chains onto Three.js skeleton
    this.bonesByName = new Map();
    this.vrm.scene.traverse((obj) => {
      if (!obj.name) return;
      if (!this.bonesByName.has(obj.name)) {
        this.bonesByName.set(obj.name, []);
      }
      this.bonesByName.get(obj.name).push(obj);
    });

    // Preserve original VRMSpringBoneJoint settings for non-destructive live preview
    this.origJointSettings = new Map();
    this.jointByBone = new Map();
    const joints = this.vrm.springBoneManager?.joints;
    if (joints) {
      for (const j of joints) {
        if (j?.bone) {
          this.jointByBone.set(j.bone, j);
        }
        if (j?.settings) {
          this.origJointSettings.set(j, {
            stiffness: Number(j.settings.stiffness ?? 1.0),
            gravityPower: Number(j.settings.gravityPower ?? 0.0),
            dragForce: Number(j.settings.dragForce ?? 0.4),
            hitRadius: Number(j.settings.hitRadius ?? 0.02),
          });
        }
      }
    }

    this._buildColliderVisuals();
  }

  _clearChainVisuals() {
    while (this.chainGroup.children.length > 0) {
      this.chainGroup.remove(this.chainGroup.children[0]);
    }
    for (const m of this.disposableMaterials) {
      m.dispose();
    }
    this.disposableMaterials = [];
    this.chainVisuals = [];
    this.pickMeshes = [];
  }

  _clearColliderVisuals() {
    while (this.colliderGroup.children.length > 0) {
      this.colliderGroup.remove(this.colliderGroup.children[0]);
    }
    for (const cv of this.colliderVisuals) {
      for (const m of cv.materials) {
        m.dispose();
      }
    }
    this.colliderVisuals = [];
  }

  _resolveChainObjects(nodeNames) {
    if (!Array.isArray(nodeNames) || nodeNames.length === 0) return [];
    const resolved = [];
    let prevObj = null;

    for (const nm of nodeNames) {
      const candidates = this.bonesByName.get(nm);
      if (!candidates || candidates.length === 0) continue;
      let chosen = candidates[0];
      if (candidates.length > 1 && prevObj) {
        const directChild = candidates.find((c) => c.parent === prevObj);
        if (directChild) chosen = directChild;
      }
      resolved.push(chosen);
      prevObj = chosen;
    }
    return resolved;
  }

  _buildColliderVisuals() {
    this._clearColliderVisuals();
    const colliders = this.vrm.springBoneManager?.colliders;
    if (!colliders || colliders.size === 0) return;

    for (const collider of colliders) {
      const shape = collider?.shape;
      if (!shape) continue;

      const radius = Math.max(0.002, Number(shape.radius ?? 0.05));
      const offset = shape.offset ? shape.offset.clone() : new THREE.Vector3();
      const tail = shape.tail ? shape.tail.clone() : null;

      const holder = new THREE.Group();
      const wireMat = createOverlayMaterial(0x22d3ee, 0.55, true);
      const fillMat = createOverlayMaterial(0x22d3ee, 0.12, false);
      const materials = [wireMat, fillMat];

      if (tail) {
        // Capsule collider: 2 spheres + connecting cylinder
        const capA = new THREE.Mesh(SHARED_WIRE_SPHERE, wireMat);
        capA.scale.setScalar(radius);
        capA.position.copy(offset);
        capA.renderOrder = 910;
        holder.add(capA);

        const capB = new THREE.Mesh(SHARED_WIRE_SPHERE, wireMat);
        capB.scale.setScalar(radius);
        capB.position.copy(tail);
        capB.renderOrder = 910;
        holder.add(capB);

        const diff = tail.clone().sub(offset);
        const len = diff.length();
        if (len > 1e-4) {
          const cyl = new THREE.Mesh(SHARED_WIRE_CYLINDER, wireMat);
          cyl.scale.set(radius, len, radius);
          cyl.position.copy(offset).add(tail).multiplyScalar(0.5);
          cyl.quaternion.setFromUnitVectors(UP_AXIS, diff.normalize());
          cyl.renderOrder = 910;
          holder.add(cyl);
        }
      } else {
        // Sphere collider
        const wire = new THREE.Mesh(SHARED_WIRE_SPHERE, wireMat);
        wire.scale.setScalar(radius);
        wire.position.copy(offset);
        wire.renderOrder = 910;
        holder.add(wire);

        const fill = new THREE.Mesh(SHARED_UNIT_SPHERE, fillMat);
        fill.scale.setScalar(radius);
        fill.position.copy(offset);
        fill.renderOrder = 909;
        holder.add(fill);
      }

      this.colliderGroup.add(holder);
      this.colliderVisuals.push({
        collider,
        holder,
        materials,
        wireMat,
        fillMat,
      });
    }
  }

  /**
   * Update overlay state, colour-coding, selection highlight, collider visibility,
   * and live SpringBone parameter preview.
   */
  setOverlayState({
    showChains = false,
    showColliders = false,
    chainsMeta = [],
    selectedRootName = null,
    presetOverrides = {},
    defaultPresets = DEFAULT_SPRINGBONE_PRESETS,
    bounds = DEFAULT_SPRINGBONE_BOUNDS,
    chainOverrides = {},
    applyLivePhysics = true,
  } = {}) {
    this.showChains = Boolean(showChains);
    this.showColliders = Boolean(showColliders);
    this.selectedRootName = selectedRootName || null;

    this.chainGroup.visible = this.showChains;
    this.colliderGroup.visible = this.showColliders;

    // Rebuild chain overlay meshes with updated category colours & selection highlight
    this._clearChainVisuals();
    const list = Array.isArray(chainsMeta) ? chainsMeta : [];

    // Track collider objects linked to the selected chain for accent highlight
    const linkedColliders = new Set();

    for (const chain of list) {
      const objects = this._resolveChainObjects(chain.nodeNames);
      if (objects.length === 0) continue;

      const isSelected = Boolean(this.selectedRootName && chain.rootBoneName === this.selectedRootName);
      const effCat = chain.effectiveCategory || chain.autoCategory || 'unclassified';
      const style = getCategoryStyle(effCat);
      const isExcluded = effCat === CHAIN_OVERRIDE_EXCLUDE;

      const jointColor = isSelected ? 0xffffff : style.colorInt;
      const segColor = style.colorInt;
      const jointOpacity = isSelected ? 0.98 : isExcluded ? 0.45 : 0.92;
      const segOpacity = isSelected ? 0.96 : isExcluded ? 0.35 : 0.78;

      const jointMat = createOverlayMaterial(jointColor, jointOpacity, false);
      const segMat = createOverlayMaterial(segColor, segOpacity, false);
      this.disposableMaterials.push(jointMat, segMat);

      let haloMat = null;
      if (isSelected) {
        haloMat = createOverlayMaterial(style.colorInt, 0.45, true);
        this.disposableMaterials.push(haloMat);
      }

      const spheres = [];
      const halos = [];
      const segments = [];

      for (let i = 0; i < objects.length; i++) {
        const isRoot = i === 0;
        const r = isSelected
          ? isRoot ? 0.022 : 0.016
          : isRoot ? 0.016 : 0.011;
        const sp = new THREE.Mesh(SHARED_UNIT_SPHERE, jointMat);
        sp.scale.setScalar(r);
        sp.renderOrder = isSelected ? 960 : 930;
        sp.userData = {
          isSpringBonePickTarget: true,
          rootBoneName: chain.rootBoneName,
          chainId: chain.id,
          jointIndex: i,
        };
        this.chainGroup.add(sp);
        spheres.push(sp);
        this.pickMeshes.push(sp);

        if (isSelected && haloMat) {
          const halo = new THREE.Mesh(SHARED_WIRE_SPHERE, haloMat);
          halo.scale.setScalar(r * 1.65);
          halo.renderOrder = 961;
          this.chainGroup.add(halo);
          halos.push(halo);
        }

        if (i < objects.length - 1) {
          const seg = new THREE.Mesh(SHARED_UNIT_CYLINDER, segMat);
          seg.renderOrder = isSelected ? 955 : 925;
          seg.userData = {
            isSpringBonePickTarget: true,
            rootBoneName: chain.rootBoneName,
            chainId: chain.id,
            jointIndex: i,
            segmentRadius: isSelected ? 0.0085 : isExcluded ? 0.0038 : 0.0055,
          };
          this.chainGroup.add(seg);
          segments.push(seg);
          this.pickMeshes.push(seg);
        }

        // Collect colliders linked to selected chain's live spring joints
        if (isSelected) {
          const liveJoint = this.jointByBone.get(objects[i]);
          if (liveJoint?.colliderGroups) {
            for (const cg of liveJoint.colliderGroups) {
              for (const col of cg?.colliders || []) {
                linkedColliders.add(col);
              }
            }
          }
        }
      }

      this.chainVisuals.push({
        chain,
        objects,
        spheres,
        halos,
        segments,
      });
    }

    // Update collider highlight colour for selected chain
    for (const cv of this.colliderVisuals) {
      const isLinked = linkedColliders.has(cv.collider);
      cv.wireMat.color.setHex(isLinked ? 0xfde047 : 0x22d3ee);
      cv.wireMat.opacity = isLinked ? 0.85 : 0.50;
      cv.fillMat.color.setHex(isLinked ? 0xfde047 : 0x22d3ee);
      cv.fillMat.opacity = isLinked ? 0.20 : 0.10;
    }

    // Apply live SpringBone parameter preview directly to VRMSpringBoneJoints
    if (applyLivePhysics) {
      this._applyLivePhysicsPreview(list, presetOverrides, defaultPresets, bounds, chainOverrides);
    }

    this.updateTransforms();
  }

  _applyLivePhysicsPreview(chainsMeta, presetOverrides, defaultPresets, bounds, chainOverrides) {
    if (this.origJointSettings.size === 0) return;

    // Build Bone Object3D -> effective category map from chainsMeta
    const boneToEffCat = new Map();
    for (const ch of chainsMeta) {
      const eff = chainOverrides?.[ch.rootBoneName] || ch.effectiveCategory || ch.autoCategory || null;
      const objs = this._resolveChainObjects(ch.nodeNames);
      for (const obj of objs) {
        boneToEffCat.set(obj, eff);
      }
    }

    for (const [joint, orig] of this.origJointSettings.entries()) {
      const settings = joint?.settings;
      if (!settings) continue;
      const effCat = joint.bone ? boneToEffCat.get(joint.bone) : null;

      if (effCat === CHAIN_OVERRIDE_EXCLUDE) {
        // Preview exclusion visually: freeze sway at high stiffness & zero gravity
        settings.stiffness = 4.0;
        settings.gravityPower = 0.0;
        settings.dragForce = 1.0;
        settings.hitRadius = orig.hitRadius;
        continue;
      }

      const catOverride = effCat ? presetOverrides?.[effCat] : null;
      const catDefault = effCat ? (defaultPresets?.[effCat] || DEFAULT_SPRINGBONE_PRESETS[effCat]) : null;

      for (const pk of SPRINGBONE_BOUNDED_PARAMS) {
        if (catOverride && catOverride[pk] !== undefined && Number.isFinite(Number(catOverride[pk]))) {
          const targetVal = Number(catOverride[pk]);
          const baseDefault = Number(catDefault?.[pk]);
          const origVal = Number(orig[pk]);
          let nextVal = targetVal;
          // Preserve per-joint taper ratio when both baseDefault and origVal are positive
          if (Number.isFinite(baseDefault) && baseDefault > 1e-4 && origVal > 1e-4) {
            const ratio = origVal / baseDefault;
            // Clamp ratio reasonably so extreme original values don't blow out slider feel
            const boundedRatio = Math.max(0.35, Math.min(2.0, ratio));
            nextVal = targetVal * boundedRatio;
          }
          settings[pk] = clampParam(pk, nextVal, bounds);
        } else {
          settings[pk] = orig[pk];
        }
      }
    }
  }

  /**
   * Sync all chain spheres/segments and collider wireframes to current world transforms.
   * Called every frame (both playing and paused) so overlays follow live poses & sway.
   */
  updateTransforms() {
    if (!this.showChains && !this.showColliders) return;

    this.rootGroup.updateWorldMatrix(true, false);
    _matInvRoot.copy(this.rootGroup.matrixWorld).invert();

    if (this.showChains) {
      for (const cv of this.chainVisuals) {
        const objs = cv.objects;
        for (let i = 0; i < objs.length; i++) {
          getObjectWorldPosition(objs[i], _posA).applyMatrix4(_matInvRoot);
          cv.spheres[i].position.copy(_posA);
          if (cv.halos[i]) {
            cv.halos[i].position.copy(_posA);
          }

          if (i < objs.length - 1) {
            getObjectWorldPosition(objs[i + 1], _posB).applyMatrix4(_matInvRoot);
            _dir.subVectors(_posB, _posA);
            const len = _dir.length();
            const seg = cv.segments[i];
            if (len > 1e-4) {
              seg.visible = true;
              _mid.addVectors(_posA, _posB).multiplyScalar(0.5);
              seg.position.copy(_mid);
              _quat.setFromUnitVectors(UP_AXIS, _dir.normalize());
              seg.quaternion.copy(_quat);
              const r = seg.userData.segmentRadius || 0.0055;
              seg.scale.set(r, len, r);
            } else {
              seg.visible = false;
            }
          }
        }
      }
    }

    if (this.showColliders) {
      for (const colVis of this.colliderVisuals) {
        colVis.collider.updateWorldMatrix(true, false);
        _matLocal.multiplyMatrices(_matInvRoot, colVis.collider.matrixWorld);
        _matLocal.decompose(_posA, _quat, _scale);
        colVis.holder.position.copy(_posA);
        colVis.holder.quaternion.copy(_quat);
        colVis.holder.scale.copy(_scale);
      }
    }
  }

  /**
   * Raycast against visible chain overlay spheres & segments.
   */
  pick(raycaster) {
    if (!this.showChains || this.pickMeshes.length === 0) return null;
    this.updateTransforms();
    this.overlayRoot.updateMatrixWorld(true);
    const hits = raycaster.intersectObjects(this.pickMeshes, false);
    if (!hits || hits.length === 0) return null;
    const hit = hits[0];
    const ud = hit.object?.userData;
    if (!ud?.isSpringBonePickTarget) return null;
    return {
      rootBoneName: ud.rootBoneName,
      chainId: ud.chainId,
      jointIndex: ud.jointIndex,
      distance: hit.distance,
    };
  }

  dispose() {
    // Restore original joint settings before cleanup
    for (const [joint, orig] of this.origJointSettings.entries()) {
      if (!joint?.settings) continue;
      joint.settings.stiffness = orig.stiffness;
      joint.settings.gravityPower = orig.gravityPower;
      joint.settings.dragForce = orig.dragForce;
      joint.settings.hitRadius = orig.hitRadius;
    }
    this.origJointSettings.clear();
    this.jointByBone.clear();
    this.bonesByName.clear();
    this._clearChainVisuals();
    this._clearColliderVisuals();
    if (this.overlayRoot.parent) {
      this.overlayRoot.parent.remove(this.overlayRoot);
    }
  }
}