# Step 0: Low-Resource CPU Tuning & Benchmarking Prep — Design Spec

**Date:** 2026-12-20
**Branch:** `feat/step0-low-resource-tuning` (branched off `main`)
**Status:** Draft — awaiting approval

## Problem & Motivation

`whisper-paste` works well on modern laptops with default settings (`small`, `beam_size=5`, startup preload, stay-loaded in RAM). Before Stage 1 (evaluating NVIDIA Parakeet TDT 0.6B v3 INT8 via `onnx-asr`), we need:

1. Opt-in low-resource tuning for older/constrained Windows laptops (reference hardware: Intel Core i7-8550U, 4c/8t 15W, AVX2, no AVX-512, tight RAM) without degrading default UX or Spanish/English accuracy on modern laptops.
2. Privacy-safe per-stage timing telemetry in `INFO` logs so real-world bottlenecks (model load vs. transcription vs. refinement vs. paste) are measurable without ever logging transcript text.
3. A standalone dev-only Windows benchmark script to capture an objective `faster-whisper` (`small` and `base`, `beam_size=1` vs `5`) baseline on EN/ES `.wav` clips before comparing Stage 1 candidates.

## Goals

1. **Configurable `beam_size`** (default `5` preserved):
   - Expose via `--beam-size N` CLI flag and `beam_size = N` in `whisper-paste.ini` (and `packaging/whisper-paste.ini`).
   - Preserve `built-in defaults < ini < CLI` precedence and `default=None` argparse pattern.
   - Non-blocking validation on both ini and CLI: invalid values (non-integer, `< 1`, empty) warn and fall back to `5` (`config.DEFAULT_BEAM_SIZE`).
   - Document `beam_size = 1` as recommended for older/slower CPUs in `packaging/whisper-paste.ini` and `README.md`.
2. **Configurable Low-RAM Model Lifecycle** (current default behavior preserved: `preload = true`, `idle_unload_minutes = 0`):
   - `preload` (`config.PRELOAD_MODEL = True`): ini `preload = true/false`, CLI `--preload` / `--no-preload` (`argparse.BooleanOptionalAction`, `default=None`).
     - When `False`, skip startup preload (tray starts directly in Ready state; Ollama probe still runs in background when `--refine` is enabled).
     - When recording starts (`on_hotkey` idle -> recording) and low-RAM mode is active (`not config.PRELOAD_MODEL or config.IDLE_UNLOAD_MINUTES > 0`) and the model is neither loaded nor currently loading, spawn a daemon thread to run `transcriber.load()` overlapping speech with model loading (serialized safely via `_model_lock`).
   - `idle_unload_minutes` (`config.IDLE_UNLOAD_MINUTES = 0`, default off): ini `idle_unload_minutes = N`, CLI `--idle-unload N` (`default=None`).
     - Accepts non-negative finite numbers (`>= 0`; `0` disables unloading). Invalid/negative/NaN/inf values warn and fall back to `0` (`config.DEFAULT_IDLE_UNLOAD_MINUTES`).
     - Safely unloads the model after `N` minutes of inactivity without racing active recording, transcription, startup preload, or shutdown, and cleans up timers cleanly on `_shutdown()`.
3. **Privacy-Safe Stage Timing Logs**:
   - Log per-stage durations at `INFO` level for model load, transcription, optional refinement, and paste, using durations (`%.2fs`) and character counts (`%d chars`) only — never transcript text.
4. **Dev-Only Windows Benchmark Script (`scripts/benchmark_whisper.py`)**:
   - Excluded from portable ZIP builds and wheel packaging.
   - Zero new runtime or dev dependencies (stdlib + `numpy` + `faster_whisper` + existing `whisper_paste` model resolution; RAM measured via Win32 `K32GetProcessMemoryInfo` / `ctypes`).
   - Benchmarks `faster-whisper` (`small` and `base`, `beam_size=1` vs `5` by default) on user-provided `.wav` clips (EN & ES), reporting cold load time, warm latency (median & p95, plus RTF), idle/loaded/peak/post-unload RAM, optional normalized WER when reference transcripts are supplied, and optional JSON export.

## Non-Goals

- Changing default `WHISPER_MODEL` (`small`), `BEAM_SIZE` (`5`), `PRELOAD_MODEL` (`True`), or `IDLE_UNLOAD_MINUTES` (`0`).
- Introducing `onnx-asr` / Parakeet TDT (that is Stage 1).
- Adding new packages to `pyproject.toml` or `requirements-build.txt`.
- Changing `whisper.cpp` GPU behavior, clipboard paste semantics, hotkey registration, or `CLAUDE.md -> AGENTS.md` symlink.
- Modifying `main`, `codex/whisper-paste-runtime-architecture`, its untracked files, or the user's gitignored root `whisper-paste.ini`.

## Architecture & Detailed Design

### 1. Configuration (`whisper_paste/config.py`)

Add module-level globals (mutated at startup before call-time reads, per `AGENTS.md`):

- `DEFAULT_BEAM_SIZE = 5`
- `BEAM_SIZE = DEFAULT_BEAM_SIZE`
- `PRELOAD_MODEL = True`
- `DEFAULT_IDLE_UNLOAD_MINUTES = 0`
- `IDLE_UNLOAD_MINUTES = DEFAULT_IDLE_UNLOAD_MINUTES`

### 2. Settings File (`whisper_paste/settings.py` & `packaging/whisper-paste.ini`)

Add three keys to `settings._KEYS` (total 10 keys):

| Ini Key | Config Attribute | Parser | Invalid Handling |
|---------|------------------|--------|------------------|
| `beam_size` | `BEAM_SIZE` | `parse_beam_size`: strict integer `>= 1` | Warning in `SettingsResult.warnings`; keeps default `5` |
| `preload` | `PRELOAD_MODEL` | `_parse_bool` (existing) | Warning in `SettingsResult.warnings`; keeps default `True` |
| `idle_unload_minutes` | `IDLE_UNLOAD_MINUTES` | `parse_idle_unload_minutes`: finite float `>= 0` (rejects bool-like/non-numeric/negative/NaN/inf/empty) | Warning in `SettingsResult.warnings`; keeps default `0` |

Expose `parse_beam_size` and `parse_idle_unload_minutes` (raising `ValueError` / `_Invalid`) so `app._apply_args` reuses the exact same validation rules for CLI flags.

Update `packaging/whisper-paste.ini` (pure ASCII, no BOM, CRLF, all entries commented out) to document `;beam_size = 5` (recommending `1` for older/slower CPUs), `;preload = true`, and `;idle_unload_minutes = 0`. Update `SETTINGS_KEYS` in `tests/test_packaging.py` so both `test_packaging.py` and `test_settings.py` stay synchronized.

### 3. CLI Parsing & Precedence (`whisper_paste/app.py`)

In `_build_parser()` (every flag carries `default=None` so absent flags never overwrite ini values):

- `--beam-size N` (`type=str`, `default=None`, `metavar="N"`)
- `--preload` / `--no-preload` (`action=argparse.BooleanOptionalAction`, `default=None`)
- `--idle-unload N` (`type=str`, `default=None`, `metavar="MINUTES"`)

In `_apply_args(args, warnings=None)`:

- `args.preload is not None` -> `config.PRELOAD_MODEL = args.preload`.
- `args.beam_size is not None` -> parse with `settings.parse_beam_size`:
  - Valid -> `config.BEAM_SIZE = parsed`.
  - Invalid -> `config.BEAM_SIZE = config.DEFAULT_BEAM_SIZE` (`5`), record warning into `warnings` list (or log via `logger.warning` if `warnings is None`).
- `args.idle_unload is not None` -> parse with `settings.parse_idle_unload_minutes`:
  - Valid -> `config.IDLE_UNLOAD_MINUTES = parsed`.
  - Invalid -> `config.IDLE_UNLOAD_MINUTES = config.DEFAULT_IDLE_UNLOAD_MINUTES` (`0`), record warning into `warnings` list (or log via `logger.warning` if `warnings is None`).

`_configure(argv=None)` passes `result.warnings` into `_apply_args(args, warnings=result.warnings)`, so CLI validation warnings are emitted by `_report_settings(result)` **after** `_setup_logging()` configures the rotating file handler — and never trigger a modal error dialog or block startup.

### 4. Thread-Safe Model Lifecycle (`whisper_paste/transcriber.py`)

Current `_get_model()` uses an unlocked fast-path (`if _model is not None: return _model`), which becomes a TOCTOU race once `unload()` can reset `_model = None`. Furthermore, `transcribe()` previously read module global `_backend` outside `_model_lock`.

Updated design:

- State guarded by `_model_lock`:
  - `_model = None`
  - `_backend = None`
  - `_in_use = 0` (count of active `transcribe()` executions)
  - `_loading = False` (true while `_load_model_locked()` is loading weights)
- `is_loaded() -> bool`: lock-free atomic reference check (`return _model is not None`).
- `is_loading() -> bool`: lock-free bool read (`return _loading`).
- `_load_model_locked() -> float`: assumes `_model_lock` is held and `_model is None`. Sets `_loading = True` in `try ... finally: _loading = False`, times model construction with `time.perf_counter()`, logs `INFO` with backend and elapsed seconds (`%.2fs`), and returns elapsed seconds. Preserves the frozen `--gpu` guard before `pywhispercpp` import and manifest-backed `_resolve_faster_whisper_model()`.
- `load() -> float`: acquires `_model_lock`; if `_model is None`, returns `_load_model_locked()`, else returns `0.0`.
- `_get_model()`: acquires `_model_lock`; if `_model is None`, calls `_load_model_locked()`; returns `_model` (preserves compatibility with existing unit tests).
- `transcribe(audio) -> str`:
  1. Under `_model_lock`: if `_model is None`, call `_load_model_locked()`; capture local `(model, backend) = (_model, _backend)` and increment `_in_use += 1`.
  2. Outside `_model_lock`, inside `try ... finally`: run inference using local `model` and `backend` (reading `config.BEAM_SIZE` and `config.WHISPER_LANGUAGE` at call time).
  3. In `finally`, under `_model_lock`: decrement `_in_use -= 1`.
- `unload(can_unload=None) -> bool`:
  1. Under `_model_lock`: if `_model is None` or `_in_use > 0`, return `False`. If `can_unload is not None and not can_unload()`, return `False`. Capture `old_model = _model`, set `_model = None`, `_backend = None`.
  2. Outside `_model_lock`: `del old_model`, `gc.collect()`, log `INFO` `"Whisper model unloaded."`, return `True`.
- `preload()`: calls `load()`, then runs the 8000-sample zero-array warm-up via `transcribe()` (swallowing/logging warm-up errors as before).

**Lock ordering invariant:** `_model_lock` may call `can_unload()` (which acquires `_state_lock`), and no caller holding `_state_lock` ever acquires `_model_lock` (`is_loaded()` and `is_loading()` are lock-free). Deadlock is structurally impossible.

### 5. App State Machine, Async Load & Idle Unload (`whisper_paste/app.py`)

New module state (guarded by `_state_lock`):

- `_idle_timer = None`
- `_idle_generation = 0`

Helpers:

- `_cancel_idle_timer()` (called under `_state_lock`): increments `_idle_generation`, cancels and clears `_idle_timer`.
- `_arm_idle_timer()` (called under `_state_lock`): cancels any prior idle timer; if `config.IDLE_UNLOAD_MINUTES > 0` and not `_shutting_down`, creates a daemon `threading.Timer(config.IDLE_UNLOAD_MINUTES * 60.0, _on_idle_timeout, args=(_idle_generation,))`, stores it in `_idle_timer`, and starts it.
- `_is_idle_for_generation(generation) -> bool`: under `_state_lock`, returns `generation == _idle_generation and not _shutting_down and not processing and not recorder.is_recording`.
- `_on_idle_timeout(generation)`:
  1. Under `_state_lock`: if `generation != _idle_generation`, return; clear `_idle_timer = None`; if `_shutting_down or processing or recorder.is_recording`, return.
  2. Outside `_state_lock`: call `transcriber.unload(can_unload=lambda: _is_idle_for_generation(generation))` wrapped in `try/except` so an exception never escapes the timer thread.
- `_load_model_async()`: calls `transcriber.load()` inside `try/except`, logging elapsed time on success (when `elapsed > 0`) and `logger.exception` on failure (transcription will retry/surface error in tray tooltip).
- `_probe_ollama()`: extracted from `_preload_model()` so both `preload=True` and `preload=False` + `--refine` run the startup Ollama probe.

Transitions:

- **Startup (`main()`):**
  - Log effective startup config (`model`, `beam_size`, `preload`, `idle_unload_minutes`, `output`).
  - If `config.PRELOAD_MODEL` is `True`: keep current behavior (`_startup_title = f"{_label()} — Loading model…"` and spawn `_preload_model`). When `_preload_model` succeeds, arm `_idle_timer` under `_state_lock` if idle and `IDLE_UNLOAD_MINUTES > 0`.
  - If `config.PRELOAD_MODEL` is `False`: set `_startup_title = _idle_title()` directly without calling `transcriber.preload()`. If `config.USE_REFINER`, spawn a daemon thread running `_probe_ollama()`.
- **Recording start (`on_hotkey()` idle -> recording):**
  - Under `_state_lock`, after `recorder.start()` succeeds:
    - `_cancel_idle_timer()`
    - `_start_record_timer()`
    - `update_tray("recording")`
    - If `(not config.PRELOAD_MODEL or config.IDLE_UNLOAD_MINUTES > 0) and not transcriber.is_loaded() and not transcriber.is_loading()`: spawn daemon thread running `_load_model_async()`.
  - If `recorder.start()` raises: leave idle state and existing timers untouched (no async model load spawned).
- **Recording stop (`_begin_processing()`):**
  - Under `_state_lock`: `processing = True`, `_cancel_record_timer()`, `_cancel_idle_timer()`, `update_tray("processing")`, spawn `process_recording`.
- **Processing completion (`process_recording()`):**
  - In `finally:` under `_state_lock`: `processing = False`; if `config.IDLE_UNLOAD_MINUTES > 0 and not _shutting_down`: `_arm_idle_timer()`.
- **Shutdown (`_shutdown()`):**
  - Under `_state_lock`: if `_shutting_down`, return; set `_shutting_down = True`; `_cancel_record_timer()`; `_cancel_idle_timer()`.
  - Outside `_state_lock`: unhook keyboard and stop tray icon (preserving idempotency and non-raising guarantees).

### 6. Privacy-Safe Stage Timing Logs

- `transcriber.py` (`INFO`):
  - `"faster-whisper model loaded in %.2fs."` / `"whisper.cpp model loaded in %.2fs."`
  - `"Whisper model unloaded."`
- `app.py` (`INFO`, never containing transcript text; transcript text stays `DEBUG`-only):
  - Startup preload: `"Model preloaded and ready in %.2fs."`
  - Async load on recording start: `"Async model load finished in %.2fs."` (only when load actually ran)
  - Transcription: `"Transcript ready (%d chars, %.2fs)."`
  - Optional refinement: `"Refined transcript (%d chars, %.2fs)."`
  - Paste: `"Text pasted (%d chars, %.2fs)."`
  - Pipeline summary: `"Pipeline timing: transcribe=%.2fs, refine=%s, paste=%.2fs, total=%.2fs (%d chars)."` (`refine=%.2fs` when enabled, `skipped` when disabled).

### 7. Local Windows Benchmark Script (`scripts/benchmark_whisper.py`)

Standalone dev-only script (never imported by `whisper_paste`, excluded from PyInstaller spec and setuptools package).

- **CLI flags:**
  - `--clips PATH [PATH ...]` (required): `.wav` file(s) and/or directory(ies) scanned for `*.wav` (sorted).
  - `--models NAME [NAME ...]` (default: `small base`).
  - `--beam-sizes N [N ...]` (default: `1 5`).
  - `--lang CODE` (default: `None` / auto-detect; accepts `auto` as alias for `None`).
  - `--refs PATH` (optional): either a `.json` file mapping clip filename or stem to reference text, or a directory containing `<stem>.txt` reference files.
  - `--runs N` (default: `5`): timed warm runs per clip per configuration (preceded by 1 untimed warmup run).
  - `--compute-type TYPE` (default: `int8`).
  - `--cpu-threads N` (default: `0`, CTranslate2 default).
  - `--vad` / `--no-vad` (`BooleanOptionalAction`, default: `True` to match WhisperPaste).
  - `--json-out PATH` (optional): write full structured JSON benchmark report.
- **Audio loading (`load_wav`):**
  - Reads PCM WAV via stdlib `wave` (`sampwidth` 1, 2, or 4 bytes), converts to float32 in `[-1.0, 1.0]`, downmixes multi-channel to mono by channel mean, and linearly resamples to 16 kHz via `numpy.interp` if sample rate != 16000 Hz (logging a warning when resampling).
- **Model resolution:**
  - Resolves local directories directly or named models through `whisper_paste.model_cache.ensure_model(name)` so benchmarks share the verified local cache.
- **Memory sampling (`get_process_memory_mb`):**
  - On Windows (`sys.platform == "win32"`): calls `kernel32.K32GetProcessMemoryInfo` with `PROCESS_MEMORY_COUNTERS_EX` via `ctypes` to return `working_set_mb`, `peak_working_set_mb`, and `private_mb`.
  - Samples idle RAM (before load, after `gc.collect()`), loaded RAM (after load), peak working set across runs (max sampled `working_set_mb` during that config), and post-unload RAM (after `del model; gc.collect()`).
- **WER calculation (`normalize_text`, `compute_wer`):**
  - Unicode NFKC normalization, lowercase, strips punctuation while preserving Unicode word characters (including Spanish `á, é, í, ó, ú, ñ, ü`), standard dynamic-programming word-level Levenshtein distance. Reports micro-averaged WER (`total_edits / total_ref_words`) across clips with references.
- **Latency stats (`percentile`):**
  - Linear-interpolated p50 (median) and p95 across warm runs, plus median RTF (`median_latency / clip_duration`).
- **Output:**
  - Prints hardware/config summary and aligned table (`Model | Beam | Cold Load (s) | Warm p50 (s) | Warm p95 (s) | RTF | Idle MB | Peak MB | Post-Unload MB | WER`).

## Invariants & Constraints

- Preserve CRLF line endings on all modified and new files.
- Keep `CLAUDE.md -> AGENTS.md` symlink intact.
- Keep `packaging/whisper-paste.ini` pure ASCII, no BOM, inert (all keys commented out).
- Preserve all `AGENTS.md` invariants: startup config mutation, call-time reads, non-raising tray/hotkey/settings paths, UTF-16 127-unit tooltip cap, no transcript text in `INFO` logs.
- All tests run via Windows Python (`.venv\Scripts\python.exe -m pytest`).

## Verification Plan

1. Unit tests written TDD-first across:
   - `tests/test_cli.py`: `--beam-size`, `--preload`/`--no-preload`, `--idle-unload`, `default=None` non-clobbering, non-blocking invalid-value fallback + warnings.
   - `tests/test_settings.py`: `beam_size`, `preload`, `idle_unload_minutes` parsing, invalid values warn + keep defaults, `defaults < ini < CLI` precedence in both directions, shipped template contract sync.
   - `tests/test_transcriber.py`: `beam_size` forwarded at call time, `load()`, `is_loaded()`, `unload()` + reload, `unload()` refuses while `transcribe()` is in use, concurrent `load()`/`transcribe()`/`unload()` safety, model-load timing log.
   - `tests/test_app_state.py`: `preload=False` skips startup preload (and still probes Ollama when `--refine`), recording start kicks off async load when unloaded in low-RAM mode, idle unload timer armed after preload and processing, cancelled on recording start and `_shutdown()`, stale generation ignored, busy/recording state prevents unload, `_shutdown()` cancels both record and idle timers.
   - `tests/test_logging.py`: stage timing logs (`INFO`) include durations and char counts for transcription, refinement, and paste, and never leak transcript text.
   - `tests/test_packaging.py`: updated `SETTINGS_KEYS` contract + verify `scripts/benchmark_whisper.py` is not referenced/bundled in `whisper-paste.spec` or `build.ps1`.
   - `tests/test_benchmark_whisper.py`: unit tests for `load_wav` (mono/stereo/resample), `normalize_text` (EN + Spanish diacritics), `compute_wer`, `percentile`, `load_references` (JSON + directory), and `benchmark_config` with a fake model factory.
2. Full Windows test suite passes cleanly: `.venv\Scripts\python.exe -m pytest -q`.
3. `git diff` verified for zero CRLF churn, zero stray files, and intact `CLAUDE.md -> AGENTS.md` symlink.
