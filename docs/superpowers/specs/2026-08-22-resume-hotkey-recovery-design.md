# Resume Hotkey Recovery Design

**Status:** Approved in chat on 2026-08-22

## Problem

Windows can send both `PBT_APMRESUMEAUTOMATIC` and `PBT_APMRESUMESUSPEND` for one wake cycle. `PowerMonitor` currently starts one independent 25-second timer for each message. The resulting concurrent `on_resume()` calls mutate the shared hotkey handle without coordination, which can leave duplicate `keyboard` callbacks installed. One physical press then starts recording and immediately stops it.

The current log provides a matching field signature: two recovery messages for one wake followed by recordings lasting only milliseconds.

## Goals

1. Coalesce all accepted resume messages in one wake burst into one recovery callback.
2. Serialize hotkey/tray recovery so concurrent callbacks cannot remove or replace each other's handles.
3. Preserve the existing public `keyboard` API and recording state machine.
4. Add deterministic regression tests for timer coalescing and concurrent recovery.

## Non-goals

- Replacing the `keyboard` package with a native `RegisterHotKey` implementation.
- Reaching into private `keyboard` listener state to force an OS-hook restart.
- Changing the 25-second recovery delay, hotkey syntax, tray colors, or recording behavior.
- Adding retries for unrelated model, microphone, or transcription failures.

## Design

`PowerMonitor` will own a lock, one pending resume timer, and a generation counter. Each accepted power message cancels/rearms the pending timer. When a timer fires, it may invoke the callback only if its generation is still current; the active timer reference is cleared before invoking the callback. Cancelled or stale timer callbacks become no-ops.

`app.on_resume()` will use a dedicated recovery lock around tray refresh, removal of the currently tracked hotkey, and `_register_hotkey()`. A second recovery request waits until the first has completed, then operates on the current handle. This leaves at most one tracked registration and prevents the race that orphaned duplicate callbacks. The existing `_state_lock` remains dedicated to recording transitions and is not held during resume recovery.

## Error handling

The existing `_register_hotkey()` fallback behavior remains authoritative. Tray refresh failures remain cosmetic and logged. Hotkey removal continues to tolerate already-removed `KeyError`/`ValueError` handles; unexpected failures are logged without allowing an unhandled exception to escape the power-monitor timer thread.

## Verification

- New `tests/test_power_monitor.py` will use deterministic fake timers and a no-op monitor thread to verify coalescing, stale-timer suppression, and filtering of unrelated messages.
- `tests/test_app_state.py` will verify two concurrent `on_resume()` calls are serialized and do not remove the same handle twice.
- The complete suite will run with `.venv\Scripts\python.exe -m pytest -q`.
- No commit or push will be performed; the branch remains available for multi-day user testing.
