const PYODIDE_VERSION = '314.0.8';
const PYODIDE_INDEX_URL = `https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/`;
const PYODIDE_MJS_URL = `${PYODIDE_INDEX_URL}pyodide.mjs`;

const HIMOROGI_FILES = [
  {
    url: new URL('./py-core/convert_springbone.py', import.meta.url).href,
    fsPath: '/himorogi/convert_springbone.py',
  },
  {
    url: new URL('./py-core/himorogi_overrides.py', import.meta.url).href,
    fsPath: '/himorogi/himorogi_overrides.py',
  },
  {
    url: new URL('./py-core/rules/springbone_presets.json', import.meta.url).href,
    fsPath: '/himorogi/rules/springbone_presets.json',
  },
];

let pyodideInstance = null;
let pyodideInitPromise = null;
let bootStats = null;

function postStatus(phase, message) {
  self.postMessage({ type: 'status', phase, message });
}

async function ensurePyodideReady() {
  if (pyodideInstance) {
    return { pyodide: pyodideInstance, bootStats, cached: true };
  }
  if (!pyodideInitPromise) {
    pyodideInitPromise = (async () => {
      const t0 = performance.now();
      postStatus('pyodide-import', `Pyodide ${PYODIDE_VERSION} を CDN から読み込み中...`);
      const { loadPyodide } = await import(PYODIDE_MJS_URL);

      const tLoadStart = performance.now();
      const pyodide = await loadPyodide({ indexURL: PYODIDE_INDEX_URL });
      const pyodideBootMs = Math.round(performance.now() - tLoadStart);

      postStatus('py-core-mount', 'Himorogi Python モジュールを仮想 FS に展開中...');
      const tMountStart = performance.now();
      pyodide.FS.mkdirTree('/himorogi/rules');
      pyodide.FS.mkdirTree('/work');

      let coreBytesTotal = 0;
      for (const item of HIMOROGI_FILES) {
        const resp = await fetch(item.url);
        if (!resp.ok) {
          throw new Error(`Failed to fetch ${item.url}: HTTP ${resp.status}`);
        }
        const buf = new Uint8Array(await resp.arrayBuffer());
        coreBytesTotal += buf.byteLength;
        pyodide.FS.writeFile(item.fsPath, buf);
      }

      const pyVersion = await pyodide.runPythonAsync(`
import sys
if "/himorogi" not in sys.path:
    sys.path.insert(0, "/himorogi")
import convert_springbone
import himorogi_overrides
sys.version.split()[0]
`);
      const moduleMountMs = Math.round(performance.now() - tMountStart);
      const totalInitMs = Math.round(performance.now() - t0);

      pyodideInstance = pyodide;
      bootStats = {
        pyodideVersion: PYODIDE_VERSION,
        pythonVersion: String(pyVersion),
        pyodideIndexUrl: PYODIDE_INDEX_URL,
        coreBytesTotal,
        pyodideBootMs,
        moduleMountMs,
        totalInitMs,
      };
      return { pyodide, bootStats, cached: false };
    })();
  }
  try {
    return await pyodideInitPromise;
  } catch (err) {
    pyodideInitPromise = null;
    throw err;
  }
}

function safeUnlink(FS, path) {
  try {
    FS.unlink(path);
  } catch {
    // Ignore if file does not exist
  }
}

async function runSpringboneClassification(inputBytes, inputName) {
  const tStart = performance.now();
  const { pyodide, bootStats: initStats, cached } = await ensurePyodideReady();

  postStatus('running', `仮想 FS 経由で convert_springbone を実行中 (${inputName})...`);
  const tExecStart = performance.now();

  const inPath = '/work/input.gltf.json';
  const outPath = '/work/output.gltf.json';
  const reportPath = '/work/report.json';
  const textReportPath = '/work/report.txt';

  safeUnlink(pyodide.FS, inPath);
  safeUnlink(pyodide.FS, outPath);
  safeUnlink(pyodide.FS, reportPath);
  safeUnlink(pyodide.FS, textReportPath);

  // Data passing contract (SPEC.md):
  // 1) Write raw bytes directly into Pyodide virtual FS
  pyodide.FS.writeFile(inPath, inputBytes);

  // 2) Execute completely inside Python (no large JS<->Python dict proxy round-trip)
  await pyodide.runPythonAsync(`
import convert_springbone
convert_springbone.generate_springbones_file(
    "${inPath}",
    "${outPath}",
    report_path="${reportPath}",
    text_report_path="${textReportPath}",
    presets_path="/himorogi/rules/springbone_presets.json",
)
None
`);

  // 3) Read result bytes + small report strings back from virtual FS (standalone copy for transfer)
  const rawOutput = pyodide.FS.readFile(outPath);
  const outputBytes = new Uint8Array(rawOutput.byteLength);
  outputBytes.set(rawOutput);

  const reportJson = pyodide.FS.readFile(reportPath, { encoding: 'utf8' });
  const textSummary = pyodide.FS.readFile(textReportPath, { encoding: 'utf8' });

  // Cleanup virtual FS scratch files
  safeUnlink(pyodide.FS, inPath);
  safeUnlink(pyodide.FS, outPath);
  safeUnlink(pyodide.FS, reportPath);
  safeUnlink(pyodide.FS, textReportPath);

  const execMs = Math.round(performance.now() - tExecStart);
  const totalMs = Math.round(performance.now() - tStart);

  return {
    outputBytes,
    reportJson,
    textSummary,
    inputByteLength: inputBytes.byteLength,
    outputByteLength: outputBytes.byteLength,
    inputName,
    cachedBoot: cached,
    bootStats: initStats,
    execMs,
    totalMs,
  };
}

self.addEventListener('message', async (event) => {
  const msg = event.data || {};
  const { id, type } = msg;

  try {
    if (type === 'warmup') {
      const res = await ensurePyodideReady();
      self.postMessage({
        type: 'warmup-done',
        id,
        cached: res.cached,
        bootStats: res.bootStats,
      });
      return;
    }

    if (type === 'classify') {
      const bytes = msg.bytes instanceof Uint8Array
        ? msg.bytes
        : new Uint8Array(msg.buffer);
      const result = await runSpringboneClassification(bytes, msg.name || 'input.gltf.json');
      self.postMessage(
        {
          type: 'classify-done',
          id,
          ...result,
        },
        [result.outputBytes.buffer]
      );
      return;
    }

    throw new Error(`Unknown worker message type: ${String(type)}`);
  } catch (err) {
    self.postMessage({
      type: 'error',
      id,
      error: err instanceof Error ? err.message : String(err),
      stack: err instanceof Error ? err.stack : '',
    });
  }
});