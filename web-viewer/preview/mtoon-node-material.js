/**
 * Himorogi Web Viewer (preview) — MToonNodeMaterial with two gaps closed (three r186, three-vrm 3.7.0).
 *
 * - VRMExpressionMaterialColorBind and VRMExpressionTextureTransformBind of three-vrm only look for
 *   `isMToonMaterial`, so expressions that change a colour or move a texture were ignored. The node
 *   material has the same property names.
 * - NodeMaterial.copy() of three skips `alphaTest`, an accessor of Material. GLTFLoader and three-vrm
 *   clone materials (vertex colours, outlines), and the clones lost the cutoff of alphaMode MASK.
 *
 * Remove this class once both are handled upstream.
 */

import { MToonNodeMaterial } from '@pixiv/three-vrm/nodes';

export class PreviewMToonNodeMaterial extends MToonNodeMaterial {
  get isMToonMaterial() {
    return true;
  }

  copy(source) {
    super.copy(source);
    this.alphaTest = source.alphaTest;
    return this;
  }
}
