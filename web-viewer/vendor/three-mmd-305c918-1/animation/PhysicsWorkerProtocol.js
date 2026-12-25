// Frame layout per model: mesh world matrix (16), local bones (7 each),
// preceding displayed post-phase body transforms (7 each; NaN means absent).
export const inputLength = (model) => 16 + model.bones.length * 7 + model.bodies.length * 7;
export const outputLength = (model) => model.bodies.length * 7;
export function selectPhysicsTransport() {
    if (globalThis.crossOriginIsolated === true && typeof SharedArrayBuffer !== 'undefined' && typeof Atomics !== 'undefined') {
        try {
            Atomics.load(new Int32Array(new SharedArrayBuffer(4)), 0);
            return 'shared';
        }
        catch { /* use transfers */ }
    }
    return 'transferable';
}
