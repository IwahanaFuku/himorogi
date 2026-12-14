import * as THREE from 'three';
import { WebGPURenderer } from 'three/webgpu';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { VRM_PRESETS, VrmViewerSession } from './vrm-viewer.js';
import { PMX_PRESET, MmdViewerSession } from './mmd-viewer.js';

const CATEGORY_COLORS = {
  hair: '#60a5fa',
  skirt: '#f472b6',
  cape_coat: '#a78bfa',
  ribbon_tie: '#fb7185',
  ear_tail: '#fbbf24',
  sleeve: '#34d399',
  accessory: '#38bdf8',
};

const CATEGORY_LABELS_JA = {
  hair: '髪 (hair)',
  skirt: 'スカート (skirt)',
  cape_coat: 'マント/コート (cape_coat)',
  ribbon_tie: 'リボン/紐 (ribbon_tie)',
  ear_tail: '耳/尻尾 (ear_tail)',
  sleeve: '袖 (sleeve)',
  accessory: '装飾 (accessory)',
};

const el = {
  badgeThree: document.getElementById('badge-three'),
  badgeRenderer: document.getElementById('badge-renderer'),
  badgeStartup: document.getElementById('badge-startup'),
  badgeLoadSize: document.getElementById('badge-loadsize'),
  btnToggleForceWebGL: document.getElementById('btn-toggle-webgl'),
  canvasHost: document.getElementById('canvas-host'),
  viewportOverlay: document.getElementById('viewport-overlay'),

  btnLoadVrm1: document.getElementById('btn-load-vrm1'),
  btnLoadVrm0: document.getElementById('btn-load-vrm0'),
  inputVrmFile: document.getElementById('input-vrm-file'),
  chkSway: document.getElementById('chk-sway'),
  btnImpulse: document.getElementById('btn-impulse'),
  btnResetCam: document.getElementById('btn-reset-cam'),
  vrmStatus: document.getElementById('vrm-status'),

  btnRunSamplePy: document.getElementById('btn-run-sample-py'),
  inputGltfFile: document.getElementById('input-gltf-file'),
  pyStatus: document.getElementById('py-status'),
  pyResultWrap: document.getElementById('py-result-wrap'),

  btnLoadPmxSample: document.getElementById('btn-load-pmx-sample'),
  inputPmxDir: document.getElementById('input-pmx-dir'),
  pmxStatus: document.getElementById('pmx-status'),
};

const pageParams = new URLSearchParams(window.location.search);
const forceWebGL = pageParams.get('forceWebGL') === '1';

let renderer = null;
let scene = null;
let camera = null;
let controls = null;
let activeSession = null;
let activeInfo = null;
let loadToken = 0;

let worker = null;
let workerReqId = 0;
const workerPending = new Map();

function setBadge(node, text, level = '') {
  node.textContent = text;
  node.className = level ? `badge ${level}` : 'badge';
}

function setStatus(node, text, level = '') {
  node.textContent = text;
  node.className = level ? `status-line ${level}` : 'status-line';
}

function formatKB(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 KB';
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  return `${(bytes / 1024).toFixed(1)} KB`;
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function updateInitialLoadTelemetry(startupMs) {
  const resources = performance.getEntriesByType('resource');
  let transferBytes = 0;
  let encodedBytes = 0;
  let count = 0;
  for (const r of resources) {
    if (r.transferSize > 0) transferBytes += r.transferSize;
    if (r.encodedBodySize > 0) encodedBytes += r.encodedBodySize;
    count += 1;
  }
  const reported = transferBytes > 0 ? transferBytes : encodedBytes;
  setBadge(el.badgeStartup, `startup: ${Math.round(startupMs)} ms`, 'ok');
  setBadge(
    el.badgeLoadSize,
    reported > 0
      ? `initial load: ${formatKB(reported)} (${count} req)`
      : `initial load: ${count} req (cross-origin timing)`,
    ''
  );
}

function frameCameraToBounds(bounds) {
  if (!bounds || !bounds.size) {
    resetDefaultCamera();
    return;
  }
  const height = Math.max(bounds.size.y, 0.4);
  const centerY = bounds.center.y;
  const dist = Math.max(height * 1.85, 1.8);
  controls.target.set(bounds.center.x, centerY, bounds.center.z);
  camera.position.set(bounds.center.x, centerY + height * 0.08, bounds.center.z + dist);
  camera.near = Math.max(0.05, dist / 200);
  camera.far = Math.max(50, dist * 40);
  camera.updateProjectionMatrix();
  controls.update();
}

function resetDefaultCamera() {
  controls.target.set(0, 1.0, 0);
  camera.position.set(0, 1.25, 2.8);
  camera.near = 0.05;
  camera.far = 100;
  camera.updateProjectionMatrix();
  controls.update();
}

function clearActiveSession() {
  if (activeSession) {
    scene.remove(activeSession.rootGroup);
    activeSession.dispose();
    activeSession = null;
    activeInfo = null;
  }
}

function updateOverlay() {
  if (!activeInfo) {
    el.viewportOverlay.innerHTML =
      '<div><strong>3D ビューポート待機中</strong></div>' +
      '<div class="mono">右パネルから VRM 1.0 / VRM 0.x / PMX を選択してください</div>';
    return;
  }
  if (activeInfo.kind === 'vrm' && activeSession instanceof VrmViewerSession) {
    const maxDeg = activeSession.lastMaxSpringDeg.toFixed(2);
    const avgDeg = activeSession.lastAvgSpringDeg.toFixed(2);
    el.viewportOverlay.innerHTML =
      `<div><strong>VRM ${escapeHtml(activeInfo.metaVersion)}</strong>: ${escapeHtml(activeInfo.modelName)}</div>` +
      `<div class="mono">SpringBone joints=${activeInfo.jointCount} colliders=${activeInfo.colliderCount}` +
      ` | sway=${activeSession.swayEnabled ? 'ON' : 'OFF'} (max ${maxDeg}°, avg ${avgDeg}°)` +
      ` | MToonNode=${activeInfo.mtoonNodeCount}/${activeInfo.totalMaterials}` +
      ` | rotateVRM0=${activeInfo.rotatedVrm0 ? 'yes' : 'no'}</div>`;
    return;
  }
  if (activeInfo.kind === 'pmx') {
    el.viewportOverlay.innerHTML =
      `<div><strong>PMX (three-mmd)</strong>: ${escapeHtml(activeInfo.label)}</div>` +
      `<div class="mono">physics=${activeInfo.physics}` +
      ` | vertices=${activeInfo.vertexCount} bones=${activeInfo.boneCount}` +
      ` | materials=${activeInfo.materialCount} (${escapeHtml(activeInfo.materialTypes.join(', '))})` +
      ` | sharedThree=${activeInfo.sharedThreeOk ? 'OK' : 'NG'}</div>`;
  }
}

async function initSceneAndRenderer() {
  const t0 = performance.now();

  setBadge(
    el.badgeThree,
    `three r${THREE.REVISION}`,
    String(THREE.REVISION) === '186' ? 'ok' : 'warn'
  );

  el.btnToggleForceWebGL.textContent = forceWebGL
    ? 'WebGPU 優先へ切替'
    : 'WebGL2 強制で再読込';
  el.btnToggleForceWebGL.addEventListener('click', () => {
    const next = new URL(window.location.href);
    if (forceWebGL) {
      next.searchParams.delete('forceWebGL');
    } else {
      next.searchParams.set('forceWebGL', '1');
    }
    window.location.href = next.toString();
  });

  scene = new THREE.Scene();
  scene.background = new THREE.Color(0x131722);

  const width = Math.max(el.canvasHost.clientWidth, 320);
  const height = Math.max(el.canvasHost.clientHeight, 320);
  camera = new THREE.PerspectiveCamera(32, width / height, 0.05, 100);
  camera.position.set(0, 1.25, 2.8);

  renderer = new WebGPURenderer({ antialias: true, forceWebGL });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setSize(width, height, false);
  el.canvasHost.appendChild(renderer.domElement);

  await renderer.init();

  const backend = renderer.backend;
  const backendLabel = backend?.isWebGPUBackend
    ? 'WebGPURenderer (WebGPU)'
    : backend?.isWebGLBackend
      ? 'WebGPURenderer (WebGL2 fallback)'
      : 'WebGPURenderer (unknown backend)';
  setBadge(el.badgeRenderer, backendLabel, 'ok');

  controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;
  controls.target.set(0, 1.0, 0);
  controls.update();

  // Studio lighting (compatible with both MToonNodeMaterial & MMDToonMaterial)
  const keyLight = new THREE.DirectionalLight(0xffffff, 2.2);
  keyLight.position.set(1.5, 2.2, 2.0);
  scene.add(keyLight);

  const fillLight = new THREE.DirectionalLight(0xdce8ff, 0.7);
  fillLight.position.set(-2.0, 1.2, -1.5);
  scene.add(fillLight);

  const hemiLight = new THREE.HemisphereLight(0xf2f6ff, 0x262c3a, 0.85);
  scene.add(hemiLight);

  const grid = new THREE.GridHelper(6, 12, 0x3b455e, 0x232a3b);
  scene.add(grid);

  const axes = new THREE.AxesHelper(0.35);
  axes.position.set(-1.2, 0.002, -1.2);
  scene.add(axes);

  const ro = new ResizeObserver(() => {
    const w = Math.max(el.canvasHost.clientWidth, 1);
    const h = Math.max(el.canvasHost.clientHeight, 1);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    renderer.setSize(w, h, false);
  });
  ro.observe(el.canvasHost);

  let lastFrameMs = performance.now();
  let lastOverlayUpdateMs = 0;

  renderer.setAnimationLoop(() => {
    const now = performance.now();
    const dt = (now - lastFrameMs) / 1000;
    lastFrameMs = now;

    if (activeSession) {
      activeSession.update(dt);
    }
    controls.update();
    renderer.render(scene, camera);

    if (now - lastOverlayUpdateMs > 120) {
      lastOverlayUpdateMs = now;
      updateOverlay();
    }
  });

  updateOverlay();
  updateInitialLoadTelemetry(performance.now() - t0);
}

// ============================================================================
// Proof 1: three-vrm (VRM 1.0 & VRM 0.x + SpringBone sway)
// ============================================================================
async function loadVrmSpecimen(loaderFn, label) {
  const token = ++loadToken;
  setStatus(el.vrmStatus, `読込中: ${label} ...`, 'warn');

  const session = new VrmViewerSession();
  session.setSwayEnabled(el.chkSway.checked);

  try {
    const info = await loaderFn(session, (pct, loaded, total) => {
      if (token !== loadToken) return;
      setStatus(
        el.vrmStatus,
        `読込中: ${label} (${pct.toFixed(0)}%, ${formatKB(loaded)} / ${formatKB(total)})`,
        'warn'
      );
    });

    if (token !== loadToken) {
      session.dispose();
      return;
    }

    clearActiveSession();
    activeSession = session;
    activeInfo = info;
    scene.add(session.rootGroup);
    frameCameraToBounds(info.bounds);
    updateOverlay();

    setStatus(
      el.vrmStatus,
      `OK: ${info.modelName} [VRM ${info.metaVersion}]` +
        `\n- SpringBone joints=${info.jointCount}, colliders=${info.colliderCount}` +
        `\n- MToonNodeMaterial=${info.mtoonNodeCount}/${info.totalMaterials}, rotateVRM0=${info.rotatedVrm0}` +
        `\n- sharedThree(r${THREE.REVISION})=${info.sharedThreeOk ? 'OK' : 'MISMATCH'}, load=${info.loadMs} ms`,
      'ok'
    );
  } catch (err) {
    session.dispose();
    if (token !== loadToken) return;
    console.error('[three-vrm]', err);
    setStatus(
      el.vrmStatus,
      `エラー (${label}): ${err instanceof Error ? err.message : String(err)}`,
      'err'
    );
  }
}

// ============================================================================
// Proof 2: Pyodide Worker + Himorogi convert_springbone
// ============================================================================
function ensureWorker() {
  if (worker) return worker;
  worker = new Worker(new URL('./pyodide-worker.js', import.meta.url), {
    type: 'module',
  });
  worker.addEventListener('message', (event) => {
    const msg = event.data || {};
    if (msg.type === 'status') {
      setStatus(el.pyStatus, `[Worker:${msg.phase}] ${msg.message}`, 'warn');
      return;
    }
    const pending = workerPending.get(msg.id);
    if (!pending) return;
    workerPending.delete(msg.id);
    if (msg.type === 'error') {
      pending.reject(new Error(msg.error || 'Worker error'));
    } else {
      pending.resolve(msg);
    }
  });
  worker.addEventListener('error', (err) => {
    const message = err.message || 'Worker runtime error';
    setStatus(el.pyStatus, `Worker エラー: ${message}`, 'err');
    for (const [, p] of workerPending) {
      p.reject(new Error(message));
    }
    workerPending.clear();
  });
  return worker;
}

function classifyBytesInWorker(bytes, name) {
  const w = ensureWorker();
  const id = ++workerReqId;
  // Clone into a fresh transferable buffer so caller retains nothing detached
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  return new Promise((resolve, reject) => {
    workerPending.set(id, { resolve, reject });
    w.postMessage({ id, type: 'classify', name, bytes: copy }, [copy.buffer]);
  });
}

function renderSpringboneResult(res) {
  const report = JSON.parse(res.reportJson);
  const summary = report.summary || {};
  const byCategory = summary.generated_by_category || {};
  const generated = report.generated_springs || [];
  const excludedByReason = summary.excluded_by_reason || {};
  const warnings = report.warnings || [];

  const catKeys = Object.keys(byCategory);
  const chipsHtml = catKeys.length > 0
    ? catKeys
        .map((cat) => {
          const color = CATEGORY_COLORS[cat] || '#94a3b8';
          const label = CATEGORY_LABELS_JA[cat] || cat;
          const jointsInCat = generated
            .filter((g) => g.category === cat)
            .reduce((acc, g) => acc + (g.joint_count || 0), 0);
          return (
            `<span class="cat-chip">` +
            `<span class="cat-dot" style="background:${color}"></span>` +
            `<strong>${escapeHtml(label)}</strong>: ${byCategory[cat]} chains (${jointsInCat} joints)` +
            `</span>`
          );
        })
        .join('')
    : '<span class="cat-chip">生成された SpringBone チェーンはありません</span>';

  const rowsHtml = generated
    .map((item) => {
      const color = CATEGORY_COLORS[item.category] || '#94a3b8';
      const firstJoint = (item.joints_generated && item.joints_generated[0]) || {};
      const fmt = (v) => (typeof v === 'number' ? v.toFixed(3) : '-');
      return (
        `<tr>` +
        `<td>${escapeHtml(item.name)}</td>` +
        `<td><span class="cat-dot" style="display:inline-block;margin-right:4px;background:${color}"></span>${escapeHtml(item.category)}</td>` +
        `<td>${escapeHtml(item.anchor_humanoid_bone || '-')}</td>` +
        `<td>${escapeHtml(item.length_tier || '-')} (${typeof item.chain_length_m === 'number' ? item.chain_length_m.toFixed(2) : '-'}m)</td>` +
        `<td class="num">${item.joint_count}</td>` +
        `<td class="num">${fmt(firstJoint.stiffness)}</td>` +
        `<td class="num">${fmt(firstJoint.gravityPower)}</td>` +
        `<td class="num">${fmt(firstJoint.dragForce)}</td>` +
        `<td class="num">${fmt(firstJoint.hitRadius)}</td>` +
        `</tr>`
      );
    })
    .join('');

  const excludedSummary = Object.entries(excludedByReason)
    .map(([reason, count]) => `${reason}: ${count}`)
    .join(', ');

  const warnHtml = warnings.length > 0
    ? `<div class="status-line warn">Warnings (${warnings.length}):\n- ${warnings.map(escapeHtml).join('\n- ')}</div>`
    : '';

  el.pyResultWrap.innerHTML =
    `<div class="category-chips">${chipsHtml}</div>` +
    `<div class="result-table-wrap">` +
    `<table class="result-table">` +
    `<thead><tr>` +
    `<th>Spring</th><th>Category</th><th>Anchor</th><th>Tier / Len</th>` +
    `<th>Joints</th><th>Stiff</th><th>Grav</th><th>Drag</th><th>Radius</th>` +
    `</tr></thead>` +
    `<tbody>${rowsHtml}</tbody>` +
    `</table>` +
    `</div>` +
    `<div class="status-line">` +
    `Excluded chains: ${summary.excluded_chains_count ?? 0}${excludedSummary ? ` (${escapeHtml(excludedSummary)})` : ''}\n` +
    `Virtual FS round-trip: input ${formatKB(res.inputByteLength)} -> output ${formatKB(res.outputByteLength)}` +
    `</div>` +
    warnHtml +
    `<details>` +
    `<summary>詳細テキストレポートを表示 (format_springbone_report_text)</summary>` +
    `<pre class="report-pre">${escapeHtml(res.textSummary)}</pre>` +
    `</details>`;
}

async function runPyodideOnBytes(bytes, name) {
  el.btnRunSamplePy.disabled = true;
  try {
    setStatus(el.pyStatus, `Worker へ ${formatKB(bytes.byteLength)} を転送中 (${name})...`, 'warn');
    const res = await classifyBytesInWorker(bytes, name);
    const b = res.bootStats;
    const bootLine = res.cachedBoot
      ? `Pyodide ${b.pyodideVersion} (Python ${b.pythonVersion}, Worker 常駐済み)`
      : `Pyodide ${b.pyodideVersion} (Python ${b.pythonVersion}, 初回起動 ${b.totalInitMs} ms [boot ${b.pyodideBootMs} + core ${b.moduleMountMs}])`;
    setStatus(
      el.pyStatus,
      `OK: ${bootLine}\n- 実行時間: ${res.execMs} ms (合計 ${res.totalMs} ms)\n- 仮想FS受渡: ${res.inputByteLength} B -> ${res.outputByteLength} B`,
      'ok'
    );
    renderSpringboneResult(res);
  } catch (err) {
    console.error('[pyodide-worker]', err);
    setStatus(
      el.pyStatus,
      `Pyodide 実行エラー: ${err instanceof Error ? err.message : String(err)}`,
      'err'
    );
  } finally {
    el.btnRunSamplePy.disabled = false;
  }
}

// ============================================================================
// Proof 3: @takahirox/three-mmd (isolated, physics OFF, shared three r186)
// ============================================================================
async function loadPmxSpecimen(loaderFn, label) {
  const token = ++loadToken;
  setStatus(el.pmxStatus, `読込中 (物理OFF): ${label} ...`, 'warn');

  const session = new MmdViewerSession();
  try {
    const info = await loaderFn(session, (pct, loaded, total) => {
      if (token !== loadToken) return;
      setStatus(
        el.pmxStatus,
        `読込中: ${label} (${pct.toFixed(0)}%, ${formatKB(loaded)} / ${formatKB(total)})`,
        'warn'
      );
    });

    if (token !== loadToken) {
      session.dispose();
      return;
    }

    clearActiveSession();
    activeSession = session;
    activeInfo = info;
    scene.add(session.rootGroup);
    frameCameraToBounds(info.bounds);
    updateOverlay();

    setStatus(
      el.pmxStatus,
      `OK: ${info.label} [physics=${info.physics}]` +
        `\n- vertices=${info.vertexCount}, bones=${info.boneCount}, materials=${info.materialCount} (${info.materialTypes.join(', ')})` +
        `\n- sharedThree(r${THREE.REVISION})=${info.sharedThreeOk ? 'OK' : 'MISMATCH'}, load=${info.loadMs} ms`,
      'ok'
    );
  } catch (err) {
    session.dispose();
    if (token !== loadToken) return;
    console.error('[three-mmd isolated]', err);
    setStatus(
      el.pmxStatus,
      `[隔離エラー] three-mmd 表示に失敗しました（VRM / Pyodide には影響なし）:\n${err instanceof Error ? err.message : String(err)}`,
      'err'
    );
  }
}

// ============================================================================
// Wire UI events & boot
// ============================================================================
function wireEvents() {
  el.btnLoadVrm1.addEventListener('click', () => {
    loadVrmSpecimen(
      (s, cb) => s.loadFromUrl(VRM_PRESETS.vrm1.url, VRM_PRESETS.vrm1.label, cb),
      VRM_PRESETS.vrm1.label
    );
  });

  el.btnLoadVrm0.addEventListener('click', () => {
    loadVrmSpecimen(
      (s, cb) => s.loadFromUrl(VRM_PRESETS.vrm0.url, VRM_PRESETS.vrm0.label, cb),
      VRM_PRESETS.vrm0.label
    );
  });

  el.inputVrmFile.addEventListener('change', (evt) => {
    const file = evt.target.files?.[0];
    if (!file) return;
    loadVrmSpecimen((s, cb) => s.loadFromFile(file, cb), file.name);
    evt.target.value = '';
  });

  el.chkSway.addEventListener('change', () => {
    if (activeSession instanceof VrmViewerSession) {
      activeSession.setSwayEnabled(el.chkSway.checked);
    }
  });

  el.btnImpulse.addEventListener('click', () => {
    if (activeSession instanceof VrmViewerSession) {
      activeSession.triggerImpulse();
    }
  });

  el.btnResetCam.addEventListener('click', () => {
    if (activeInfo?.bounds) {
      frameCameraToBounds(activeInfo.bounds);
    } else {
      resetDefaultCamera();
    }
  });

  el.btnRunSamplePy.addEventListener('click', async () => {
    try {
      const resp = await fetch('./samples/sample_avatar.gltf.json');
      if (!resp.ok) throw new Error(`HTTP ${resp.status} while fetching sample_avatar.gltf.json`);
      const bytes = new Uint8Array(await resp.arrayBuffer());
      await runPyodideOnBytes(bytes, 'sample_avatar.gltf.json');
    } catch (err) {
      setStatus(
        el.pyStatus,
        `サンプル JSON 取得失敗: ${err instanceof Error ? err.message : String(err)}`,
        'err'
      );
    }
  });

  el.inputGltfFile.addEventListener('change', async (evt) => {
    const file = evt.target.files?.[0];
    if (!file) return;
    const bytes = new Uint8Array(await file.arrayBuffer());
    evt.target.value = '';
    await runPyodideOnBytes(bytes, file.name);
  });

  el.btnLoadPmxSample.addEventListener('click', () => {
    loadPmxSpecimen(
      (s, cb) => s.loadFromUrl(PMX_PRESET.url, PMX_PRESET.label, cb),
      PMX_PRESET.label
    );
  });

  el.inputPmxDir.addEventListener('change', (evt) => {
    const files = evt.target.files;
    if (!files || files.length === 0) return;
    loadPmxSpecimen((s, cb) => s.loadFromFileList(files, cb), 'ローカル PMX フォルダ');
    evt.target.value = '';
  });
}

(async () => {
  try {
    wireEvents();
    await initSceneAndRenderer();
  } catch (err) {
    console.error('[boot]', err);
    setBadge(el.badgeRenderer, 'WebGPURenderer init failed', 'err');
    setStatus(
      el.vrmStatus,
      `レンダラー初期化エラー: ${err instanceof Error ? err.message : String(err)}`,
      'err'
    );
  }
})();