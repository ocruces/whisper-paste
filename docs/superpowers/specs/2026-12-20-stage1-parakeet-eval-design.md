# Stage 1 — Phase 1A: Parakeet TDT 0.6B v3 INT8 Isolated Benchmark Design

**Status:** Autonomous Phase 1A execution (no Phase 1B integration until Go/No-Go review)
**Branch:** `feat/stage1-parakeet-eval` (off `origin/main` at `0b51586`)

## Goal

Evaluate NVIDIA Parakeet TDT 0.6B v3 INT8 (`nemo-parakeet-tdt-0.6b-v3`) via `onnx-asr` (CPU execution provider) on the reference Intel Core i7-8550U hardware (4c/8t, 15W, AVX2, Python 3.11.9) against the measured Step 0 `faster-whisper` baseline, using an isolated dev-only benchmark and venv without changing any runtime or packaging code.

## Go/No-Go Gates (vs Step 0 Baseline)

| Metric | Step 0 Baseline | Phase 1A Gate |
| --- | --- | --- |
| ES WER | `5.0%` (`small beam=5`, `--lang es`) | `<= 5.0%` |
| EN WER | `1.3%` (`small beam=5`, `--lang en`) | `<= 1.3%` |
| RTF (auto-detect, no `--lang`) | `0.462` (`small beam=5` combined), `0.280` (`es`) | `<= 0.15` |
| Peak / Post-Unload RAM | `415-420 MB` peak -> `110-113 MB` post-unload (`small`) | Report vs `small`; verify ONNX Runtime memory is reclaimed after `del model; gc.collect()` |

## Non-Goals (Phase 1A)

- No edits to `whisper_paste/`, `pyproject.toml`, `.venv`, `requirements-build.txt`, `scripts/build.ps1`, `packaging/whisper-paste.spec`, or gitignored `whisper-paste.ini`.
- No commit or push before user review.
- No touching `codex/whisper-paste-runtime-architecture` or pre-existing untracked files.

## Design

### 1. `scripts/benchmark_parakeet.py` (dev-only standalone script)

- Reuses pure helpers from sibling `scripts/benchmark_whisper.py` (`Clip`, `load_wav`, `discover_clips`, `load_references`, `reference_for`, `normalize_text`, `word_edits`, `compute_wer`, `percentile`, `get_process_memory_mb`, `_working_set`) so audio loading/resampling, Spanish-safe normalization, micro-averaged WER, percentile interpolation, and Win32 `K32GetProcessMemoryInfo` sampling are identical to Step 0.
- Lazy optional imports: `onnx_asr`, `onnxruntime`, and `huggingface_hub` are imported only inside factory/resolver/system helpers so unit tests run in `.venv` without `onnx-asr` installed.
- Pre-resolution before timing: `resolve_model(name, quantization)` resolves local directories directly or pre-fetches model files into disk cache (without constructing an ONNX Runtime session) before `idle_ram_mb` is sampled and before the `cold_load_s` clock starts. Prep time is printed to stderr separately.
- Configurable parameters:
  - `--clips PATH...` (required), `--refs PATH`
  - `--models NAME...` (default: `["nemo-parakeet-tdt-0.6b-v3"]`)
  - `--quantization` (default: `"int8"`)
  - `--pad-ms N...` (default: `[0]`; prepends `round(16000 * pad_ms / 1000)` float32 zeros before inference; RTF denominator remains the **original unpadded** `clip.duration_s`)
  - `--cpu-threads N` (default: `0` = library default; `> 0` configures `onnxruntime.SessionOptions().intra_op_num_threads = N`, `inter_op_num_threads = 1`)
  - `--runs N` (default: `3`; 1 untimed warm-up per clip before `runs` timed runs)
  - `--json-out PATH`, `--include-transcripts` (off by default for privacy-safe reports)
- Artifact & dependency inspection:
  - `inspect_artifacts(model_dir)` returns sorted file entries (`name`, `size_bytes`, `sha256`) and repo/revision metadata when detectable, supporting Phase 1B pinned SHA-256 manifest design.
  - `collect_dependencies(root_package="onnx-asr")` walks `importlib.metadata` requirements breadth-first (cycle-safe) to report installed package name, version, and license summary for Phase 1B packaging and CC-BY-4.0 attribution planning.
- Memory reclamation check: calls `del model; gc.collect()` after each config and records `idle_ram_mb`, `loaded_ram_mb`, `peak_ram_mb`, and `post_unload_ram_mb`.
- Aligned table output with columns: `Model`, `Quant`, `Pad (ms)`, `Threads`, `Cold Load (s)`, `Warm p50 (s)`, `Warm p95 (s)`, `RTF`, `Idle MB`, `Peak MB`, `Post-Unload MB`, `WER`.

### 2. Tests

- `tests/test_benchmark_parakeet.py`: deterministic unit tests with injected fakes (no network, no `onnx-asr` required).
- `tests/test_packaging.py`: add exclusion test confirming `scripts/benchmark_parakeet.py` is dev-only (not referenced in `whisper-paste.spec`, `build.ps1`, `pyproject.toml`, or `whisper_paste/*.py`).

### 3. Real Hardware Evaluation Plan

- Create isolated Windows Python 3.11 venv at `build/parakeet-eval-venv` (gitignored).
- Install `onnx-asr[cpu,hub]` there (leave `.venv` untouched).
- Run `scripts/benchmark_parakeet.py` against:
  - `C:\Users\ocruc\AppData\Local\Temp\whisper-paste-bench\en` (`en\refs.json`)
  - `C:\Users\ocruc\AppData\Local\Temp\whisper-paste-bench\es` (`es\refs.json`)
  - Combined `en` + `es` (`refs.json`)
  - Short `<4s` EN & ES clips in `%TEMP%\whisper-paste-bench\short\` comparing `--pad-ms 0` vs `--pad-ms 500`.
- Capture exact downloaded repo, revision, filenames, sizes, SHA-256 hashes, and transitive dependency tree.
