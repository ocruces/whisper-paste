# Stage 1 — Phase 1A Implementation Plan (TDD)

> **Workflow:** Implement via Claude Opus 5.5 subagent using strict TDD (failing test -> minimal implementation -> passing test). Review independently via Codex GPT-6.3 Astra. Coordinator validates fixes, runs full Windows `pytest`, runs the real i7-8550U benchmark in `build/parakeet-eval-venv`, verifies CRLF and `CLAUDE.md -> AGENTS.md`, and presents Go/No-Go results.

## Scope & Constraints

- Create: `scripts/benchmark_parakeet.py`
- Create: `tests/test_benchmark_parakeet.py`
- Edit: `tests/test_packaging.py` (add `test_parakeet_benchmark_script_is_dev_only_and_never_bundled`)
- Do **not** edit `whisper_paste/`, `pyproject.toml`, `requirements-build.txt`, `.venv`, `packaging/`, or `whisper-paste.ini`.
- Do **not** commit or push.
- Preserve existing line endings on `tests/test_packaging.py` (currently LF on disk after WSL pull); write CRLF on new files `scripts/benchmark_parakeet.py` and `tests/test_benchmark_parakeet.py`.
- Always pass `< /dev/null` when invoking Windows `.exe` from WSL bash.

## Tasks

### Task 1: Packaging exclusion guard (TDD)
1. Add `test_parakeet_benchmark_script_is_dev_only_and_never_bundled` in `tests/test_packaging.py` mirroring `test_benchmark_script_is_dev_only_and_never_bundled`.
2. Run `.venv/Scripts/python.exe -m pytest tests/test_packaging.py -k parakeet_benchmark < /dev/null` — confirm failure (file does not exist yet).

### Task 2: Core helpers & padding (TDD)
1. Write failing tests in `tests/test_benchmark_parakeet.py` for:
   - Module loads cleanly without `onnx_asr` installed.
   - Reused helpers (`load_wav`, `normalize_text`, `word_edits`, `compute_wer`, `percentile`) match `benchmark_whisper`.
   - `pad_audio`: `pad_ms=0` returns equivalent contiguous float32 array; `pad_ms=500` prepends 8000 zeros at 16 kHz; negative `pad_ms` raises `ValueError`.
   - `inspect_artifacts`: sorted filenames, sizes, SHA-256 digests; nonexistent directory returns empty list.
   - `collect_dependencies`: deterministic, cycle-safe dependency walk returning name/version/license dicts (with injectable metadata lookup).
2. Implement minimal code in `scripts/benchmark_parakeet.py` and run pytest until green.

### Task 3: `benchmark_config`, `format_table`, and CLI (TDD)
1. Write failing tests in `tests/test_benchmark_parakeet.py` for:
   - `benchmark_config`:
     - calls `model_resolver` before idle memory sample and before `cold_load_s` timer starts;
     - runs 1 untimed warm-up per clip plus `runs` timed runs;
     - pads audio passed to `model.recognize` when `pad_ms > 0` while computing `rtf_p50` using unpadded `clip.duration_s`;
     - computes micro-averaged WER across clips with references;
     - omits `transcript` by default and includes it only when `include_transcripts=True`;
     - handles `memory_reader` returning `None` and `reference=None`;
     - records `idle_ram_mb`, `loaded_ram_mb`, `peak_ram_mb`, `post_unload_ram_mb` and releases model reference before post-unload read.
   - `format_table`: aligned columns including `Model`, `Quant`, `Pad (ms)`, `Threads`, `Cold Load (s)`, `Warm p50 (s)`, `Warm p95 (s)`, `RTF`, `Idle MB`, `Peak MB`, `Post-Unload MB`, `WER`, displaying `n/a` for `None`.
   - `build_parser`: defaults (`nemo-parakeet-tdt-0.6b-v3`, `quantization="int8"`, `pad_ms=[0]`, `cpu_threads=0`, `runs=3`, `include_transcripts=False`).
   - `main`:
     - rejects invalid `--runs < 1`, negative `--pad-ms`, negative `--cpu-threads`, corrupt/empty WAVs with exit code 2;
     - resolves each unique model once upfront across multiple `--pad-ms` values;
     - writes privacy-safe JSON report (no transcripts unless `--include-transcripts`) containing `system`, `config`, `clips`, `artifacts`, `dependencies`, and `results`.
2. Implement minimal code in `scripts/benchmark_parakeet.py`:
   - `make_model_factory(quantization, cpu_threads)` lazily imports `onnx_asr` and (when `cpu_threads > 0`) `onnxruntime` to configure `SessionOptions(intra_op_num_threads=cpu_threads, inter_op_num_threads=1)`.
   - `resolve_model(name, quantization)` returns `os.path.abspath(name)` for existing directories; otherwise resolves/downloads files via `onnx_asr` / `huggingface_hub` **without** keeping an ONNX Runtime session loaded, returning a dict/object with `model_ref` and `artifact_dir` (and optional `repo_id`/`revision` metadata).
   - `_transcribe(model, audio)` calls `model.recognize(audio, sample_rate=TARGET_RATE)` and normalizes output to stripped `str`.
3. Run `.venv/Scripts/python.exe -m pytest tests/test_benchmark_parakeet.py tests/test_packaging.py -k "parakeet or benchmark" -q < /dev/null` and confirm all pass.

### Task 4: Verification & Review
1. Hand off to Codex GPT-6.3 Astra for independent two-stage review (spec/`AGENTS.md` compliance + Windows/CRLF/fairness/test quality).
2. Coordinator validates & fixes any findings.
3. Coordinator runs full Windows suite `.venv/Scripts/python.exe -m pytest -q < /dev/null`.
4. Coordinator creates `build/parakeet-eval-venv`, installs `onnx-asr[cpu,hub]`, runs EN / ES / combined / short (`--pad-ms 0 500`) benchmarks on i7-8550U, inspects exact HF files/hashes/licenses/deps, verifies CRLF and `CLAUDE.md -> AGENTS.md`, and presents Go/No-Go report.
