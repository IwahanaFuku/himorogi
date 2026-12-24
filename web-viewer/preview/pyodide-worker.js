/**
 * Himorogi Web Viewer — Pyodide 314.0.8 Web Worker (Phase 1 + Phase 2).
 *
 * - Runs completely off the main thread so 3D WebGPU rendering never freezes.
 * - Mounts the unmodified Himorogi Python core + rules/ + pmx_terms_gate +
 *   pmx_terms_dict_link + dict_records_sample.jsonl into Pyodide's virtual FS (/himorogi/...).
 * - Never re-implements conversion, lint, verify, batch, or PMX terms/dict logic in JS.
 * - Transfers binary GLB/VRM data via virtual FS + standalone Uint8Array copies.
 */

const PYODIDE_VERSION = '314.0.8';
const PYODIDE_INDEX_URL = `https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/`;
const PYODIDE_MJS_URL = `${PYODIDE_INDEX_URL}pyodide.mjs`;

const PY_CORE_MODULES = [
  'convert_annotate.py',
  'convert_apply.py',
  'convert_batch.py',
  'convert_expressions.py',
  'convert_expressions_v0.py',
  'convert_expression_fill.py',
  'convert_mtoon.py',
  'convert_mtoon_v0.py',
  'convert_orientation.py',
  'convert_pmx.py',
  'convert_rules.py',
  'convert_skirt_collider.py',
  'convert_springbone.py',
  'convert_twist.py',
  'convert_version.py',
  'glb_io.py',
  'himorogi_cli.py',
  'himorogi_overrides.py',
  'himorogi_pipeline.py',
  'image_png.py',
  'pmx_materials.py',
  'pmx_springs.py',
  'pmx_reader.py',
  'vrm_lint.py',
  'vrm_output_verify.py',
  'pmx_terms_gate.py',
  'pmx_terms_dict_link.py',
  'readme_patterns.json',
  'dict_records_sample.jsonl',
];

const PY_CORE_RULES = [
  'annotate_thresholds.json',
  'expression_presets.json',
  'expression_presets_v0.json',
  'expression_synthesis.json',
  'liltoon_to_mtoon.json',
  'lint_thresholds.json',
  'pipeline_presets.json',
  'pmx_materials.json',
  'pmx_physics.json',
  'pmx_names.json',
  'poiyomi_to_mtoon.json',
  'skirt_collider_thresholds.json',
  'springbone_presets.json',
  'uts2_to_mtoon.json',
  'version_mapping.json',
];

const HIMOROGI_FILES = [
  ...PY_CORE_MODULES.map((name) => ({
    url: new URL(`./py-core/${name}`, import.meta.url).href,
    fsPath: `/himorogi/${name}`,
  })),
  ...PY_CORE_RULES.map((name) => ({
    url: new URL(`./py-core/rules/${name}`, import.meta.url).href,
    fsPath: `/himorogi/rules/${name}`,
  })),
];

const DEFAULT_DICT_FS_PATH = '/himorogi/dict_records_sample.jsonl';
const DEFAULT_DICT_LABEL = '内蔵サンプル辞書 (py-core/dict_records_sample.jsonl)';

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

      postStatus('py-core-mount', `Himorogi コア (${HIMOROGI_FILES.length}ファイル) を仮想 FS に展開中...`);
      const tMountStart = performance.now();
      pyodide.FS.mkdirTree('/himorogi/rules');
      pyodide.FS.mkdirTree('/work');

      let coreBytesTotal = 0;
      const fetched = await Promise.all(
        HIMOROGI_FILES.map(async (item) => {
          const resp = await fetch(item.url);
          if (!resp.ok) {
            throw new Error(`Failed to fetch ${item.url}: HTTP ${resp.status}`);
          }
          const buf = new Uint8Array(await resp.arrayBuffer());
          return { fsPath: item.fsPath, buf };
        })
      );

      for (const item of fetched) {
        coreBytesTotal += item.buf.byteLength;
        pyodide.FS.writeFile(item.fsPath, item.buf);
      }

      const pyVersion = await pyodide.runPythonAsync(`
import sys
if "/himorogi" not in sys.path:
    sys.path.insert(0, "/himorogi")
import himorogi_pipeline
import vrm_lint
import vrm_output_verify
import convert_batch
import pmx_terms_gate
import pmx_terms_dict_link
import glb_io
sys.version.split()[0]
`);
      const moduleMountMs = Math.round(performance.now() - tMountStart);
      const totalInitMs = Math.round(performance.now() - t0);

      pyodideInstance = pyodide;
      bootStats = {
        pyodideVersion: PYODIDE_VERSION,
        pythonVersion: String(pyVersion),
        pyodideIndexUrl: PYODIDE_INDEX_URL,
        coreFileCount: HIMOROGI_FILES.length,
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

function sanitizeWorkRelPath(rawPath) {
  const parts = String(rawPath || 'file.bin')
    .replace(/\\/g, '/')
    .split('/')
    .filter((seg) => seg && seg !== '.' && seg !== '..');
  return parts.length > 0 ? parts.join('/') : 'file.bin';
}

function getSafeExtension(fileName) {
  const lower = String(fileName || '').toLowerCase();
  if (lower.endsWith('.vrm')) return '.vrm';
  if (lower.endsWith('.glb')) return '.glb';
  if (lower.endsWith('.gltf.json')) return '.gltf.json';
  if (lower.endsWith('.gltf')) return '.gltf';
  return '.json';
}

function isJsonModelName(fileName) {
  const lower = String(fileName || '').toLowerCase();
  return lower.endsWith('.gltf') || lower.endsWith('.json') || lower.endsWith('.gltf.json');
}

function copyFsFileBytes(FS, fsPath) {
  const raw = FS.readFile(fsPath);
  const copy = new Uint8Array(raw.byteLength);
  copy.set(raw);
  return copy;
}
// ============================================================================
// PMX -> VRM 1.0 (experimental). convert_pmx runs the terms gate itself.
// ============================================================================
async function convertPmx(pmxPath, pmxBytes, files, resourceBaseUrl) {
  const { pyodide, bootStats: initStats } = await ensurePyodideReady();
  const root = '/work/pmx_convert';
  const clear = () => pyodide.runPythonAsync(`
import shutil
shutil.rmtree("${root}", ignore_errors=True)
`);
  const write = (path, bytes) => {
    const fsPath = `${root}/${sanitizeWorkRelPath(path)}`;
    pyodide.FS.mkdirTree(fsPath.slice(0, fsPath.lastIndexOf('/')));
    pyodide.FS.writeFile(fsPath, bytes);
    return fsPath;
  };
  await clear();
  try {
    const pmxFsPath = write(pmxPath, pmxBytes);
    const pmxDir = pmxPath.replace(/\\/g, '/').replace(/[^/]*$/, '');
    const bundled = files.map((f) => write(f.path || f.name, f.bytes));
    pyodide.globals.set('_HIMOROGI_PMX_PATH', pmxFsPath);
    pyodide.globals.set('_HIMOROGI_BUNDLED_JSON', JSON.stringify(bundled));
    if (resourceBaseUrl) {
      // The sample model lives on a CDN: fetch the textures it names.
      const names = JSON.parse(await pyodide.runPythonAsync(`
import json, pathlib, pmx_reader
json.dumps(pmx_reader.read_pmx(pathlib.Path(_HIMOROGI_PMX_PATH).read_bytes()).textures)
`));
      await Promise.all(names.map(async (name) => {
        const rel = sanitizeWorkRelPath(name);
        const resp = await fetch(resourceBaseUrl + rel.split('/').map(encodeURIComponent).join('/'));
        if (resp.ok) write(pmxDir + rel, new Uint8Array(await resp.arrayBuffer()));
      }));
    }
    const reportJson = await pyodide.runPythonAsync(`
import json
import convert_pmx, glb_io, pmx_terms_gate
try:
    _gltf, _bin, _report = convert_pmx.convert_pmx(
        _HIMOROGI_PMX_PATH, bundled_files=json.loads(_HIMOROGI_BUNDLED_JSON)
    )
    glb_io.write_glb_file("${root}/out.vrm", _gltf, _bin)
    _result = {"report": _report}
except (convert_pmx.PmxConversionError, pmx_terms_gate.PmxParseError) as exc:
    _result = {"error": str(exc)}
_gltf = _bin = _report = None
json.dumps(_result, ensure_ascii=False)
`);
    const result = JSON.parse(String(reportJson));
    if (result.error) throw new Error(result.error);
    return {
      outputBytes: copyFsFileBytes(pyodide.FS, `${root}/out.vrm`),
      reportJson: JSON.stringify(result.report),
      bootStats: initStats,
    };
  } finally {
    await clear();
  }
}

// ============================================================================
// PMX Terms Gate + Dictionary Linking (verdict is NEVER modified by dict link)
// ============================================================================
async function runPmxTermsGate(pmxPath, pmxBytes, bundledFiles, dictionaryText = null, dictionaryName = null) {
  const tStart = performance.now();
  const { pyodide, bootStats: initStats, cached } = await ensurePyodideReady();

  postStatus('pmx-terms-gate', `PMX 規約ゲート判定＋辞書照合を実行中 (${pmxPath})...`);
  const tExecStart = performance.now();

  await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
work_dir = Path("/work/pmx_gate")
if work_dir.exists():
    shutil.rmtree(work_dir)
work_dir.mkdir(parents=True, exist_ok=True)
`);

  const pmxRel = sanitizeWorkRelPath(pmxPath);
  const pmxFsPath = `/work/pmx_gate/pkg/${pmxRel}`;
  const pmxDir = pmxFsPath.slice(0, pmxFsPath.lastIndexOf('/'));
  pyodide.FS.mkdirTree(pmxDir);
  pyodide.FS.writeFile(pmxFsPath, pmxBytes);

  const bundledFsPaths = [];
  for (const item of bundledFiles || []) {
    const rel = sanitizeWorkRelPath(item.path || item.name);
    const fsPath = `/work/pmx_gate/pkg/${rel}`;
    if (fsPath === pmxFsPath) continue;
    const dir = fsPath.slice(0, fsPath.lastIndexOf('/'));
    pyodide.FS.mkdirTree(dir);
    pyodide.FS.writeFile(fsPath, item.bytes);
    bundledFsPaths.push(fsPath);
  }

  let dictFsPath = DEFAULT_DICT_FS_PATH;
  let dictLabel = DEFAULT_DICT_LABEL;
  if (typeof dictionaryText === 'string' && dictionaryText.length > 0) {
    dictFsPath = '/work/pmx_gate/_custom_dict.jsonl';
    pyodide.FS.writeFile(dictFsPath, new TextEncoder().encode(dictionaryText));
    dictLabel = dictionaryName ? `カスタム辞書 (${dictionaryName})` : 'カスタム辞書';
  }

  pyodide.globals.set('_HIMOROGI_PMX_PATH', pmxFsPath);
  pyodide.globals.set('_HIMOROGI_BUNDLED_JSON', JSON.stringify(bundledFsPaths));
  pyodide.globals.set('_HIMOROGI_DICT_PATH', dictFsPath);

  const combinedJson = await pyodide.runPythonAsync(`
import json
import shutil
from pathlib import Path
import pmx_terms_gate
import pmx_terms_dict_link

bundled_list = json.loads(_HIMOROGI_BUNDLED_JSON)
gate_res = pmx_terms_gate.evaluate_pmx_terms(
    _HIMOROGI_PMX_PATH,
    bundled_files=bundled_list,
    patterns_path="/himorogi/readme_patterns.json",
)
gate_json = gate_res.to_json(indent=2)

# Dictionary link runs strictly read-only on a copy and NEVER modifies gate verdict.
dict_res = pmx_terms_dict_link.match_gate_result(gate_res, Path(_HIMOROGI_DICT_PATH))
dict_json = dict_res.to_json(indent=2)

work_dir = Path("/work/pmx_gate")
if work_dir.exists():
    shutil.rmtree(work_dir)

json.dumps({
    "gate_json": gate_json,
    "dict_json": dict_json,
}, ensure_ascii=False)
`);

  const parsed = JSON.parse(String(combinedJson));
  const execMs = Math.round(performance.now() - tExecStart);
  const totalMs = Math.round(performance.now() - tStart);

  return {
    gateResult: JSON.parse(parsed.gate_json),
    gateResultJson: parsed.gate_json,
    dictLinkResult: JSON.parse(parsed.dict_json),
    dictLinkResultJson: parsed.dict_json,
    dictionaryLabel: dictLabel,
    cachedBoot: cached,
    bootStats: initStats,
    execMs,
    totalMs,
  };
}

async function runPmxTermsDictLink(gateResultJsonOrObj, dictionaryText = null, dictionaryName = null) {
  const tStart = performance.now();
  const { pyodide, bootStats: initStats, cached } = await ensurePyodideReady();

  postStatus('pmx-terms-dict-link', 'PMX 規約辞書照合を実行中...');
  const tExecStart = performance.now();

  await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
work_dir = Path("/work/dict_link")
if work_dir.exists():
    shutil.rmtree(work_dir)
work_dir.mkdir(parents=True, exist_ok=True)
`);

  let dictFsPath = DEFAULT_DICT_FS_PATH;
  let dictLabel = DEFAULT_DICT_LABEL;
  if (typeof dictionaryText === 'string' && dictionaryText.length > 0) {
    dictFsPath = '/work/dict_link/_custom_dict.jsonl';
    pyodide.FS.writeFile(dictFsPath, new TextEncoder().encode(dictionaryText));
    dictLabel = dictionaryName ? `カスタム辞書 (${dictionaryName})` : 'カスタム辞書';
  }

  const gateJsonStr = typeof gateResultJsonOrObj === 'string'
    ? gateResultJsonOrObj
    : JSON.stringify(gateResultJsonOrObj);
  const gateFsPath = '/work/dict_link/gate_result.json';
  pyodide.FS.writeFile(gateFsPath, new TextEncoder().encode(gateJsonStr));

  pyodide.globals.set('_HIMOROGI_GATE_PATH', gateFsPath);
  pyodide.globals.set('_HIMOROGI_DICT_PATH', dictFsPath);

  const dictJson = await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
import pmx_terms_dict_link

dict_res = pmx_terms_dict_link.link_files(_HIMOROGI_GATE_PATH, _HIMOROGI_DICT_PATH)
out_json = dict_res.to_json(indent=2)

work_dir = Path("/work/dict_link")
if work_dir.exists():
    shutil.rmtree(work_dir)

out_json
`);

  const execMs = Math.round(performance.now() - tExecStart);
  const totalMs = Math.round(performance.now() - tStart);

  return {
    dictLinkResult: JSON.parse(String(dictJson)),
    dictLinkResultJson: String(dictJson),
    dictionaryLabel: dictLabel,
    cachedBoot: cached,
    bootStats: initStats,
    execMs,
    totalMs,
  };
}

// ============================================================================
// Phase 1: Pipeline Conversion + Automatic Verify
// ============================================================================
async function runPipelineAndVerify(inputName, inputBytes, presetName, overridesObj = null, replaceExistingSprings = false) {
  const tStart = performance.now();
  const { pyodide, bootStats: initStats, cached } = await ensurePyodideReady();

  postStatus('pipeline-running', `Himorogi pipeline (${presetName}) を実ファイルに実行中 (${inputName})...`);
  const tExecStart = performance.now();

  const ext = getSafeExtension(inputName);
  const inPath = `/work/pipe/input${ext}`;
  const outPath = `/work/pipe/output${ext}`;
  const pipeReportJsonPath = '/work/pipe/pipeline_report.json';
  const pipeReportTextPath = '/work/pipe/pipeline_report.txt';
  const verifyReportJsonPath = '/work/pipe/verify_report.json';
  const verifyReportTextPath = '/work/pipe/verify_report.txt';

  await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
p = Path("/work/pipe")
if p.exists():
    shutil.rmtree(p)
p.mkdir(parents=True, exist_ok=True)
`);

  pyodide.FS.writeFile(inPath, inputBytes);

  pyodide.globals.set('_HIMOROGI_IN_PATH', inPath);
  pyodide.globals.set('_HIMOROGI_OUT_PATH', outPath);
  pyodide.globals.set('_HIMOROGI_PRESET', String(presetName || 'default'));
  pyodide.globals.set('_HIMOROGI_PIPE_JSON', pipeReportJsonPath);
  pyodide.globals.set('_HIMOROGI_PIPE_TXT', pipeReportTextPath);
  pyodide.globals.set('_HIMOROGI_VERIFY_JSON', verifyReportJsonPath);
  pyodide.globals.set('_HIMOROGI_VERIFY_TXT', verifyReportTextPath);
  pyodide.globals.set('_HIMOROGI_OVERRIDES_JSON', overridesObj ? JSON.stringify(overridesObj) : '');
  pyodide.globals.set('_HIMOROGI_REPLACE_EXISTING_SPRINGS', Boolean(replaceExistingSprings));

  const metaJson = await pyodide.runPythonAsync(`
import json
from pathlib import Path
import himorogi_pipeline
import vrm_output_verify

presets_path = "/himorogi/rules/pipeline_presets.json"
validated_preset, _, _ = himorogi_pipeline.resolve_preset(
    _HIMOROGI_PRESET,
    presets_path=presets_path,
)
has_mutating = himorogi_pipeline._preset_has_mutating_stage(validated_preset)
target_out = _HIMOROGI_OUT_PATH if has_mutating else None

import copy as _copy
import convert_springbone as _convert_springbone
import glb_io as _glb_io
import himorogi_overrides as _himorogi_overrides

_ov_raw = json.loads(_HIMOROGI_OVERRIDES_JSON) if _HIMOROGI_OVERRIDES_JSON else None
_ov_sb = (_ov_raw.get("springbone") if isinstance(_ov_raw, dict) else None) or {}
_has_sb_ov = bool(
    isinstance(_ov_sb, dict)
    and (
        _ov_sb.get("chain_overrides")
        or _ov_sb.get("presets")
        or _ov_sb.get("keywords")
    )
)
_preset_has_sb = any(st.get("stage") == "springbone" for st in validated_preset.get("stages", []))

if _has_sb_ov and _preset_has_sb:
    # Execute preset stages in order using unmodified py-core modules, passing
    # himorogi_overrides into convert_springbone.generate_springbones (because
    # himorogi_pipeline.py does not expose an overrides parameter).
    _himorogi_overrides.validate_overrides(_ov_raw)
    _in_p = Path(_HIMOROGI_IN_PATH)
    _is_glb = _glb_io.is_glb_path(_in_p)
    _glb_bin = [None]
    _unknown_chunks = []
    if _is_glb:
        _parsed_glb = _glb_io.read_glb_file(_in_p)
        _cur_gltf = _copy.deepcopy(dict(_parsed_glb.gltf))
        _glb_bin[0] = _parsed_glb.bin_chunk
        _unknown_chunks = [dict(c) for c in _parsed_glb.unknown_chunks]
    else:
        _cur_gltf = json.loads(_in_p.read_text(encoding="utf-8"))

    _stages_cfg = list(validated_preset["stages"])
    _stage_records = []
    _last_expr_rep = None
    _failed_info = None
    _base_dir = Path(presets_path).resolve().parent

    for _idx, _entry in enumerate(_stages_cfg):
        _step = _idx + 1
        _st_name = _entry["stage"]
        _st_opts = _copy.deepcopy(_entry.get("options", {}))
        _kind = "inspect" if _st_name in himorogi_pipeline.READ_ONLY_STAGES else "transform"
        try:
            if _st_name == "springbone":
                _sb_input = _copy.deepcopy(_cur_gltf)
                if _HIMOROGI_REPLACE_EXISTING_SPRINGS:
                    _sb_ext = (_sb_input.get("extensions") or {}).get("VRMC_springBone")
                    if isinstance(_sb_ext, dict) and isinstance(_sb_ext.get("springs"), list):
                        _sb_ext["springs"] = []
                _out_gltf, _st_rep = _convert_springbone.generate_springbones(
                    _sb_input,
                    categories=_st_opts.get("categories"),
                    link_existing_collider_groups=_st_opts.get("link_existing_collider_groups"),
                    overrides=_ov_raw,
                )
            else:
                _out_gltf, _st_rep, _last_expr_rep = himorogi_pipeline._invoke_stage(
                    _st_name,
                    _cur_gltf,
                    _st_opts,
                    presets_base_dir=_base_dir,
                    last_expressions_report=_last_expr_rep,
                    glb_bin=_glb_bin,
                )
            if _out_gltf is not None:
                _cur_gltf = _out_gltf
            _st_summary = _st_rep.get("summary") if isinstance(_st_rep, dict) else {}
            _stage_records.append({
                "step": _step,
                "stage": _st_name,
                "kind": _kind,
                "status": "succeeded",
                "headline": himorogi_pipeline._format_stage_headline(_st_name, _st_summary or {}),
                "summary": _st_summary,
                "stage_report": _st_rep,
            })
        except Exception as _exc:
            _failed_info = {
                "step": _step,
                "stage": _st_name,
                "error_type": type(_exc).__name__,
                "reason": str(_exc),
            }
            _stage_records.append({
                "step": _step,
                "stage": _st_name,
                "kind": _kind,
                "status": "failed",
                "headline": f"failed: {type(_exc).__name__}: {_exc}",
                "error": _failed_info,
            })
            break

    _overall_ok = _failed_info is None
    if _overall_ok and target_out:
        if _is_glb:
            _glb_io.write_glb_file(target_out, _cur_gltf, _glb_bin[0])
        else:
            Path(target_out).write_text(json.dumps(_cur_gltf, indent=2, ensure_ascii=False) + "\\n", encoding="utf-8")

    pipe_report = {
        "schema_version": 1,
        "preset": _HIMOROGI_PRESET,
        "preset_description": validated_preset.get("description", ""),
        "presets_source": presets_path,
        "overrides_applied": True,
        "replace_existing_springs": bool(_HIMOROGI_REPLACE_EXISTING_SPRINGS),
        "status": "success" if _overall_ok else "failed",
        "failed_stage": _failed_info,
        "stages": _stage_records,
        "summary": {
            "total_stages": len(_stages_cfg),
            "executed_stages": len(_stage_records),
            "succeeded_stages": sum(1 for r in _stage_records if r["status"] == "succeeded"),
            "failed_stages": 0 if _overall_ok else 1,
            "mutated": bool(_overall_ok and has_mutating),
        },
    }
    if _unknown_chunks:
        pipe_report["glb_unknown_chunks"] = _unknown_chunks
    Path(_HIMOROGI_PIPE_JSON).write_text(
        json.dumps(pipe_report, indent=2, ensure_ascii=False) + "\\n",
        encoding="utf-8",
    )
    Path(_HIMOROGI_PIPE_TXT).write_text(
        himorogi_pipeline.format_pipeline_report_text(pipe_report),
        encoding="utf-8",
    )
else:
    pipe_report = himorogi_pipeline.run_pipeline_file(
        _HIMOROGI_IN_PATH,
        target_out,
        preset=_HIMOROGI_PRESET,
        presets_path=presets_path,
        report_path=_HIMOROGI_PIPE_JSON,
        text_report_path=_HIMOROGI_PIPE_TXT,
        include_stage_reports=True,
    )

output_exists = bool(target_out and Path(target_out).is_file())
verify_target = None
verify_ran = False
verify_error = None

if output_exists:
    verify_target = target_out
    try:
        vrm_output_verify.verify_file(
            target_out,
            json_output_path=_HIMOROGI_VERIFY_JSON,
            text_output_path=_HIMOROGI_VERIFY_TXT,
        )
        verify_ran = True
    except Exception as exc:
        verify_error = f"{type(exc).__name__}: {exc}"
else:
    existing_verify_stage = None
    for st in reversed(pipe_report.get("stages", [])):
        st_rep = st.get("stage_report")
        if st_rep is None:
            st_rep = st.get("report")
        if st.get("stage") == "verify" and isinstance(st_rep, dict):
            existing_verify_stage = st_rep
            break
    if existing_verify_stage is not None:
        verify_target = _HIMOROGI_IN_PATH
        Path(_HIMOROGI_VERIFY_JSON).write_text(
            vrm_output_verify.format_report_json(existing_verify_stage),
            encoding="utf-8",
        )
        Path(_HIMOROGI_VERIFY_TXT).write_text(
            vrm_output_verify.format_report_text(existing_verify_stage),
            encoding="utf-8",
        )
        verify_ran = True

json.dumps({
    "has_mutating": has_mutating,
    "output_exists": output_exists,
    "verify_ran": verify_ran,
    "verify_target": verify_target,
    "verify_error": verify_error,
    "pipeline_status": pipe_report.get("status"),
}, ensure_ascii=False)
`);

  const meta = JSON.parse(String(metaJson));

  const pipelineReportJson = pyodide.FS.readFile(pipeReportJsonPath, { encoding: 'utf8' });
  const pipelineReportText = pyodide.FS.readFile(pipeReportTextPath, { encoding: 'utf8' });

  let verifyReportJson = null;
  let verifyReportText = null;
  if (meta.verify_ran) {
    verifyReportJson = pyodide.FS.readFile(verifyReportJsonPath, { encoding: 'utf8' });
    verifyReportText = pyodide.FS.readFile(verifyReportTextPath, { encoding: 'utf8' });
  }

  let outputBytes = null;
  if (meta.output_exists) {
    outputBytes = copyFsFileBytes(pyodide.FS, outPath);
  }

  await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
p = Path("/work/pipe")
if p.exists():
    shutil.rmtree(p)
`);

  const execMs = Math.round(performance.now() - tExecStart);
  const totalMs = Math.round(performance.now() - tStart);

  return {
    presetName,
    inputName,
    outputExt: ext,
    hasMutating: meta.has_mutating,
    outputProduced: meta.output_exists,
    outputBytes,
    inputByteLength: inputBytes.byteLength,
    outputByteLength: outputBytes ? outputBytes.byteLength : 0,
    pipelineReportJson,
    pipelineReportText,
    verifyRan: meta.verify_ran,
    verifyError: meta.verify_error,
    verifyReportJson,
    verifyReportText,
    cachedBoot: cached,
    bootStats: initStats,
    execMs,
    totalMs,
  };
}
async function runPmxTermsDictLinkDemo(dictionaryText = null, dictionaryName = null) {
  const tStart = performance.now();
  const { pyodide, bootStats: initStats, cached } = await ensurePyodideReady();

  postStatus('pmx-terms-dict-link', '規約辞書照合 3パターン確認 (完全一致 / 正規化一致 / 未知) を実行中...');
  const tExecStart = performance.now();

  await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
work_dir = Path("/work/dict_demo")
if work_dir.exists():
    shutil.rmtree(work_dir)
work_dir.mkdir(parents=True, exist_ok=True)
`);

  let dictFsPath = DEFAULT_DICT_FS_PATH;
  let dictLabel = DEFAULT_DICT_LABEL;
  if (typeof dictionaryText === 'string' && dictionaryText.length > 0) {
    dictFsPath = '/work/dict_demo/_custom_dict.jsonl';
    pyodide.FS.writeFile(dictFsPath, new TextEncoder().encode(dictionaryText));
    dictLabel = dictionaryName ? `カスタム辞書 (${dictionaryName})` : 'カスタム辞書';
  }

  pyodide.globals.set('_HIMOROGI_DICT_PATH', dictFsPath);

  const demoJson = await pyodide.runPythonAsync(`
import json
import shutil
from pathlib import Path
import pmx_terms_dict_link

dict_path = Path(_HIMOROGI_DICT_PATH)
raw_dict_text = dict_path.read_text(encoding="utf-8")

# Extract first non-empty clause quote from the active dictionary for a realistic 3-way test
sample_quote = None
for line in raw_dict_text.splitlines():
    s = line.strip()
    if not s:
        continue
    try:
        obj = json.loads(s)
    except Exception:
        break
    if isinstance(obj, dict) and isinstance(obj.get("clauses"), list):
        for cl in obj["clauses"]:
            q = cl.get("quote") if isinstance(cl, dict) else None
            if isinstance(q, str) and q.strip():
                sample_quote = q
                break
    if sample_quote:
        break

if not sample_quote:
    try:
        parsed = json.loads(raw_dict_text)
        recs = parsed.get("records", []) if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
        for obj in recs:
            if isinstance(obj, dict) and isinstance(obj.get("clauses"), list):
                for cl in obj["clauses"]:
                    q = cl.get("quote") if isinstance(cl, dict) else None
                    if isinstance(q, str) and q.strip():
                        sample_quote = q
                        break
            if sample_quote:
                break
    except Exception:
        pass

if not sample_quote:
    sample_quote = "Sample verbatim clause text"

# Create whitespace/newline-altered copy (only spaces and newlines added; non-whitespace identical)
if " " in sample_quote:
    norm_variant = "  " + sample_quote.replace(" ", "  \\r\\n  ", 1) + "\\n"
else:
    norm_variant = "  \\n" + sample_quote + "\\r\\n  "

unknown_text = "【未登録規約テスト】この条文は規約辞書に一致しない未知テキストです (Himorogi Phase 2 テスト)。"

demo_gate = {
    "verdict": "needs_confirmation",
    "verdict_ja": "要確認",
    "source": "demo_synthetic",
    "reason_code": "demo_three_way_dict_check",
    "terms_records": [
        {
            "id": "demo-exact-1",
            "source_type": "readme",
            "origin": "demo/exact_quote.txt",
            "classification": "convertible",
            "text": sample_quote,
            "sha256": pmx_terms_dict_link.sha256_text(sample_quote),
        },
        {
            "id": "demo-normalized-2",
            "source_type": "readme",
            "origin": "demo/whitespace_newline_diff.txt",
            "classification": "convertible",
            "text": norm_variant,
            "sha256": pmx_terms_dict_link.sha256_text(norm_variant),
        },
        {
            "id": "demo-unknown-3",
            "source_type": "readme",
            "origin": "demo/unknown_terms.txt",
            "classification": "needs_confirmation",
            "text": unknown_text,
            "sha256": pmx_terms_dict_link.sha256_text(unknown_text),
        },
    ],
}

dict_res = pmx_terms_dict_link.match_gate_result(demo_gate, dict_path)
out_json = dict_res.to_json(indent=2)

work_dir = Path("/work/dict_demo")
if work_dir.exists():
    shutil.rmtree(work_dir)

out_json
`);

  const execMs = Math.round(performance.now() - tExecStart);
  const totalMs = Math.round(performance.now() - tStart);

  return {
    dictLinkResult: JSON.parse(String(demoJson)),
    dictLinkResultJson: String(demoJson),
    dictionaryLabel: dictLabel,
    isDemo: true,
    cachedBoot: cached,
    bootStats: initStats,
    execMs,
    totalMs,
  };
}

// ============================================================================
// Phase 2: Individual Stage Execution (12 single-file CLI subcommand equivalents)
// ============================================================================
async function runSingleStage(stageName, stageOptions, inputName, inputBytes, runAutoVerify = true) {
  const tStart = performance.now();
  const { pyodide, bootStats: initStats, cached } = await ensurePyodideReady();

  postStatus('stage-running', `個別段 [${stageName}] を実行中 (${inputName})...`);
  const tExecStart = performance.now();

  const ext = getSafeExtension(inputName);
  const workDir = '/work/stage';
  const inPath = `${workDir}/input${ext}`;
  const outPath = `${workDir}/output${ext}`;
  const pipeReportJsonPath = `${workDir}/pipeline_report.json`;
  const pipeReportTextPath = `${workDir}/pipeline_report.txt`;
  const stageReportJsonPath = `${workDir}/stage_report.json`;
  const stageReportTextPath = `${workDir}/stage_report.txt`;
  const verifyReportJsonPath = `${workDir}/verify_report.json`;
  const verifyReportTextPath = `${workDir}/verify_report.txt`;

  await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
p = Path("/work/stage")
if p.exists():
    shutil.rmtree(p)
p.mkdir(parents=True, exist_ok=True)
`);

  pyodide.FS.writeFile(inPath, inputBytes);

  pyodide.globals.set('_HIMOROGI_STAGE_NAME', String(stageName));
  pyodide.globals.set('_HIMOROGI_STAGE_OPTS_JSON', JSON.stringify(stageOptions || {}));
  pyodide.globals.set('_HIMOROGI_IN_PATH', inPath);
  pyodide.globals.set('_HIMOROGI_OUT_PATH', outPath);
  pyodide.globals.set('_HIMOROGI_PIPE_JSON', pipeReportJsonPath);
  pyodide.globals.set('_HIMOROGI_PIPE_TXT', pipeReportTextPath);
  pyodide.globals.set('_HIMOROGI_STAGE_JSON', stageReportJsonPath);
  pyodide.globals.set('_HIMOROGI_STAGE_TXT', stageReportTextPath);
  pyodide.globals.set('_HIMOROGI_VERIFY_JSON', verifyReportJsonPath);
  pyodide.globals.set('_HIMOROGI_VERIFY_TXT', verifyReportTextPath);
  pyodide.globals.set('_HIMOROGI_RUN_AUTO_VERIFY', Boolean(runAutoVerify));

  const metaJson = await pyodide.runPythonAsync(`
import json
from pathlib import Path
import himorogi_pipeline
import vrm_lint
import vrm_output_verify
import convert_annotate
import convert_springbone
import convert_skirt_collider
import convert_version

stage_name = _HIMOROGI_STAGE_NAME
stage_opts = json.loads(_HIMOROGI_STAGE_OPTS_JSON)
inline_preset = {
    "name": f"stage:{stage_name}",
    "description": f"Individual CLI stage execution: {stage_name}",
    "stages": [{"stage": stage_name, "options": stage_opts}],
}

validated_preset, _, _ = himorogi_pipeline.resolve_preset(inline_preset)
has_mutating = himorogi_pipeline._preset_has_mutating_stage(validated_preset)
target_out = _HIMOROGI_OUT_PATH if has_mutating else None

pipe_report = himorogi_pipeline.run_pipeline_file(
    _HIMOROGI_IN_PATH,
    target_out,
    preset=inline_preset,
    report_path=_HIMOROGI_PIPE_JSON,
    text_report_path=_HIMOROGI_PIPE_TXT,
    include_stage_reports=True,
)

stage_entry = (pipe_report.get("stages") or [{}])[0]
stage_report = stage_entry.get("stage_report")
if stage_report is None:
    stage_report = stage_entry.get("report")
if isinstance(stage_report, dict):
    if pipe_report.get("glb_unknown_chunks") and "glb_unknown_chunks" not in stage_report:
        stage_report = dict(stage_report)
        stage_report["glb_unknown_chunks"] = pipe_report["glb_unknown_chunks"]
    Path(_HIMOROGI_STAGE_JSON).write_text(
        json.dumps(stage_report, indent=2, ensure_ascii=False) + "\\n",
        encoding="utf-8",
    )

stage_text = None
if isinstance(stage_report, dict):
    if stage_name == "lint":
        stage_text = vrm_lint.format_report_text(stage_report)
    elif stage_name == "verify":
        stage_text = vrm_output_verify.format_report_text(stage_report)
    elif stage_name == "annotate":
        stage_text = convert_annotate.format_annotate_report_text(stage_report)
    elif stage_name == "springbone":
        stage_text = convert_springbone.format_springbone_report_text(stage_report)
    elif stage_name == "skirt-collider":
        stage_text = convert_skirt_collider.format_skirt_collider_report_text(stage_report)
    elif stage_name == "version":
        stage_text = convert_version.format_version_report_text(stage_report)

if stage_text is None:
    stage_text = Path(_HIMOROGI_PIPE_TXT).read_text(encoding="utf-8")

Path(_HIMOROGI_STAGE_TXT).write_text(stage_text, encoding="utf-8")

output_exists = bool(target_out and Path(target_out).is_file())
verify_ran = False
verify_error = None

if output_exists and _HIMOROGI_RUN_AUTO_VERIFY:
    try:
        vrm_output_verify.verify_file(
            target_out,
            json_output_path=_HIMOROGI_VERIFY_JSON,
            text_output_path=_HIMOROGI_VERIFY_TXT,
        )
        verify_ran = True
    except Exception as exc:
        verify_error = f"{type(exc).__name__}: {exc}"

json.dumps({
    "stage_name": stage_name,
    "has_mutating": has_mutating,
    "output_exists": output_exists,
    "status": stage_entry.get("status") or pipe_report.get("status"),
    "headline": stage_entry.get("headline") or "",
    "error": stage_entry.get("error") or pipe_report.get("failed_stage"),
    "has_stage_report": isinstance(stage_report, dict),
    "verify_ran": verify_ran,
    "verify_error": verify_error,
    "glb_unknown_chunks": pipe_report.get("glb_unknown_chunks") or [],
}, ensure_ascii=False)
`);

  const meta = JSON.parse(String(metaJson));
  const pipelineReportJson = pyodide.FS.readFile(pipeReportJsonPath, { encoding: 'utf8' });
  const pipelineReportText = pyodide.FS.readFile(pipeReportTextPath, { encoding: 'utf8' });
  const stageReportJson = meta.has_stage_report
    ? pyodide.FS.readFile(stageReportJsonPath, { encoding: 'utf8' })
    : null;
  const stageReportText = pyodide.FS.readFile(stageReportTextPath, { encoding: 'utf8' });

  let verifyReportJson = null;
  let verifyReportText = null;
  if (meta.verify_ran) {
    verifyReportJson = pyodide.FS.readFile(verifyReportJsonPath, { encoding: 'utf8' });
    verifyReportText = pyodide.FS.readFile(verifyReportTextPath, { encoding: 'utf8' });
  }

  let outputBytes = null;
  if (meta.output_exists) {
    outputBytes = copyFsFileBytes(pyodide.FS, outPath);
  }

  await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
p = Path("/work/stage")
if p.exists():
    shutil.rmtree(p)
`);

  const execMs = Math.round(performance.now() - tExecStart);
  const totalMs = Math.round(performance.now() - tStart);

  return {
    stageName,
    stageOptions: stageOptions || {},
    inputName,
    outputExt: ext,
    hasMutating: meta.has_mutating,
    outputProduced: meta.output_exists,
    outputBytes,
    inputByteLength: inputBytes.byteLength,
    outputByteLength: outputBytes ? outputBytes.byteLength : 0,
    status: meta.status,
    headline: meta.headline,
    stageError: meta.error,
    glbUnknownChunks: meta.glb_unknown_chunks,
    stageReportJson,
    stageReportText,
    pipelineReportJson,
    pipelineReportText,
    verifyRan: meta.verify_ran,
    verifyError: meta.verify_error,
    verifyReportJson,
    verifyReportText,
    cachedBoot: cached,
    bootStats: initStats,
    execMs,
    totalMs,
  };
}
// ============================================================================
// Phase 2: Multi-file Batch Execution (CLI convert_batch shape + Real VRM/GLB)
// ============================================================================
function formatBatchAggregateText(agg) {
  const lines = [];
  const s = agg.summary || {};
  lines.push('=== Himorogi Batch Aggregate Report ===');
  lines.push(`Mode:   ${agg.mode} | Target: ${agg.target}`);
  lines.push(
    `Files:  ${s.succeeded_files ?? 0}/${s.total_files ?? 0} succeeded, ${s.failed_files ?? 0} failed (errors: ${s.error_count ?? 0})`
  );
  if (s.total_materials !== undefined) {
    lines.push(
      `Materials: ${s.converted_materials ?? 0}/${s.total_materials ?? 0} converted, ${s.skipped_materials ?? 0} skipped | changes=${s.total_changes ?? 0} (dropped=${s.total_dropped ?? 0}, unmapped=${s.total_unmapped ?? 0})`
    );
  }
  if (s.verify_checked_files !== undefined && s.verify_checked_files > 0) {
    lines.push(
      `Verify: ${s.verify_ok_files ?? 0}/${s.verify_checked_files} OK, broken_refs=${s.total_broken_refs ?? 0}`
    );
  }
  lines.push('');

  for (const entry of agg.files || []) {
    if (entry.status === 'succeeded') {
      const vTag = entry.verify_summary
        ? entry.verify_summary.ok
          ? ' | verify=OK'
          : ` | verify=ISSUE(broken=${entry.verify_summary.total_broken_refs ?? 0})`
        : '';
      lines.push(`[OK]   ${entry.relative_path}: ${entry.headline || 'succeeded'}${vTag}`);
    } else {
      lines.push(`[FAIL] ${entry.relative_path}: (${entry.error_type || 'Error'}) ${entry.error || ''}`);
    }
  }

  if ((agg.errors || []).length > 0) {
    lines.push('');
    lines.push(`--- Failures (${agg.errors.length}) ---`);
    for (const err of agg.errors) {
      lines.push(`- ${err.relative_path}: [${err.error_type || 'Error'}] ${err.error || ''}`);
    }
  }
  return lines.join('\n') + '\n';
}

async function runBatchExecution(reqId, batchConfig) {
  const tStart = performance.now();
  const { pyodide, bootStats: initStats, cached } = await ensurePyodideReady();

  const {
    batchMode = 'convert-batch-json',
    presetName = 'default',
    stageName = 'lint',
    stageOptions = {},
    sourceShader = 'lilToon',
    runAutoVerify = true,
    files = [],
  } = batchConfig || {};

  const tExecStart = performance.now();
  const sortedFiles = [...files].sort((a, b) =>
    String(a.relativePath || a.name).localeCompare(String(b.relativePath || b.name))
  );

  // Fast path: CLI convert_batch.batch_dry_run_convert directly when batchMode === 'convert-batch-json'
  // and all queued files are glTF JSON (.gltf / .json).
  const allJson = sortedFiles.length > 0 && sortedFiles.every((f) => isJsonModelName(f.relativePath || f.name));
  if (batchMode === 'convert-batch-json' && allJson) {
    postStatus('batch-running', `convert_batch (CLI 直接呼出) を ${sortedFiles.length} ファイルに実行中...`);
    await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
for p in (Path("/work/batch_in"), Path("/work/batch_out")):
    if p.exists():
        shutil.rmtree(p)
    p.mkdir(parents=True, exist_ok=True)
`);

    for (const f of sortedFiles) {
      const rel = sanitizeWorkRelPath(f.relativePath || f.name);
      const fsPath = `/work/batch_in/${rel}`;
      const dir = fsPath.slice(0, fsPath.lastIndexOf('/'));
      pyodide.FS.mkdirTree(dir);
      pyodide.FS.writeFile(fsPath, f.bytes);
    }

    pyodide.globals.set('_HIMOROGI_BATCH_SHADER', String(sourceShader || 'lilToon'));

    const batchJson = await pyodide.runPythonAsync(`
import json
from pathlib import Path
import convert_batch
import convert_rules

rules_path = convert_rules.resolve_rules_path(_HIMOROGI_BATCH_SHADER, "MToon")
agg = convert_batch.batch_dry_run_convert(
    input_dir="/work/batch_in",
    output_dir="/work/batch_out",
    report_path="/work/batch_out/batch_report.json",
    rules_path=rules_path,
    recursive=True,
    extensions=[".gltf", ".json"],
    overwrite=True,
    indent=2,
)
json.dumps(agg, ensure_ascii=False, indent=2)
`);

    const cliAgg = JSON.parse(String(batchJson));
    const outputs = [];
    const normalizedFiles = (cliAgg.files || []).map((entry) => {
      let outRel = null;
      let diffRel = null;
      if (entry.status === 'succeeded' && entry.output_path) {
        const rel = String(entry.relative_path);
        const dot = rel.lastIndexOf('.');
        const stem = dot > 0 ? rel.slice(0, dot) : rel;
        outRel = `${stem}.converted.json`;
        diffRel = `${stem}.diff.json`;
        try {
          const outBytes = copyFsFileBytes(pyodide.FS, entry.output_path);
          outputs.push({
            relativePath: entry.relative_path,
            outputRelativePath: outRel,
            outputExt: '.json',
            outputBytes: outBytes,
            reportRelativePath: diffRel,
            reportJson: pyodide.FS.readFile(entry.diff_report_path, { encoding: 'utf8' }),
            verifyReportJson: null,
          });
        } catch {
          // Non-fatal if an output read fails
        }
      }
      const fs = entry.summary || null;
      const headline = fs
        ? `materials=${fs.converted_materials}/${fs.total_materials} converted, skipped=${fs.skipped_materials}, changes=${fs.total_changes} (dropped=${fs.total_dropped}, unmapped=${fs.total_unmapped})`
        : '';
      return {
        ...entry,
        output_relative_path: outRel,
        diff_report_relative_path: diffRel,
        headline,
        verify_summary: null,
      };
    });

    await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
for p in (Path("/work/batch_in"), Path("/work/batch_out")):
    if p.exists():
        shutil.rmtree(p)
`);

    const aggregateReport = {
      ...cliAgg,
      mode: 'convert-batch-json',
      engine: 'convert_batch.batch_dry_run_convert (CLI exact)',
      target: `${sourceShader} -> MToon`,
      files: normalizedFiles,
    };
    const batchReportJson = JSON.stringify(aggregateReport, null, 2) + '\n';
    const batchReportText = formatBatchAggregateText(aggregateReport);
    const execMs = Math.round(performance.now() - tExecStart);
    const totalMs = Math.round(performance.now() - tStart);

    return {
      aggregateReport,
      batchReportJson,
      batchReportText,
      outputs,
      cachedBoot: cached,
      bootStats: initStats,
      execMs,
      totalMs,
    };
  }

  // General Web batch path: supports .vrm / .glb / .gltf / .json for
  // pipeline presets, individual stages, OR convert rules (including mixed binary+JSON batches).
  const fileResults = [];
  const errors = [];
  const outputs = [];

  let succeededFiles = 0;
  let failedFiles = 0;
  let verifyCheckedFiles = 0;
  let verifyOkFiles = 0;
  let totalBrokenRefs = 0;

  let totalMaterials = 0;
  let convertedMaterials = 0;
  let skippedMaterials = 0;
  let totalChanges = 0;
  let totalDropped = 0;
  let totalUnmapped = 0;
  const trackRuleTotals =
    batchMode === 'convert-batch-json' || (batchMode === 'stage' && stageName === 'convert');

  const targetLabel =
    batchMode === 'pipeline'
      ? `preset:${presetName}`
      : batchMode === 'convert-batch-json'
        ? `convert (${sourceShader} -> MToon)`
        : `stage:${stageName}`;

  for (let i = 0; i < sortedFiles.length; i++) {
    const fileItem = sortedFiles[i];
    const relPath = sanitizeWorkRelPath(fileItem.relativePath || fileItem.name);
    const ext = getSafeExtension(relPath);

    self.postMessage({
      type: 'batch-progress',
      id: reqId,
      index: i + 1,
      total: sortedFiles.length,
      currentFile: relPath,
    });
    postStatus('batch-running', `一括処理 (${i + 1}/${sortedFiles.length}): ${relPath}`);

    try {
      if (batchMode === 'pipeline') {
        const itemResult = await runPipelineAndVerify(relPath, fileItem.bytes, presetName);
        const pipeRep = JSON.parse(itemResult.pipelineReportJson);
        const verifyRep = itemResult.verifyReportJson ? JSON.parse(itemResult.verifyReportJson) : null;

        // The core says 'ok'; the overrides path in this file says 'success'.
        if (pipeRep.status !== 'ok' && pipeRep.status !== 'success') {
          const fs = pipeRep.failed_stage || {};
          const errType = fs.error_type || 'PipelineStageFailed';
          const errMsg = `stage '${fs.stage || '?'}' (step ${fs.step ?? '?'}): ${fs.reason || 'failed'}`;
          failedFiles++;
          fileResults.push({
            relative_path: relPath,
            status: 'failed',
            output_relative_path: null,
            headline: errMsg,
            summary: pipeRep.summary || null,
            verify_summary: verifyRep ? verifyRep.summary : null,
            error_type: errType,
            error: errMsg,
            report: pipeRep,
          });
          errors.push({
            relative_path: relPath,
            error_type: errType,
            error: errMsg,
          });
          continue;
        }

        if (verifyRep) {
          verifyCheckedFiles++;
          if (verifyRep.summary?.ok) verifyOkFiles++;
          totalBrokenRefs += Number(verifyRep.summary?.total_broken_refs || 0);
        }

        const outRel = itemResult.outputProduced
          ? `${relPath.slice(0, relPath.length - ext.length)}_${presetName}${ext}`
          : null;
        const repRel = `${relPath}.pipeline_report.json`;
        outputs.push({
          relativePath: relPath,
          outputRelativePath: outRel,
          outputExt: ext,
          outputBytes: itemResult.outputProduced ? itemResult.outputBytes : null,
          reportRelativePath: repRel,
          reportJson: itemResult.pipelineReportJson,
          verifyReportJson: itemResult.verifyReportJson,
        });

        succeededFiles++;
        const ps = pipeRep.summary || {};
        fileResults.push({
          relative_path: relPath,
          status: 'succeeded',
          output_relative_path: outRel,
          headline: `stages ${ps.succeeded_stages ?? 0}/${ps.total_stages ?? 0} succeeded`,
          summary: ps,
          verify_summary: verifyRep ? verifyRep.summary : null,
          error_type: null,
          error: null,
          report: pipeRep,
        });
      } else {
        const effStage = batchMode === 'convert-batch-json' ? 'convert' : stageName;
        const effOpts =
          batchMode === 'convert-batch-json'
            ? { source_shader: sourceShader, target_shader: 'MToon' }
            : stageOptions;

        const itemResult = await runSingleStage(effStage, effOpts, relPath, fileItem.bytes, runAutoVerify);
        const stRep = itemResult.stageReportJson ? JSON.parse(itemResult.stageReportJson) : null;
        const verifyRep = itemResult.verifyReportJson ? JSON.parse(itemResult.verifyReportJson) : null;

        if (itemResult.status !== 'succeeded') {
          const se = itemResult.stageError || {};
          const errType = se.type || se.error_type || 'StageFailed';
          const errMsg = se.message || se.reason || `Stage '${effStage}' failed`;
          failedFiles++;
          fileResults.push({
            relative_path: relPath,
            status: 'failed',
            output_relative_path: null,
            headline: itemResult.headline || errMsg,
            summary: stRep?.summary || null,
            verify_summary: verifyRep ? verifyRep.summary : null,
            error_type: errType,
            error: errMsg,
            report: stRep,
          });
          errors.push({
            relative_path: relPath,
            error_type: errType,
            error: errMsg,
          });
          continue;
        }

        if (trackRuleTotals && stRep?.summary) {
          totalMaterials += Number(stRep.summary.total_materials || 0);
          convertedMaterials += Number(stRep.summary.converted_materials || 0);
          skippedMaterials += Number(stRep.summary.skipped_materials || 0);
          totalChanges += Number(stRep.summary.total_changes || 0);
          totalDropped += Number(stRep.summary.total_dropped || 0);
          totalUnmapped += Number(stRep.summary.total_unmapped || 0);
        }

        if (verifyRep) {
          verifyCheckedFiles++;
          if (verifyRep.summary?.ok) verifyOkFiles++;
          totalBrokenRefs += Number(verifyRep.summary?.total_broken_refs || 0);
        } else if (effStage === 'verify' && stRep?.summary) {
          verifyCheckedFiles++;
          if (stRep.summary.ok) verifyOkFiles++;
          totalBrokenRefs += Number(stRep.summary.total_broken_refs || 0);
        }

        const outRel = itemResult.outputProduced
          ? `${relPath.slice(0, relPath.length - ext.length)}_${effStage}${ext}`
          : null;
        const repRel = `${relPath}.${effStage}_report.json`;
        outputs.push({
          relativePath: relPath,
          outputRelativePath: outRel,
          outputExt: ext,
          outputBytes: itemResult.outputProduced ? itemResult.outputBytes : null,
          reportRelativePath: repRel,
          reportJson: itemResult.stageReportJson || itemResult.pipelineReportJson,
          verifyReportJson: itemResult.verifyReportJson,
        });

        succeededFiles++;
        fileResults.push({
          relative_path: relPath,
          status: 'succeeded',
          output_relative_path: outRel,
          headline: itemResult.headline || 'succeeded',
          summary: stRep?.summary || null,
          verify_summary: verifyRep ? verifyRep.summary : (effStage === 'verify' ? stRep?.summary : null),
          error_type: null,
          error: null,
          report: stRep,
        });
      }
    } catch (err) {
      const errType = err instanceof Error ? err.name : 'Error';
      const errMsg = err instanceof Error ? err.message : String(err);
      failedFiles++;
      fileResults.push({
        relative_path: relPath,
        status: 'failed',
        output_relative_path: null,
        headline: errMsg,
        summary: null,
        verify_summary: null,
        error_type: errType,
        error: errMsg,
        report: null,
      });
      errors.push({
        relative_path: relPath,
        error_type: errType,
        error: errMsg,
      });
    }
  }

  const summary = {
    total_files: sortedFiles.length,
    succeeded_files: succeededFiles,
    failed_files: failedFiles,
    error_count: errors.length,
    verify_checked_files: verifyCheckedFiles,
    verify_ok_files: verifyOkFiles,
    total_broken_refs: totalBrokenRefs,
  };
  if (trackRuleTotals) {
    summary.total_materials = totalMaterials;
    summary.converted_materials = convertedMaterials;
    summary.skipped_materials = skippedMaterials;
    summary.total_changes = totalChanges;
    summary.total_dropped = totalDropped;
    summary.total_unmapped = totalUnmapped;
  }

  const aggregateReport = {
    schema_version: 1,
    mode: batchMode,
    engine:
      batchMode === 'pipeline'
        ? 'himorogi_pipeline.run_pipeline_file (per-file fault-tolerant)'
        : 'himorogi_pipeline / stage module (per-file fault-tolerant)',
    target: targetLabel,
    summary,
    files: fileResults,
    errors,
  };

  const batchReportJson = JSON.stringify(aggregateReport, null, 2) + '\n';
  const batchReportText = formatBatchAggregateText(aggregateReport);
  const execMs = Math.round(performance.now() - tExecStart);
  const totalMs = Math.round(performance.now() - tStart);

  return {
    aggregateReport,
    batchReportJson,
    batchReportText,
    outputs,
    cachedBoot: cached,
    bootStats: initStats,
    execMs,
    totalMs,
  };
}

// ============================================================================
// Phase 4: SpringBone Inspection, Overrides Validation & SpringBone Apply
// ============================================================================
async function validateOverridesInWorker(overridesInput) {
  const tStart = performance.now();
  const { pyodide, bootStats: initStats, cached } = await ensurePyodideReady();
  postStatus('overrides-validate', 'himorogi_overrides.py で上書き JSON を検証中...');
  const tExecStart = performance.now();

  const rawText = typeof overridesInput === 'string'
    ? overridesInput
    : JSON.stringify(overridesInput ?? {}, null, 2);
  pyodide.globals.set('_HIMOROGI_OV_TEXT', rawText);

  const resJson = await pyodide.runPythonAsync(`
import json
import himorogi_overrides

try:
    raw_obj = json.loads(_HIMOROGI_OV_TEXT)
    val = himorogi_overrides.validate_overrides(raw_obj)
    txt = himorogi_overrides.format_validation_report_text(val, source="<web-viewer>")
    out = {
        "valid": True,
        "validation": val,
        "report_text": txt,
        "error": None,
    }
except Exception as exc:
    out = {
        "valid": False,
        "validation": None,
        "report_text": f"Error: {exc}\\n",
        "error": f"{type(exc).__name__}: {exc}",
    }

json.dumps(out, ensure_ascii=False)
`);

  const parsed = JSON.parse(String(resJson));
  return {
    valid: Boolean(parsed.valid),
    validation: parsed.validation,
    reportText: parsed.report_text || '',
    error: parsed.error || null,
    cachedBoot: cached,
    bootStats: initStats,
    execMs: Math.round(performance.now() - tExecStart),
    totalMs: Math.round(performance.now() - tStart),
  };
}

async function inspectSpringBoneInWorker(inputName, inputBytes, overridesObj = null) {
  const tStart = performance.now();
  const { pyodide, bootStats: initStats, cached } = await ensurePyodideReady();
  postStatus('springbone-inspect', `SpringBone チェーン分類とボーン階層を解析中 (${inputName})...`);
  const tExecStart = performance.now();

  const ext = getSafeExtension(inputName);
  const workDir = '/work/sb_inspect';
  const inPath = `${workDir}/input${ext}`;

  await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
p = Path("/work/sb_inspect")
if p.exists():
    shutil.rmtree(p)
p.mkdir(parents=True, exist_ok=True)
`);

  pyodide.FS.writeFile(inPath, inputBytes);
  pyodide.globals.set('_HIMOROGI_SB_IN', inPath);
  pyodide.globals.set('_HIMOROGI_SB_OV', overridesObj ? JSON.stringify(overridesObj) : '');

  const resJson = await pyodide.runPythonAsync(`
import copy
import json
from pathlib import Path
import glb_io
import convert_springbone
import himorogi_overrides

in_p = Path(_HIMOROGI_SB_IN)
if glb_io.is_glb_path(in_p):
    parsed = glb_io.read_glb_file(in_p)
    gltf = copy.deepcopy(dict(parsed.gltf))
else:
    gltf = json.loads(in_p.read_text(encoding="utf-8"))

ov_dict = json.loads(_HIMOROGI_SB_OV) if _HIMOROGI_SB_OV else None
ov_validation = None
if ov_dict is not None:
    try:
        ov_validation = himorogi_overrides.validate_overrides(ov_dict)
    except Exception as exc:
        ov_validation = {"valid": False, "error": f"{type(exc).__name__}: {exc}"}
        ov_dict = None

exts = gltf.get("extensions") if isinstance(gltf.get("extensions"), dict) else {}
vrm_version = "1.0" if "VRMC_vrm" in exts else ("0.x" if "VRM" in exts else "none")

# Resolve humanoid bone mapping (VRM 1.0 or VRM 0.x)
node_to_humanoid = {}
if isinstance(exts.get("VRMC_vrm"), dict):
    hb = (exts["VRMC_vrm"].get("humanoid") or {}).get("humanBones") or {}
    if isinstance(hb, dict):
        for bname, binfo in hb.items():
            if isinstance(binfo, dict) and isinstance(binfo.get("node"), int):
                node_to_humanoid[int(binfo["node"])] = str(bname)
elif isinstance(exts.get("VRM"), dict):
    hb_list = (exts["VRM"].get("humanoid") or {}).get("humanBones") or []
    if isinstance(hb_list, list):
        for entry in hb_list:
            if isinstance(entry, dict) and isinstance(entry.get("node"), int) and entry.get("bone"):
                node_to_humanoid[int(entry["node"])] = str(entry["bone"])

# Build full glTF node hierarchy
raw_nodes = gltf.get("nodes") if isinstance(gltf.get("nodes"), list) else []
parent_map = {}
for idx, n in enumerate(raw_nodes):
    if isinstance(n, dict) and isinstance(n.get("children"), list):
        for ch in n["children"]:
            if isinstance(ch, int) and 0 <= ch < len(raw_nodes):
                parent_map[ch] = idx

nodes_out = []
for idx, n in enumerate(raw_nodes):
    n_dict = n if isinstance(n, dict) else {}
    ch_list = [int(c) for c in (n_dict.get("children") or []) if isinstance(c, int) and 0 <= c < len(raw_nodes)]
    nodes_out.append({
        "index": idx,
        "name": str(n_dict.get("name") or f"node_{idx}"),
        "parent": int(parent_map[idx]) if idx in parent_map else -1,
        "children": ch_list,
        "humanoidBone": node_to_humanoid.get(idx),
        "hasMesh": "mesh" in n_dict,
    })

sb_ext = exts.get("VRMC_springBone") if isinstance(exts.get("VRMC_springBone"), dict) else {}
existing_springs_v1 = sb_ext.get("springs") if isinstance(sb_ext.get("springs"), list) else []
existing_colliders_v1 = sb_ext.get("colliders") if isinstance(sb_ext.get("colliders"), list) else []
existing_cgs_v1 = sb_ext.get("colliderGroups") if isinstance(sb_ext.get("colliderGroups"), list) else []

vrm0_sec = (exts.get("VRM") or {}).get("secondaryAnimation") if isinstance(exts.get("VRM"), dict) else {}
existing_springs_v0 = (vrm0_sec.get("boneGroups") or []) if isinstance(vrm0_sec, dict) else []
existing_cgs_v0 = (vrm0_sec.get("colliderGroups") or []) if isinstance(vrm0_sec, dict) else []

# 1) Authoritative Himorogi core run (unmodified convert_springbone.generate_springbones)
_, core_report = convert_springbone.generate_springbones(
    gltf,
    overrides=ov_dict,
)

# 2) If model already has existing springs (v1 or v0), also inspect on a copy with springs cleared
#    so UI knows Himorogi core's true 7-category classification for those chains without mutating input.
core_report_no_existing = None
if existing_springs_v1 or existing_springs_v0:
    gltf_clean = copy.deepcopy(gltf)
    clean_exts = gltf_clean.get("extensions")
    if isinstance(clean_exts, dict):
        if isinstance(clean_exts.get("VRMC_springBone"), dict):
            clean_exts["VRMC_springBone"]["springs"] = []
        if isinstance(clean_exts.get("VRM"), dict) and isinstance(clean_exts["VRM"].get("secondaryAnimation"), dict):
            clean_exts["VRM"]["secondaryAnimation"]["boneGroups"] = []
    try:
        _, core_report_no_existing = convert_springbone.generate_springbones(
            gltf_clean,
            overrides=ov_dict,
        )
    except Exception:
        core_report_no_existing = None

if isinstance(core_report_no_existing, dict) and "config_used" in core_report_no_existing:
    core_report_no_existing = {k: v for k, v in core_report_no_existing.items() if k != "config_used"}

json.dumps({
    "vrm_version": vrm_version,
    "nodes": nodes_out,
    "existing_springs_v1": len(existing_springs_v1),
    "existing_springs_v0": len(existing_springs_v0),
    "existing_colliders_v1": len(existing_colliders_v1),
    "existing_collider_groups_v1": len(existing_cgs_v1),
    "existing_collider_groups_v0": len(existing_cgs_v0),
    "core_report": core_report,
    "core_report_no_existing": core_report_no_existing,
    "overrides_validation": ov_validation,
}, ensure_ascii=False)
`);

  await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
p = Path("/work/sb_inspect")
if p.exists():
    shutil.rmtree(p)
`);

  const parsed = JSON.parse(String(resJson));
  return {
    inputName,
    vrmVersion: parsed.vrm_version,
    nodes: parsed.nodes || [],
    existingSpringsV1: parsed.existing_springs_v1 || 0,
    existingSpringsV0: parsed.existing_springs_v0 || 0,
    existingCollidersV1: parsed.existing_colliders_v1 || 0,
    existingColliderGroupsV1: parsed.existing_collider_groups_v1 || 0,
    existingColliderGroupsV0: parsed.existing_collider_groups_v0 || 0,
    coreReport: parsed.core_report || null,
    coreReportNoExisting: parsed.core_report_no_existing || null,
    overridesValidation: parsed.overrides_validation || null,
    cachedBoot: cached,
    bootStats: initStats,
    execMs: Math.round(performance.now() - tExecStart),
    totalMs: Math.round(performance.now() - tStart),
  };
}

async function applySpringBoneOverridesInWorker(
  inputName,
  inputBytes,
  overridesObj,
  replaceExistingSprings = false,
  runAutoVerify = true
) {
  const tStart = performance.now();
  const { pyodide, bootStats: initStats, cached } = await ensurePyodideReady();
  postStatus('springbone-apply', `上書き JSON を適用して SpringBone を再生成中 (${inputName})...`);
  const tExecStart = performance.now();

  const ext = getSafeExtension(inputName);
  const workDir = '/work/sb_apply';
  const inPath = `${workDir}/input${ext}`;
  const outPath = `${workDir}/output${ext}`;
  const sbReportJsonPath = `${workDir}/springbone_report.json`;
  const sbReportTextPath = `${workDir}/springbone_report.txt`;
  const verifyJsonPath = `${workDir}/verify_report.json`;
  const verifyTextPath = `${workDir}/verify_report.txt`;

  await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
p = Path("/work/sb_apply")
if p.exists():
    shutil.rmtree(p)
p.mkdir(parents=True, exist_ok=True)
`);

  pyodide.FS.writeFile(inPath, inputBytes);
  pyodide.globals.set('_HIMOROGI_SBA_IN', inPath);
  pyodide.globals.set('_HIMOROGI_SBA_OUT', outPath);
  pyodide.globals.set('_HIMOROGI_SBA_OV', JSON.stringify(overridesObj || { schema_version: 1 }));
  pyodide.globals.set('_HIMOROGI_SBA_REPLACE', Boolean(replaceExistingSprings));
  pyodide.globals.set('_HIMOROGI_SBA_VERIFY', Boolean(runAutoVerify));
  pyodide.globals.set('_HIMOROGI_SBA_REP_JSON', sbReportJsonPath);
  pyodide.globals.set('_HIMOROGI_SBA_REP_TXT', sbReportTextPath);
  pyodide.globals.set('_HIMOROGI_SBA_VER_JSON', verifyJsonPath);
  pyodide.globals.set('_HIMOROGI_SBA_VER_TXT', verifyTextPath);

  const metaJson = await pyodide.runPythonAsync(`
import copy
import json
from pathlib import Path
import glb_io
import convert_springbone
import himorogi_overrides
import vrm_output_verify

in_p = Path(_HIMOROGI_SBA_IN)
out_p = Path(_HIMOROGI_SBA_OUT)
ov_dict = json.loads(_HIMOROGI_SBA_OV)

ov_validation = himorogi_overrides.validate_overrides(ov_dict)

is_glb = glb_io.is_glb_path(in_p)
bin_chunk = None
unknown_chunks = []
if is_glb:
    parsed = glb_io.read_glb_file(in_p)
    gltf = copy.deepcopy(dict(parsed.gltf))
    bin_chunk = parsed.bin_chunk
    unknown_chunks = [dict(c) for c in parsed.unknown_chunks]
else:
    gltf = json.loads(in_p.read_text(encoding="utf-8"))

replaced_count = 0
if _HIMOROGI_SBA_REPLACE:
    sb_ext = (gltf.get("extensions") or {}).get("VRMC_springBone")
    if isinstance(sb_ext, dict) and isinstance(sb_ext.get("springs"), list):
        replaced_count = len(sb_ext["springs"])
        sb_ext["springs"] = []

out_gltf, sb_report = convert_springbone.generate_springbones(
    gltf,
    overrides=ov_dict,
)
if unknown_chunks:
    sb_report = dict(sb_report)
    sb_report["glb_unknown_chunks"] = unknown_chunks

if is_glb:
    glb_io.write_glb_file(out_p, out_gltf, bin_chunk)
else:
    out_p.write_text(json.dumps(out_gltf, indent=2, ensure_ascii=False) + "\\n", encoding="utf-8")

Path(_HIMOROGI_SBA_REP_JSON).write_text(
    json.dumps(sb_report, indent=2, ensure_ascii=False) + "\\n",
    encoding="utf-8",
)
Path(_HIMOROGI_SBA_REP_TXT).write_text(
    convert_springbone.format_springbone_report_text(sb_report),
    encoding="utf-8",
)

verify_ran = False
verify_error = None
if _HIMOROGI_SBA_VERIFY and out_p.is_file():
    try:
        vrm_output_verify.verify_file(
            out_p,
            json_output_path=_HIMOROGI_SBA_VER_JSON,
            text_output_path=_HIMOROGI_SBA_VER_TXT,
        )
        verify_ran = True
    except Exception as exc:
        verify_error = f"{type(exc).__name__}: {exc}"

json.dumps({
    "output_exists": out_p.is_file(),
    "replaced_existing_springs": replaced_count,
    "verify_ran": verify_ran,
    "verify_error": verify_error,
    "validation": ov_validation,
}, ensure_ascii=False)
`);

  const meta = JSON.parse(String(metaJson));
  const springboneReportJson = pyodide.FS.readFile(sbReportJsonPath, { encoding: 'utf8' });
  const springboneReportText = pyodide.FS.readFile(sbReportTextPath, { encoding: 'utf8' });
  let verifyReportJson = null;
  let verifyReportText = null;
  if (meta.verify_ran) {
    verifyReportJson = pyodide.FS.readFile(verifyJsonPath, { encoding: 'utf8' });
    verifyReportText = pyodide.FS.readFile(verifyTextPath, { encoding: 'utf8' });
  }
  const outputBytes = meta.output_exists ? copyFsFileBytes(pyodide.FS, outPath) : null;

  await pyodide.runPythonAsync(`
import shutil
from pathlib import Path
p = Path("/work/sb_apply")
if p.exists():
    shutil.rmtree(p)
`);

  return {
    inputName,
    outputExt: ext,
    outputProduced: Boolean(meta.output_exists && outputBytes),
    outputBytes,
    outputByteLength: outputBytes ? outputBytes.byteLength : 0,
    replacedExistingSprings: meta.replaced_existing_springs || 0,
    springboneReportJson,
    springboneReportText,
    verifyRan: meta.verify_ran,
    verifyError: meta.verify_error,
    verifyReportJson,
    verifyReportText,
    validation: meta.validation,
    cachedBoot: cached,
    bootStats: initStats,
    execMs: Math.round(performance.now() - tExecStart),
    totalMs: Math.round(performance.now() - tStart),
  };
}

// ============================================================================
// Worker Message Router
// ============================================================================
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

    if (type === 'pmx-terms-gate') {
      const pmxBytes = msg.pmxBytes instanceof Uint8Array
        ? msg.pmxBytes
        : new Uint8Array(msg.pmxBuffer);
      const bundled = (msg.bundledFiles || []).map((f) => ({
        path: f.path,
        name: f.name,
        bytes: f.bytes instanceof Uint8Array ? f.bytes : new Uint8Array(f.buffer),
      }));
      const res = await runPmxTermsGate(
        msg.pmxPath || 'model.pmx',
        pmxBytes,
        bundled,
        msg.dictionaryText || null,
        msg.dictionaryName || null
      );
      self.postMessage({
        type: 'pmx-terms-gate-done',
        id,
        ...res,
      });
      return;
    }

    if (type === 'convert-pmx') {
      const res = await convertPmx(
        msg.pmxPath || 'model.pmx',
        msg.pmxBytes,
        msg.files || [],
        msg.resourceBaseUrl || null
      );
      self.postMessage({ type: 'convert-pmx-done', id, ...res }, [res.outputBytes.buffer]);
      return;
    }

    if (type === 'pmx-terms-dict-link') {
      const res = await runPmxTermsDictLink(
        msg.gateResultJson || msg.gateResult,
        msg.dictionaryText || null,
        msg.dictionaryName || null
      );
      self.postMessage({
        type: 'pmx-terms-dict-link-done',
        id,
        ...res,
      });
      return;
    }

    if (type === 'pmx-terms-dict-link-demo') {
      const res = await runPmxTermsDictLinkDemo(
        msg.dictionaryText || null,
        msg.dictionaryName || null
      );
      self.postMessage({
        type: 'pmx-terms-dict-link-done',
        id,
        ...res,
      });
      return;
    }

    if (type === 'run-pipeline') {
      const inputBytes = msg.inputBytes instanceof Uint8Array
        ? msg.inputBytes
        : new Uint8Array(msg.inputBuffer);
      const res = await runPipelineAndVerify(
        msg.inputName || 'input.vrm',
        inputBytes,
        msg.presetName || 'default',
        msg.overridesObj || null,
        Boolean(msg.replaceExistingSprings)
      );
      const transferables = res.outputBytes ? [res.outputBytes.buffer] : [];
      self.postMessage(
        {
          type: 'run-pipeline-done',
          id,
          ...res,
        },
        transferables
      );
      return;
    }

    if (type === 'run-stage') {
      const inputBytes = msg.inputBytes instanceof Uint8Array
        ? msg.inputBytes
        : new Uint8Array(msg.inputBuffer);
      const res = await runSingleStage(
        msg.stageName,
        msg.stageOptions || {},
        msg.inputName || 'input.vrm',
        inputBytes,
        msg.runAutoVerify !== false
      );
      const transferables = res.outputBytes ? [res.outputBytes.buffer] : [];
      self.postMessage(
        {
          type: 'run-stage-done',
          id,
          ...res,
        },
        transferables
      );
      return;
    }

    if (type === 'run-batch') {
      const normFiles = (msg.files || []).map((f) => ({
        relativePath: f.relativePath || f.name,
        name: f.name,
        bytes: f.bytes instanceof Uint8Array ? f.bytes : new Uint8Array(f.buffer),
      }));
      const res = await runBatchExecution(id, {
        ...msg,
        files: normFiles,
      });
      const transferables = [];
      for (const o of res.outputs || []) {
        if (o.outputBytes && o.outputBytes.buffer) {
          transferables.push(o.outputBytes.buffer);
        }
      }
      self.postMessage(
        {
          type: 'run-batch-done',
          id,
          ...res,
        },
        transferables
      );
      return;
    }

    if (type === 'validate-overrides') {
      const res = await validateOverridesInWorker(msg.overridesInput ?? msg.overridesObj);
      self.postMessage({
        type: 'validate-overrides-done',
        id,
        ...res,
      });
      return;
    }

    if (type === 'inspect-springbone') {
      const inputBytes = msg.inputBytes instanceof Uint8Array
        ? msg.inputBytes
        : new Uint8Array(msg.inputBuffer);
      const res = await inspectSpringBoneInWorker(
        msg.inputName || 'input.vrm',
        inputBytes,
        msg.overridesObj || null
      );
      self.postMessage({
        type: 'inspect-springbone-done',
        id,
        ...res,
      });
      return;
    }

    if (type === 'apply-springbone-overrides') {
      const inputBytes = msg.inputBytes instanceof Uint8Array
        ? msg.inputBytes
        : new Uint8Array(msg.inputBuffer);
      const res = await applySpringBoneOverridesInWorker(
        msg.inputName || 'input.vrm',
        inputBytes,
        msg.overridesObj || { schema_version: 1 },
        Boolean(msg.replaceExistingSprings),
        msg.runAutoVerify !== false
      );
      const transferables = res.outputBytes ? [res.outputBytes.buffer] : [];
      self.postMessage(
        {
          type: 'apply-springbone-overrides-done',
          id,
          ...res,
        },
        transferables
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