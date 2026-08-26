# Resume Hotkey Recovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Prevent duplicate hotkey callbacks after Windows resume by coalescing power notifications and serializing recovery.

**Architecture:** Keep the existing hidden Win32 power-monitor window and public `keyboard` API. Make resume scheduling a generation-guarded single-timer debounce, and protect the app-level tray/hotkey recovery sequence with a dedicated lock. Add deterministic tests at both boundaries.

**Tech Stack:** Python 3.10+, `threading`, pywin32, `keyboard==0.13.5`, pytest.

**Spec:** `docs/superpowers/specs/2026-08-22-resume-hotkey-recovery-design.md`

## Global Constraints

- Windows-only runtime; do not add dependencies or replace the keyboard backend.
- Preserve the existing 25-second recovery delay and accepted resume message values.
- Do not hold the recording `_state_lock` during tray or hotkey recovery.
- Keep `_register_hotkey()`'s fallback contract: it never raises and leaves `config.HOTKEY` equal to the registered value or `None`.
- Do not change recording, transcription, clipboard, tray-color, or hotkey syntax behavior.
- Tests must be deterministic; do not use real sleep/suspend events or rely on wall-clock timing.
- Do not commit or push any change; leave the branch uncommitted for user testing.

---

### Task 1: Coalesce resume notifications in `PowerMonitor`

**Files:**
- Create: `tests/test_power_monitor.py`
- Modify: `whisper_paste/power_monitor.py:11-29`

**Interfaces:**
- Preserve `PowerMonitor(on_resume, debounce_seconds=25.0)`.
- Preserve `_wnd_proc(hwnd, msg, wparam, lparam)` and its `DefWindowProc` return behavior.
- Add only private timer-scheduling state/helpers; no caller outside the module should change.

- [ ] **Step 1: Write failing tests.**

  Add deterministic fake `Thread` and `Timer` classes. Instantiate `PowerMonitor` with the monitor thread patched to a no-op, invoke `_wnd_proc()` once for each accepted resume value, and assert the first timer is cancelled while only the latest timer can invoke `on_resume()`. Fire the cancelled timer after the latest one and assert the callback count remains one. Add a test that an unrelated power message creates no timer.

- [ ] **Step 2: Run the new tests and verify the failure is meaningful.**

  Run:

  ```text
  C:\data\GIT\AI\whisper-paste\.venv\Scripts\python.exe -m pytest -q tests/test_power_monitor.py
  ```

  Expected before implementation: the coalescing assertion fails because the current code creates independent timers and both callbacks remain active.

- [ ] **Step 3: Implement the minimal generation-guarded debounce.**

  In `PowerMonitor.__init__`, add a lock, a nullable pending timer, and an integer generation. Replace the direct `threading.Timer(..., self._on_resume).start()` call with a private scheduler that:

  ```python
  with self._timer_lock:
      self._generation += 1
      generation = self._generation
      if self._resume_timer is not None:
          self._resume_timer.cancel()
      timer = threading.Timer(
          self._debounce, self._fire_resume, args=(generation,)
      )
      timer.daemon = True
      self._resume_timer = timer
      timer.start()
  ```

  `_fire_resume(generation)` must clear the active timer and call `self._on_resume()` only when the generation still matches. A stale cancelled timer must return without invoking the callback.

- [ ] **Step 4: Run the focused tests and then the baseline suite.**

  Run the new test file, then:

  ```text
  C:\data\GIT\AI\whisper-paste\.venv\Scripts\python.exe -m pytest -q
  ```

  Expected: all tests pass.

- [ ] **Step 5: Review the uncommitted diff.**

  Confirm only `power_monitor.py` and the new focused test file changed for this task. Do not commit.

### Task 2: Serialize application resume recovery

**Files:**
- Modify: `whisper_paste/app.py:32-55,466-480`
- Modify: `tests/test_app_state.py` in the resume/recovery test section

**Interfaces:**
- Preserve `on_resume()` as the callback passed to `PowerMonitor`.
- Preserve `_register_hotkey()` and its no-raise/fallback behavior.
- Add one module-level private lock dedicated to resume recovery.

- [ ] **Step 1: Write a failing concurrency regression test.**

  Patch `_register_hotkey()` and `keyboard.remove_hotkey()` with test doubles that expose whether a second `on_resume()` enters recovery while the first is paused. Start two threads, block the first inside registration, and assert the second cannot enter until the first releases. After both return, assert the second recovery sees the first recovery's current handle rather than removing the original handle twice.

- [ ] **Step 2: Run the focused test and verify it fails on the current implementation.**

  Run:

  ```text
  C:\data\GIT\AI\whisper-paste\.venv\Scripts\python.exe -m pytest -q tests/test_app_state.py -k resume
  ```

  Expected before implementation: the concurrency assertion fails because `on_resume()` has no recovery lock.

- [ ] **Step 3: Add the dedicated recovery lock and guard the recovery sequence.**

  Define `_resume_lock = threading.Lock()` beside the other module-level lifecycle state. Wrap the tray refresh, tracked-handle removal, and `_register_hotkey()` call in `with _resume_lock:`. Keep the lock separate from `_state_lock`; it must not guard recording transitions. Ensure unexpected removal/recovery exceptions are logged and do not escape the timer callback.

- [ ] **Step 4: Run the focused app-state tests and the complete suite.**

  Run the focused test, all `tests/test_app_state.py`, then:

  ```text
  C:\data\GIT\AI\whisper-paste\.venv\Scripts\python.exe -m pytest -q
  ```

  Expected: all tests pass with no new warnings or failures.

- [ ] **Step 5: Review the uncommitted diff.**

  Confirm the change only serializes resume recovery and does not alter normal idle/recording/processing transitions. Do not commit.

### Task 3: Final verification and handoff

**Files:**
- Inspect only: all changed files and tests from Tasks 1-2.

- [ ] **Step 1: Run the complete test suite from the isolated worktree.**

  ```text
  C:\data\GIT\AI\whisper-paste\.venv\Scripts\python.exe -m pytest -q
  ```

- [ ] **Step 2: Check the branch and diff.**

  Verify the current branch is `fix/resume-hotkey-recovery`, the original `main` worktree is unchanged, and the only intentional changes are the plan/spec, `power_monitor.py`, `app.py`, and their tests. Leave all changes uncommitted and report the exact test output to the user.
