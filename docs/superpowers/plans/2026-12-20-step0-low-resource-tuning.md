# Step 0: Low-Resource CPU Tuning & Benchmarking Prep — Implementation Plan

> **For agentic workers:** Follow strict TDD (write failing tests first, verify failure, implement minimal clean code, re-run tests) task-by-task. Preserve CRLF line endings on all modified and created files. Never run Linux `git worktree` commands against `/mnt/c/...`, never break the `CLAUDE.md -> AGENTS.md` symlink, and run all tests via `.venv\Scripts\python.exe -m pytest`.

**Goal:** Add opt-in low-resource CPU/RAM tuning (`beam_size`, `preload`, `idle_unload_minutes`), privacy-safe stage timing logs, and a dev-only Windows `faster-whisper` benchmark script while keeping default behavior and all `AGENTS.md` invariants unchanged.

**Spec:** `docs/superpowers/specs/2026-12-20-step0-low-resource-tuning-design.md`

**Branch:** `feat/step0-low-resource-tuning` (branched off `main`). Do NOT touch `main`, `codex/whisper-paste-runtime-architecture`, its untracked files (`.agents/`, `docs/whisper-paste-runtime.architecture.*`, `skills-lock.json`), or the gitignored root `whisper-paste.ini`.

---

## Global Constraints

- **Defaults unchanged:** `BEAM_SIZE = 5`, `PRELOAD_MODEL = True`, `IDLE_UNLOAD_MINUTES = 0`.
- **Config mutation rule:** `config.py` globals are mutated at startup; all other modules read `config.<ATTR>` at call time via `from whisper_paste import config`.
- **Precedence rule:** `built-in defaults < whisper-paste.ini < CLI flags`. Every optional CLI flag defaults to `None`; `_apply_args` only writes non-`None` values.
- **Non-blocking validation:** Invalid `beam_size` or `idle_unload_minutes` in either ini or CLI warns (logged at `WARNING` after `_setup_logging()`, never modal dialog) and falls back to default (`5` / `0`).
- **Lock ordering:** `_model_lock` -> `_state_lock` (via `can_unload` callback), never reverse. `is_loaded()` and `is_loading()` are lock-free.
- **Privacy logging:** `INFO` logs contain durations (`%.2fs`) and char counts (`%d chars`) only — NEVER transcript text.
- **Packaging contract:** `packaging/whisper-paste.ini` stays pure ASCII, no BOM, CRLF, all keys commented out, matching `settings._KEYS` and `tests/test_packaging.py:SETTINGS_KEYS`. No new dependencies in `pyproject.toml` or `requirements-build.txt`.
- **CRLF discipline:** Every edited and created file uses CRLF (`\r\n`) line endings.
- **No commits or pushes** during implementation — leave working tree clean for independent review and coordinator verification.

---

### Task 1: Config, Settings (`whisper-paste.ini`), and CLI Flags (`beam_size`, `preload`, `idle_unload_minutes`)

**Files:**
- Modify: `whisper_paste/config.py`
- Modify: `whisper_paste/settings.py`
- Modify: `whisper_paste/app.py` (`_build_parser`, `_apply_args`, `_configure`)
- Modify: `packaging/whisper-paste.ini`
- Modify: `tests/test_cli.py`
- Modify: `tests/test_settings.py`
- Modify: `tests/test_packaging.py`

- [ ] **Step 1: Write failing tests in `tests/test_cli.py`, `tests/test_settings.py`, and `tests/test_packaging.py`.**
  - Update `_CONFIG_KEYS` in `tests/test_cli.py` and `tests/test_settings.py` to include `BEAM_SIZE`, `PRELOAD_MODEL`, `IDLE_UNLOAD_MINUTES`.
  - In `tests/test_cli.py`:
    - Test default values (`BEAM_SIZE == 5`, `PRELOAD_MODEL is True`, `IDLE_UNLOAD_MINUTES == 0`).
    - Test bare parse does not clobber ini-set `BEAM_SIZE`, `PRELOAD_MODEL`, `IDLE_UNLOAD_MINUTES`, and `parse_args([])` yields `None` for `beam_size`, `preload`, `idle_unload`.
    - Test `--beam-size 1`, `--no-preload`, `--preload`, `--idle-unload 5`, `--idle-unload 0.5`.
    - Test invalid `--beam-size` (`0`, `-1`, `abc`, `1.5`) warns and falls back to `5` without raising `SystemExit`.
    - Test invalid `--idle-unload` (`-1`, `abc`, `nan`, `inf`) warns and falls back to `0` without raising `SystemExit`.
  - In `tests/test_settings.py`:
    - Test `beam_size = 1`, `preload = false`, `idle_unload_minutes = 5` reach `config` globals (including hyphen aliases `beam-size`, `idle-unload-minutes`).
    - Test invalid `beam_size` (`0`, `-2`, `abc`, `1.5`, empty) warns and keeps default `5`.
    - Test invalid `preload` (`maybe`, empty) warns and keeps default `True`.
    - Test invalid `idle_unload_minutes` (`-5`, `abc`, `nan`, `inf`, empty) warns and keeps default `0`.
    - Test `defaults < ini < CLI` in both directions:
      - `preload = false` in ini survives bare CLI and is overridden by `--preload`.
      - `preload = true` in ini is overridden by `--no-preload`.
      - `beam_size = 1` in ini survives bare CLI and is overridden by `--beam-size 3`.
      - `idle_unload_minutes = 10` in ini survives bare CLI and is overridden by `--idle-unload 0`.
      - Invalid CLI `--beam-size 0` / `--idle-unload -1` via `_configure` produces warning in `SettingsResult.warnings` and falls back to default (`5` / `0`) without error dialog.
  - In `tests/test_packaging.py`:
    - Update `SETTINGS_KEYS` to include `"beam_size"`, `"preload"`, `"idle_unload_minutes"`.

- [ ] **Step 2: Run focused tests and verify they fail.**
  ```text
  .venv\Scripts\python.exe -m pytest -q tests/test_cli.py tests/test_settings.py tests/test_packaging.py
  ```

- [ ] **Step 3: Implement config, settings parsers, CLI flags, and `packaging/whisper-paste.ini`.**
  - `whisper_paste/config.py`: add `DEFAULT_BEAM_SIZE = 5`, `BEAM_SIZE = DEFAULT_BEAM_SIZE`, `PRELOAD_MODEL = True`, `DEFAULT_IDLE_UNLOAD_MINUTES = 0`, `IDLE_UNLOAD_MINUTES = DEFAULT_IDLE_UNLOAD_MINUTES`.
  - `whisper_paste/settings.py`: add `parse_beam_size` and `parse_idle_unload_minutes` (raising `_Invalid` which subclasses `ValueError`), register `"beam_size"`, `"preload"`, `"idle_unload_minutes"` in `_KEYS`.
  - `whisper_paste/app.py`:
    - Add `--beam-size`, `--preload`/`--no-preload` (`argparse.BooleanOptionalAction`, `default=None`), `--idle-unload` to `_build_parser()`.
    - Update `_apply_args(args, warnings=None)` to apply and validate non-blockingly, appending warnings to `warnings` when provided or logging via `logger.warning` otherwise.
    - Update `_configure(argv=None)` to pass `warnings=result.warnings` into `_apply_args`.
  - `packaging/whisper-paste.ini`: document `;beam_size = 5` (noting `1` is recommended for older/slower CPUs), `;preload = true`, and `;idle_unload_minutes = 0` in pure ASCII with CRLF endings.

- [ ] **Step 4: Re-run focused tests and verify they pass.**
  ```text
  .venv\Scripts\python.exe -m pytest -q tests/test_cli.py tests/test_settings.py tests/test_packaging.py
  ```

---

### Task 2: Thread-Safe Model Unload, Reload, and Load Timing in `whisper_paste/transcriber.py`

**Files:**
- Modify: `whisper_paste/transcriber.py`
- Modify: `tests/test_transcriber.py`

- [ ] **Step 1: Write failing tests in `tests/test_transcriber.py`.**
  - Update `reset_state` fixture to save/restore `config.BEAM_SIZE` and reset `transcriber._in_use = 0` and `transcriber._loading = False`.
  - Test `config.BEAM_SIZE = 1` is forwarded to `faster-whisper` at call time.
  - Test `transcriber.load()` loads the model once, returns positive elapsed seconds on cold load, returns `0.0` when already loaded, and logs an `INFO` line with load duration (`%.2fs`).
  - Test `transcriber.is_loaded()` reflects unloaded -> loaded -> unloaded -> reloaded transitions.
  - Test `transcriber.unload()` clears `_model` and `_backend`, returns `True` when loaded and `False` when already unloaded, and subsequent `transcribe()` reloads cleanly.
  - Test `transcriber.unload()` returns `False` and keeps model loaded when `transcribe()` is actively executing (`_in_use > 0`) — verified deterministically with `threading.Event` synchronization inside a fake model's `transcribe()`.
  - Test `transcriber.unload(can_unload=lambda: False)` refuses to unload and returns `False`.
  - Test concurrent `load()` and `transcribe()` threads load the model exactly once.

- [ ] **Step 2: Run focused tests and verify they fail.**
  ```text
  .venv\Scripts\python.exe -m pytest -q tests/test_transcriber.py
  ```

- [ ] **Step 3: Implement lifecycle and timing changes in `whisper_paste/transcriber.py`.**
  - Add `gc`, `time` imports; add `_in_use = 0`, `_loading = False`.
  - Add `is_loaded()`, `is_loading()`, `_load_model_locked()`, `load()`, `unload(can_unload=None)`.
  - Update `_get_model()` to acquire `_model_lock` directly (eliminating unlocked fast-path TOCTOU race).
  - Update `transcribe(audio)` to acquire `(model, backend)` and increment `_in_use` under `_model_lock`, execute inference using local `(model, backend)` outside the lock, and decrement `_in_use` in `finally` under `_model_lock`.
  - Log model load duration at `INFO` level in `_load_model_locked()` and unload event at `INFO` level in `unload()`.

- [ ] **Step 4: Re-run focused tests and verify they pass.**
  ```text
  .venv\Scripts\python.exe -m pytest -q tests/test_transcriber.py
  ```

---

### Task 3: Low-RAM Lifecycle, Idle Unload Timer, and Stage Timing Logs in `whisper_paste/app.py`

**Files:**
- Modify: `whisper_paste/app.py`
- Modify: `tests/test_app_state.py`
- Modify: `tests/test_logging.py`

- [ ] **Step 1: Write failing tests in `tests/test_app_state.py` and `tests/test_logging.py`.**
  - Update `reset_app_state` in `tests/test_app_state.py` to save/restore `config.BEAM_SIZE`, `config.PRELOAD_MODEL`, `config.IDLE_UNLOAD_MINUTES`, and reset `app._idle_timer = None`, `app._idle_generation = 0`.
  - In `tests/test_app_state.py`:
    - Test startup helper/flow when `PRELOAD_MODEL = False`: skips `transcriber.preload()`, sets ready idle title immediately, and still runs Ollama probe when `USE_REFINER = True`.
    - Test recording start (`on_hotkey`) with `PRELOAD_MODEL = False` and unloaded model spawns async `transcriber.load()` thread; skips spawning when model is already loaded or already loading; does not spawn if `recorder.start()` fails.
    - Test recording start with `IDLE_UNLOAD_MINUTES > 0` and unloaded model also spawns async `transcriber.load()`.
    - Test `_preload_model()` arms idle timer on success when `IDLE_UNLOAD_MINUTES > 0`, and does not arm when `IDLE_UNLOAD_MINUTES == 0`.
    - Test `process_recording()` arms idle timer (interval `IDLE_UNLOAD_MINUTES * 60.0`) on completion (even on empty audio or error) when `IDLE_UNLOAD_MINUTES > 0`.
    - Test firing the idle timer calls `transcriber.unload(can_unload=...)` when idle, and a stale/cancelled generation timer is a no-op.
    - Test recording start cancels any pending idle timer so firing the cancelled timer does not unload.
    - Test idle timer firing while `recording` or `processing` or `_shutting_down` does not call `transcriber.unload()`.
    - Test `_shutdown()` cancels both `_record_timer` and `_idle_timer`, and a late idle timer fire after `_shutdown()` is a no-op.
  - In `tests/test_logging.py`:
    - Test `INFO` logs during `process_recording()` include timing (`s`) and char counts for transcription, refinement (when enabled), and paste, plus summary timing line.
    - Test transcript text is NEVER present in any `INFO` timing log (both raw and refined text checked).

- [ ] **Step 2: Run focused tests and verify they fail.**
  ```text
  .venv\Scripts\python.exe -m pytest -q tests/test_app_state.py tests/test_logging.py
  ```

- [ ] **Step 3: Implement lifecycle helpers and stage timing logs in `whisper_paste/app.py`.**
  - Add `time` import; add `_idle_timer = None`, `_idle_generation = 0`.
  - Implement `_cancel_idle_timer()`, `_arm_idle_timer()`, `_is_idle_for_generation(generation)`, `_on_idle_timeout(generation)`, `_load_model_async()`, `_probe_ollama()`.
  - Wire `_startup_lifecycle()` (or `main()` startup branch) so `PRELOAD_MODEL=False` skips preload and sets ready title while keeping Ollama probe when `USE_REFINER=True`.
  - Wire `on_hotkey()`, `_begin_processing()`, `process_recording()`, and `_shutdown()`.
  - Add `time.perf_counter()` measurements and privacy-safe `INFO` logs for preload, async load, transcription, optional refinement, paste, and pipeline summary.
  - Log `beam_size`, `preload`, and `idle_unload` in startup `INFO` banner.

- [ ] **Step 4: Re-run focused tests and verify they pass.**
  ```text
  .venv\Scripts\python.exe -m pytest -q tests/test_app_state.py tests/test_logging.py
  ```

---

### Task 4: Dev-Only Local Windows Benchmark Script (`scripts/benchmark_whisper.py`)

**Files:**
- Create: `scripts/benchmark_whisper.py`
- Create: `tests/test_benchmark_whisper.py`
- Modify: `tests/test_packaging.py` (guard that `benchmark_whisper` is not referenced in `whisper-paste.spec` or `build.ps1`)

- [ ] **Step 1: Write failing tests in `tests/test_benchmark_whisper.py` and `tests/test_packaging.py`.**
  - In `tests/test_benchmark_whisper.py` (load script via `importlib` or `sys.path` without requiring real Whisper weights):
    - `load_wav`: 16 kHz mono 16-bit PCM WAV -> exact float32 array and duration; stereo WAV -> mono average; 48 kHz WAV -> resampled to 16 kHz length.
    - `normalize_text`: strips punctuation, lowercases, normalizes Unicode, preserves Spanish accented characters (`¿Cómo estás, niño?` -> `["cómo", "estás", "niño"]`).
    - `compute_wer`: exact match `0.0`, 1 substitution / 4 words = `0.25`, insertions/deletions, empty reference edge case.
    - `percentile`: p50 and p95 on single-element and multi-element sorted/unsorted lists.
    - `load_references`: loads from JSON dict (matching filename or stem) and from directory of `<stem>.txt` files.
    - `discover_clips`: collects `.wav` files from explicit paths and directories in deterministic sorted order.
    - `benchmark_config`: runs with a fake `WhisperModel` factory and fake clock/memory reader, verifies warmup + N timed runs, reports `cold_load_s`, `warm_p50_s`, `warm_p95_s`, `rtf_p50`, `idle_ram_mb`, `loaded_ram_mb`, `peak_ram_mb`, `post_unload_ram_mb`, and `wer`.
    - `format_table`: produces readable table with expected columns.
  - In `tests/test_packaging.py`:
    - Verify `benchmark_whisper` is not referenced in `packaging/whisper-paste.spec` or `scripts/build.ps1`.

- [ ] **Step 2: Run focused tests and verify they fail.**
  ```text
  .venv\Scripts\python.exe -m pytest -q tests/test_benchmark_whisper.py tests/test_packaging.py
  ```

- [ ] **Step 3: Implement `scripts/benchmark_whisper.py`.**
  - Standalone script with `if __name__ == "__main__": raise SystemExit(main())`.
  - Pure stdlib + `numpy` + lazy `faster_whisper` + `whisper_paste.model_cache.ensure_model` fallback for named models.
  - Win32 `ctypes` memory sampler (`K32GetProcessMemoryInfo` with `PROCESS_MEMORY_COUNTERS_EX`), safe `None` fallback on non-Windows.
  - Clean CLI (`--clips`, `--models`, `--beam-sizes`, `--lang`, `--refs`, `--runs`, `--compute-type`, `--cpu-threads`, `--vad`/`--no-vad`, `--json-out`).

- [ ] **Step 4: Re-run focused tests and verify they pass.**
  ```text
  .venv\Scripts\python.exe -m pytest -q tests/test_benchmark_whisper.py tests/test_packaging.py
  ```

---

### Task 5: Documentation (`README.md`) & Full Verification

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Update `README.md`.**
  - Add `--beam-size N`, `--preload` / `--no-preload`, and `--idle-unload MINUTES` to the Flags table.
  - Update the `whisper-paste.ini` key list in "Settings and language" to include `beam_size`, `preload`, and `idle_unload_minutes`.
  - Add a short, practical tip for older/low-resource laptops recommending `beam_size = 1`, `preload = false`, and `idle_unload_minutes = 5` (or `10`), plus a brief Development note on `scripts/benchmark_whisper.py`.
  - Ensure no legacy references prohibited by `tests/test_packaging.py::test_allowed_packaging_inputs_have_no_legacy_manifest_or_requirement_refs`.

- [ ] **Step 2: Verify CRLF line endings, symlink integrity, and run the complete Windows pytest suite.**
  ```text
  .venv\Scripts\python.exe -m pytest -q
  ```
  Verify `git status` and `git diff --check` show only intended changes with zero CRLF churn, no touched untracked files, and intact `CLAUDE.md -> AGENTS.md` symlink.
