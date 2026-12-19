// Expose three.js r187 as window.THREE BEFORE the vendored 3d-force-graph
// bundle loads. The bundle picks window.THREE over its internal copy at
// startup (window.THREE ? window.THREE : {...}), so graph nodes, the
// renderer and the label sprites (THREE.Sprite / SpriteMaterial /
// CanvasTexture) all share ONE three.js instance. Loaded as a module
// script ahead of the bundle in index.html and graph.html — module scripts
// and deferred classic scripts execute in document order after parsing,
// so window.THREE is set before the bundle reads it. three.module.js pulls
// in ./three.core.js from the same /vendor/ directory.
import * as THREE from './three.module.js';
window.THREE = THREE;