import { attribute, Fn, vec4 } from 'three/tsl';
/** Morphed PMX additional UV1–4, as vec4; undeclared channels return vec4(0). */
export function mmdAdditionalUV(channel) {
    const name = `mmdAdditionalUV${channel}`;
    return Fn((_inputs, builder) => builder.geometry.hasAttribute(name)
        ? attribute(name, 'vec4') : vec4(0))();
}
