import * as TSL from 'three/tsl';
import { Fn, If, OnObjectUpdate, acos, attribute, float, int, ivec2, mat4, materialReference, mix, morphReference, normalLocal, positionLocal, reference, referenceBuffer, sin, subBuild, tangentLocal, texture, textureSize, vec4 } from 'three/tsl';
// See docs/sdef.md for input spaces, the reference formula and r186 integration.
const rotationQuaternion = Fn(([matrix]) => {
    // Normalize columns: SDEF interpolates rotations, not bone scale.
    const x = matrix.element(0).xyz.normalize();
    const y = matrix.element(1).xyz.normalize();
    const z = matrix.element(2).xyz.normalize();
    const trace = x.x.add(y.y).add(z.z);
    const q = vec4().toVar();
    If(trace.greaterThan(0), () => {
        const s = trace.add(1).sqrt().mul(2);
        q.assign(vec4(y.z.sub(z.y).div(s), z.x.sub(x.z).div(s), x.y.sub(y.x).div(s), s.mul(0.25)));
    }).ElseIf(x.x.greaterThan(y.y).and(x.x.greaterThan(z.z)), () => {
        const s = float(1).add(x.x).sub(y.y).sub(z.z).max(0).sqrt().mul(2);
        q.assign(vec4(s.mul(0.25), x.y.add(y.x).div(s), x.z.add(z.x).div(s), y.z.sub(z.y).div(s)));
    }).ElseIf(y.y.greaterThan(z.z), () => {
        const s = float(1).add(y.y).sub(x.x).sub(z.z).max(0).sqrt().mul(2);
        q.assign(vec4(x.y.add(y.x).div(s), s.mul(0.25), y.z.add(z.y).div(s), z.x.sub(x.z).div(s)));
    }).Else(() => {
        const s = float(1).add(z.z).sub(x.x).sub(y.y).max(0).sqrt().mul(2);
        q.assign(vec4(x.z.add(z.x).div(s), y.z.add(z.y).div(s), s.mul(0.25), x.y.sub(y.x).div(s)));
    });
    return q.normalize();
});
const slerp = Fn(([a, b, weight]) => {
    const cosine = a.dot(b);
    const end = cosine.lessThan(0).select(b.negate(), b);
    const dot = cosine.abs().clamp(0, 1);
    const q = vec4().toVar();
    If(dot.greaterThan(0.9995), () => {
        q.assign(mix(a, end, weight).normalize());
    }).Else(() => {
        const angle = acos(dot);
        q.assign(a.mul(sin(float(1).sub(weight).mul(angle))).add(end.mul(sin(weight.mul(angle)))).div(sin(angle)));
    });
    return q;
});
const rotate = Fn(([q, v]) => {
    return v.add(q.xyz.cross(q.xyz.cross(v).add(v.mul(q.w))).mul(2));
});
const skeletonUpdateFrames = new WeakMap();
/** Ensure skeleton.update() runs once per frame BEFORE any bone-matrix read. */
export function ensureSkeletonUpdate() {
    OnObjectUpdate((frame) => {
        const skeleton = frame.object.skeleton;
        const frameId = frame.frameId;
        if (frameId === undefined || skeletonUpdateFrames.get(skeleton) !== frameId) {
            if (frameId !== undefined)
                skeletonUpdateFrames.set(skeleton, frameId);
            skeleton.update();
        }
    });
}
// Share one r186 bone-matrix accessor across both SDEF and BDEF branches.
// Prefer Three's own getBoneMatricesNode when exported; otherwise match r186's
// uniform-buffer / bone-texture selection without duplicating buffers.
export function resolveBoneMatrices(builder, mesh, onBuildInfo) {
    const boneCount = mesh.skeleton.bones.length;
    const bytesNeeded = boneCount * 64;
    const uniformBufferLimit = builder.getUniformBufferLimit();
    const hadBoneTextureBeforeBuild = mesh.skeleton.boneTexture !== null;
    const tsl = TSL;
    if (typeof tsl.getBoneMatricesNode === 'function') {
        const nativeMatrices = tsl.getBoneMatricesNode(builder, mesh.skeleton);
        if (nativeMatrices && typeof nativeMatrices.element === 'function') {
            onBuildInfo?.({ boneCount, bytesNeeded, uniformBufferLimit, path: 'three-native', hadBoneTextureBeforeBuild });
            return nativeMatrices;
        }
    }
    if (!hadBoneTextureBeforeBuild && bytesNeeded <= uniformBufferLimit) {
        onBuildInfo?.({ boneCount, bytesNeeded, uniformBufferLimit, path: 'uniform-buffer', hadBoneTextureBeforeBuild });
        return referenceBuffer('skeleton.boneMatrices', 'mat4', boneCount, undefined);
    }
    if (mesh.skeleton.boneTexture === null) {
        mesh.skeleton.computeBoneTexture();
        mesh.skeleton.update();
    }
    const bones = texture(mesh.skeleton.boneTexture);
    OnObjectUpdate(({ object }) => {
        const skeleton = object.skeleton;
        if (skeleton.boneTexture === null) {
            skeleton.computeBoneTexture();
            skeleton.update();
        }
        bones.value = skeleton.boneTexture;
    });
    onBuildInfo?.({ boneCount, bytesNeeded, uniformBufferLimit, path: 'bone-texture', hadBoneTextureBeforeBuild });
    if (typeof tsl.getBoneTextureMatrices === 'function') {
        const accessor = tsl.getBoneTextureMatrices(bones);
        if (accessor && typeof accessor.element === 'function')
            return accessor;
    }
    return { element: index => {
            const size = int(textureSize(bones).x);
            const j = int(index).mul(4);
            const y = j.div(size);
            const x = j.sub(y.mul(size));
            return mat4(bones.load(ivec2(x, y)), bones.load(ivec2(x.add(1), y)), bones.load(ivec2(x.add(2), y)), bones.load(ivec2(x.add(3), y)));
        } };
}
const mmdSkinning = Fn((builder) => {
    const mesh = builder.object;
    ensureSkeletonUpdate();
    const matrices = resolveBoneMatrices(builder, mesh);
    const index = attribute('skinIndex', 'uvec4');
    const weight = attribute('skinWeight', 'vec4');
    const bind = reference('bindMatrix', 'mat4', undefined);
    const inverse = reference('bindMatrixInverse', 'mat4', undefined);
    If(attribute('mmdSkinningType', 'float').equal(3), () => {
        // Work in the mesh's own space. The bone matrices also carry the scale of the mesh's
        // parents, which rotationQuaternion() drops: a scaled parent would tear the mesh apart.
        const m0 = inverse.mul(matrices.element(index.x)).mul(bind).toVar();
        const m1 = inverse.mul(matrices.element(index.y)).mul(bind).toVar();
        const c = attribute('mmdSdefC', 'vec3').toVar();
        const r0 = attribute('mmdSdefR0', 'vec3');
        const r1 = attribute('mmdSdefR1', 'vec3');
        const rw = r0.mul(weight.x).add(r1.mul(weight.y)).toVar();
        const cr0 = c.add(r0.sub(rw).mul(0.5));
        const cr1 = c.add(r1.sub(rw).mul(0.5));
        const q = slerp(rotationQuaternion(m0), rotationQuaternion(m1), weight.y).toVar();
        const offset = m0.mul(vec4(cr0, 1)).xyz.mul(weight.x).add(m1.mul(vec4(cr1, 1)).xyz.mul(weight.y));
        positionLocal.assign(rotate(q, positionLocal.sub(c)).add(offset));
        if (builder.geometry.hasAttribute('normal')) {
            normalLocal.assign(rotate(q, normalLocal));
            if (builder.geometry.hasAttribute('tangent'))
                tangentLocal.assign(rotate(q, tangentLocal));
        }
    }).Else(() => {
        const b0 = matrices.element(index.x);
        const b1 = matrices.element(index.y);
        const b2 = matrices.element(index.z);
        const b3 = matrices.element(index.w);
        const skinVertex = bind.mul(vec4(positionLocal, 1)).toVar();
        const skinned = b0.mul(skinVertex).mul(weight.x)
            .add(b1.mul(skinVertex).mul(weight.y))
            .add(b2.mul(skinVertex).mul(weight.z))
            .add(b3.mul(skinVertex).mul(weight.w));
        positionLocal.assign(inverse.mul(skinned).xyz);
        if (builder.geometry.hasAttribute('normal')) {
            const skinNormal = bind.mul(vec4(normalLocal, 0)).toVar();
            const skinnedNormal = b0.mul(skinNormal).mul(weight.x)
                .add(b1.mul(skinNormal).mul(weight.y))
                .add(b2.mul(skinNormal).mul(weight.z))
                .add(b3.mul(skinNormal).mul(weight.w));
            normalLocal.assign(inverse.mul(skinnedNormal).xyz);
            if (builder.geometry.hasAttribute('tangent')) {
                const skinTangent = bind.mul(vec4(tangentLocal, 0)).toVar();
                const skinnedTangent = b0.mul(skinTangent).mul(weight.x)
                    .add(b1.mul(skinTangent).mul(weight.y))
                    .add(b2.mul(skinTangent).mul(weight.z))
                    .add(b3.mul(skinTangent).mul(weight.w));
                tangentLocal.assign(inverse.mul(skinnedTangent).xyz);
            }
        }
    });
}, 'void');
export function hasSdef(builder) {
    return builder.object.isSkinnedMesh === true && builder.geometry.hasAttribute('mmdSdefC');
}
/** r186's morph → skin → displacement → position-node order for SDEF meshes. */
export function setupMMDPosition(material, builder) {
    const { geometry } = builder;
    const mesh = builder.object;
    if (geometry.morphAttributes.position || geometry.morphAttributes.normal || geometry.morphAttributes.color)
        morphReference(mesh);
    mmdSkinning();
    if (material.displacementMap) {
        const map = materialReference('displacementMap', 'texture');
        const scale = materialReference('displacementScale', 'float');
        const bias = materialReference('displacementBias', 'float');
        positionLocal.addAssign(normalLocal.normalize().mul(map.x.mul(scale).add(bias)));
    }
    if (material.positionNode !== null)
        positionLocal.assign(subBuild(material.positionNode, 'POSITION', 'vec3'));
    return positionLocal;
}
/** Scope r186's shadow override setup to this draw, without patching Three. */
export function enableSdefShadows(mesh) {
    let restore;
    mesh.onBeforeShadow = (_renderer, _object, _camera, _shadowCamera, _geometry, shadowMaterial) => {
        const material = shadowMaterial;
        const original = material.setupPosition;
        material.setupPosition = function (builder) {
            return hasSdef(builder) ? setupMMDPosition(this, builder) : original.call(this, builder);
        };
        restore = () => { material.setupPosition = original; };
    };
    mesh.onAfterShadow = () => { restore?.(); restore = undefined; };
}
