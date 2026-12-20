"""Tests for the app.py state machine — heavy collaborators are monkeypatched.

`import app` is import-side-effect-light (keyboard/pystray/PIL import cleanly and
no hotkey/tray is started at import time), so we import it directly and replace
its collaborators (`transcribe`, `paste_text`, `refine`, `recorder`,
`update_tray`) plus `threading.Thread`/`threading.Timer` per test.
"""

import contextlib
import ctypes
import logging
import re
import threading

import pytest

from whisper_paste import app
from whisper_paste import config


# --------------------------------------------------------------------------- #
# Test doubles
# --------------------------------------------------------------------------- #
class FakeRecorder:
    def __init__(self, audio="AUDIO", start_error=None):
        self._recording = False
        self.audio = audio
        self.start_error = start_error
        self.start_calls = 0
        self.stop_calls = 0

    @property
    def is_recording(self):
        return self._recording

    def start(self):
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error
        self._recording = True

    def stop(self):
        self.stop_calls += 1
        self._recording = False
        return self.audio


# Targets SyncThread was asked to start while app._state_lock was held.
_deferred_targets = []


class DeferringLock:
    """Stand-in for app._state_lock that runs deferred SyncThread targets on release.

    In production the worker is a real thread: it runs concurrently and its
    ``finally`` blocks on ``_state_lock`` until ``on_hotkey`` releases it.
    Running it inline while the caller still holds the (non-reentrant) lock
    would self-deadlock, so SyncThread queues it here instead and it runs the
    moment the lock is released — the same ordering a real thread would see.
    """

    def __init__(self):
        self._lock = threading.Lock()

    def acquire(self, *args, **kwargs):
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        self._lock.release()
        while _deferred_targets and not self._lock.locked():
            _deferred_targets.pop(0)()

    def locked(self):
        return self._lock.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


class SyncThread:
    """Runs the target synchronously on .start() so the worker completes inline.

    If started under app._state_lock it runs as soon as that lock is released
    (see DeferringLock), still before the caller returns to the test.
    """

    def __init__(self, target=None, daemon=None, **kwargs):
        self._target = target

    def start(self):
        if self._target is None:
            return
        if app._state_lock.locked():
            _deferred_targets.append(self._target)
        else:
            self._target()


class RecordingThread:
    """Records each target started; never runs it."""

    started = []

    def __init__(self, target=None, daemon=None, **kwargs):
        self._target = target
        self.daemon = daemon

    def start(self):
        RecordingThread.started.append(self._target)


class NullThread:
    """Captures the worker target but never runs it (worker stays 'in flight')."""

    def __init__(self, target=None, daemon=None, **kwargs):
        self._target = target

    def start(self):
        pass


class FakeTimer:
    """Deterministic stand-in for threading.Timer — fire via .function()."""

    instances = []

    def __init__(self, interval, function, args=None, kwargs=None):
        self.interval = interval
        self.function = function
        self.args = tuple(args or ())
        self.kwargs = dict(kwargs or {})
        self.cancelled = False
        self.started = False
        self.daemon = False
        FakeTimer.instances.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        """Run the callback the way threading.Timer would, ignoring cancel()."""
        return self.function(*self.args, **self.kwargs)


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def reset_app_state(monkeypatch):
    saved_refiner = config.USE_REFINER
    # _register_hotkey rewrites config.HOTKEY to whatever it managed to
    # register, so the hotkey tests below mutate global state. Restoring here
    # rather than at the end of each test matters: a failing assertion would
    # skip an in-test restore and leak a bad (or None) hotkey into every later
    # test in the session.
    saved_hotkey = config.HOTKEY
    saved_hotkey_handle = app._hotkey_handle
    saved_hotkey_error = app._hotkey_error
    saved_beam = config.BEAM_SIZE
    saved_preload = config.PRELOAD_MODEL
    saved_idle = config.IDLE_UNLOAD_MINUTES
    saved_startup_title = app._startup_title
    app.processing = False
    app.tray_icon = None
    app._record_timer = None
    app._idle_timer = None
    app._idle_generation = 0
    app._shutting_down = False
    FakeTimer.instances.clear()
    RecordingThread.started.clear()
    _deferred_targets.clear()
    # Never let a real Timer/Thread leak from a test that forgets to patch.
    monkeypatch.setattr(app.threading, "Timer", FakeTimer)
    monkeypatch.setattr(app, "_state_lock", DeferringLock())
    yield
    app.processing = False
    app.tray_icon = None
    app._record_timer = None
    app._idle_timer = None
    app._idle_generation = 0
    app._shutting_down = False
    app._startup_title = saved_startup_title
    config.BEAM_SIZE = saved_beam
    config.PRELOAD_MODEL = saved_preload
    config.IDLE_UNLOAD_MINUTES = saved_idle
    config.USE_REFINER = saved_refiner
    config.HOTKEY = saved_hotkey
    app._hotkey_handle = saved_hotkey_handle
    app._hotkey_error = saved_hotkey_error


class FakeTrayIcon:
    """Records stop() calls; its title setter enforces the real szTip limit.

    pystray writes Icon.title into NOTIFYICONDATAW.szTip, a WCHAR[128] ctypes
    array, so an over-long title raises out of the assignment. Reproducing that
    against the real ctypes array rather than a length check of our own keeps
    the test honest about what Windows actually accepts.
    """

    def __init__(self):
        self.stop_calls = 0
        self.icon = None
        self._title = None

    @property
    def title(self):
        return self._title

    @title.setter
    def title(self, value):
        (ctypes.c_wchar * 128)().value = value
        self._title = value

    def stop(self):
        self.stop_calls += 1


class ExplodingTrayIcon:
    """Tray whose every update fails — e.g. Shell_NotifyIcon after an explorer restart."""

    def __init__(self):
        self.stop_calls = 0

    @property
    def icon(self):
        return None

    @icon.setter
    def icon(self, value):
        raise RuntimeError("Shell_NotifyIcon failed")

    @property
    def title(self):
        return None

    @title.setter
    def title(self, value):
        raise RuntimeError("Shell_NotifyIcon failed")

    def stop(self):
        self.stop_calls += 1


def _title_units(text):
    """Length of a tray title in UTF-16 code units — the unit szTip counts in."""
    return len(text.encode("utf-16-le")) // 2


def _capture_tray(monkeypatch):
    tips = []
    monkeypatch.setattr(app, "update_tray", lambda state, tooltip=None: tips.append((state, tooltip)))
    return tips


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #
def test_hotkey_ignored_while_processing(monkeypatch):
    rec = FakeRecorder()
    monkeypatch.setattr(app, "recorder", rec)
    _capture_tray(monkeypatch)
    app.processing = True

    app.on_hotkey()

    assert rec.start_calls == 0
    assert rec.stop_calls == 0


def test_idle_hotkey_starts_recording(monkeypatch):
    rec = FakeRecorder()
    monkeypatch.setattr(app, "recorder", rec)
    _capture_tray(monkeypatch)

    app.on_hotkey()

    assert rec.is_recording is True
    assert rec.start_calls == 1
    # A safety-cap timer is armed on the configured interval.
    assert FakeTimer.instances[-1].interval == config.MAX_RECORD_SECONDS
    assert FakeTimer.instances[-1].started is True


def test_recording_hotkey_processes_and_pastes(monkeypatch):
    rec = FakeRecorder(audio="AUDIO")
    rec._recording = True
    monkeypatch.setattr(app, "recorder", rec)
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", SyncThread)
    monkeypatch.setattr(config, "USE_REFINER", False)

    seen = {}
    monkeypatch.setattr(app, "transcribe", lambda audio: seen.setdefault("audio", audio) and None or "hello")
    pasted = {}
    monkeypatch.setattr(app, "paste_text", lambda text: pasted.__setitem__("text", text))

    app.on_hotkey()

    assert seen["audio"] == "AUDIO"
    assert pasted["text"] == "hello"
    assert app.processing is False
    assert rec.stop_calls == 1


def test_recording_hotkey_runs_refiner_when_enabled(monkeypatch):
    rec = FakeRecorder(audio="AUDIO")
    rec._recording = True
    monkeypatch.setattr(app, "recorder", rec)
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", SyncThread)
    monkeypatch.setattr(config, "USE_REFINER", True)
    monkeypatch.setattr(app, "transcribe", lambda audio: "raw text")
    monkeypatch.setattr(app, "refine", lambda text: text.upper())
    pasted = {}
    monkeypatch.setattr(app, "paste_text", lambda text: pasted.__setitem__("text", text))

    app.on_hotkey()

    assert pasted["text"] == "RAW TEXT"
    assert app.processing is False


def test_mic_error_stays_idle_and_recovers(monkeypatch):
    rec = FakeRecorder(start_error=RuntimeError("no mic"))
    monkeypatch.setattr(app, "recorder", rec)
    tips = _capture_tray(monkeypatch)

    app.on_hotkey()

    assert app.processing is False
    assert rec.is_recording is False
    assert rec.stop_calls == 0
    assert any(
        state == "idle" and tooltip and "Mic unavailable" in tooltip
        for state, tooltip in tips
    )

    # Next press works normally once the mic recovers.
    rec.start_error = None
    app.on_hotkey()
    assert rec.is_recording is True
    assert rec.start_calls == 2


# Verbatim from the 2026-07-27 log. Wrapped in a tooltip this overflowed
# NOTIFYICONDATAW.szTip (137 UTF-16 units against a 128-unit array).
PORTAUDIO_ERROR = (
    "Error opening InputStream: Unanticipated host error [PaErrorCode -9999]: "
    "'Undefined external error.' [MME error 1]"
)


def test_hotkey_survives_a_long_mic_error(monkeypatch):
    """A mic error too long for szTip must not escape on_hotkey.

    Regression: the ValueError raised by the tooltip assignment replaced the
    original error and escaped into keyboard's low-level hook, which caught it
    and called CallNextHookEx anyway — defeating suppress=True and leaking the
    raw hotkey into the focused app. Uses the real update_tray on purpose.
    """
    rec = FakeRecorder(start_error=RuntimeError(PORTAUDIO_ERROR))
    monkeypatch.setattr(app, "recorder", rec)
    app.tray_icon = FakeTrayIcon()

    app.on_hotkey()

    assert app.processing is False
    assert rec.is_recording is False


def test_auto_stop_timer_fires_exactly_once(monkeypatch):
    rec = FakeRecorder(audio="AUDIO")
    monkeypatch.setattr(app, "recorder", rec)
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", SyncThread)
    monkeypatch.setattr(config, "USE_REFINER", False)
    monkeypatch.setattr(app, "transcribe", lambda audio: "hi")
    monkeypatch.setattr(app, "paste_text", lambda text: None)

    app.on_hotkey()  # start recording
    assert rec.is_recording is True
    timer = FakeTimer.instances[-1]

    timer.function()  # cap fires -> process (synchronously)
    assert rec.stop_calls == 1
    assert app.processing is False

    # A second (spurious) fire must not process again.
    timer.function()
    assert rec.stop_calls == 1


def test_manual_stop_cancels_timer(monkeypatch):
    rec = FakeRecorder(audio="AUDIO")
    monkeypatch.setattr(app, "recorder", rec)
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", SyncThread)
    monkeypatch.setattr(config, "USE_REFINER", False)
    monkeypatch.setattr(app, "transcribe", lambda audio: "hi")
    monkeypatch.setattr(app, "paste_text", lambda text: None)

    app.on_hotkey()  # start
    timer = FakeTimer.instances[-1]

    app.on_hotkey()  # manual stop -> process synchronously
    assert timer.cancelled is True
    assert rec.stop_calls == 1

    # Late timer fire after a manual stop is a no-op.
    timer.function()
    assert rec.stop_calls == 1


def test_late_timer_fire_while_processing_is_noop(monkeypatch):
    """Race: manual stop begins processing (worker still in flight); late cap fire no-ops."""
    rec = FakeRecorder(audio="AUDIO")
    monkeypatch.setattr(app, "recorder", rec)
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", NullThread)  # worker never runs

    app.on_hotkey()  # start
    timer = FakeTimer.instances[-1]

    app.on_hotkey()  # manual stop -> processing True, worker not yet run
    assert app.processing is True
    stop_before = rec.stop_calls

    timer.function()  # late cap fire
    assert app.processing is True
    assert rec.stop_calls == stop_before


def test_transcribe_error_clears_processing_and_shows_tooltip(monkeypatch):
    rec = FakeRecorder(audio="AUDIO")
    rec._recording = True
    monkeypatch.setattr(app, "recorder", rec)
    tips = _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", SyncThread)
    monkeypatch.setattr(config, "USE_REFINER", False)

    def boom(audio):
        raise RuntimeError("boom")

    monkeypatch.setattr(app, "transcribe", boom)
    monkeypatch.setattr(app, "paste_text", lambda text: None)

    app.on_hotkey()

    assert app.processing is False
    assert any(
        state == "idle" and tooltip and "Error" in tooltip and "boom" in tooltip
        for state, tooltip in tips
    )


def test_no_audio_captured_resets_to_idle(monkeypatch):
    rec = FakeRecorder(audio=None)
    rec._recording = True
    monkeypatch.setattr(app, "recorder", rec)
    tips = _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", SyncThread)
    called = {"transcribe": False}
    monkeypatch.setattr(app, "transcribe", lambda audio: called.__setitem__("transcribe", True) or "x")
    monkeypatch.setattr(app, "paste_text", lambda text: None)

    app.on_hotkey()

    assert app.processing is False
    assert called["transcribe"] is False
    assert any(state == "idle" for state, _ in tips)


# --------------------------------------------------------------------------- #
# Shutdown (B1) — shared helper + console ctrl handler
# --------------------------------------------------------------------------- #
def test_shutdown_unhooks_and_stops_tray(monkeypatch):
    unhooked = {"count": 0}
    monkeypatch.setattr(app.keyboard, "unhook_all", lambda: unhooked.__setitem__("count", unhooked["count"] + 1))
    tray = FakeTrayIcon()
    app.tray_icon = tray

    app._shutdown()

    assert unhooked["count"] == 1
    assert tray.stop_calls == 1


def test_shutdown_safe_when_no_tray(monkeypatch):
    unhooked = {"count": 0}
    monkeypatch.setattr(app.keyboard, "unhook_all", lambda: unhooked.__setitem__("count", unhooked["count"] + 1))
    app.tray_icon = None

    # Must not raise when there is no tray icon.
    app._shutdown()

    assert unhooked["count"] == 1


def test_shutdown_is_idempotent(monkeypatch):
    unhooked = {"count": 0}
    monkeypatch.setattr(app.keyboard, "unhook_all", lambda: unhooked.__setitem__("count", unhooked["count"] + 1))
    tray = FakeTrayIcon()
    app.tray_icon = tray

    app._shutdown()
    app._shutdown()  # second call is a no-op

    assert unhooked["count"] == 1
    assert tray.stop_calls == 1


def test_console_ctrl_handler_shuts_down_on_ctrl_c(monkeypatch):
    calls = {"shutdown": 0}
    monkeypatch.setattr(app, "_shutdown", lambda: calls.__setitem__("shutdown", calls["shutdown"] + 1))

    handled = app._console_ctrl_handler(app.win32con.CTRL_C_EVENT)

    assert handled is True
    assert calls["shutdown"] == 1


def test_console_ctrl_handler_handles_close_event(monkeypatch):
    calls = {"shutdown": 0}
    monkeypatch.setattr(app, "_shutdown", lambda: calls.__setitem__("shutdown", calls["shutdown"] + 1))

    handled = app._console_ctrl_handler(app.win32con.CTRL_CLOSE_EVENT)

    assert handled is True
    assert calls["shutdown"] == 1


def test_console_ctrl_handler_ignores_unrelated_events(monkeypatch):
    calls = {"shutdown": 0}
    monkeypatch.setattr(app, "_shutdown", lambda: calls.__setitem__("shutdown", calls["shutdown"] + 1))

    # CTRL_LOGOFF_EVENT (5) is not one we handle.
    handled = app._console_ctrl_handler(5)

    assert handled is False
    assert calls["shutdown"] == 0


# --------------------------------------------------------------------------- #
# Single instance (B2)
# --------------------------------------------------------------------------- #
def test_single_instance_acquires_when_first(monkeypatch):
    monkeypatch.setattr(app.win32event, "CreateMutex", lambda a, b, name: "HANDLE")
    monkeypatch.setattr(app.win32api, "GetLastError", lambda: 0)

    assert app._acquire_single_instance() is True
    assert app._single_instance_mutex == "HANDLE"


def test_single_instance_rejects_when_already_running(monkeypatch):
    monkeypatch.setattr(app.win32event, "CreateMutex", lambda a, b, name: "HANDLE")
    monkeypatch.setattr(app.win32api, "GetLastError", lambda: app.winerror.ERROR_ALREADY_EXISTS)

    assert app._acquire_single_instance() is False


# --------------------------------------------------------------------------- #
# Startup probe of the Ollama endpoint
# --------------------------------------------------------------------------- #
def _stub_preload(monkeypatch, probe_result):
    """Neutralise the model load and record whether the Ollama probe ran."""
    probes = []

    def fake_probe():
        probes.append(True)
        return probe_result

    monkeypatch.setattr(app.transcriber, "preload", lambda: None)
    monkeypatch.setattr(app.refiner, "probe", fake_probe)
    return probes


def test_preload_probes_ollama_when_refinement_is_enabled(monkeypatch):
    probes = _stub_preload(monkeypatch, (True, "Ollama 0.6.0 ready"))
    config.USE_REFINER = True

    app._preload_model()

    assert probes == [True]


def test_preload_skips_the_probe_without_refinement(monkeypatch):
    probes = _stub_preload(monkeypatch, (True, "Ollama 0.6.0 ready"))
    config.USE_REFINER = False

    app._preload_model()

    assert probes == []


def test_failed_probe_does_not_break_startup(monkeypatch):
    _stub_preload(monkeypatch, (False, "Ollama not reachable"))
    config.USE_REFINER = True

    # Must not raise: a missing Ollama degrades to raw transcripts, it is not fatal.
    app._preload_model()


def test_probe_exception_does_not_break_startup(monkeypatch):
    monkeypatch.setattr(app.transcriber, "preload", lambda: None)

    def boom():
        raise RuntimeError("probe blew up")

    monkeypatch.setattr(app.refiner, "probe", boom)
    config.USE_REFINER = True

    app._preload_model()


# --------------------------------------------------------------------------- #
# Tray tooltips — NOTIFYICONDATAW.szTip is a WCHAR[128]
#
# These exercise the real update_tray (not the _capture_tray stub): the whole
# point is what reaches the tray icon's title setter.
# --------------------------------------------------------------------------- #
def test_update_tray_clamps_an_over_long_tooltip():
    """Any tooltip, whatever its source, must fit szTip."""
    tray = FakeTrayIcon()
    app.tray_icon = tray

    app.update_tray("idle", tooltip="x" * 200)

    assert _title_units(tray.title) <= 127


def test_fit_tooltip_measures_utf16_units_not_code_points():
    """szTip counts UTF-16 units, so astral characters cost two apiece.

    100 emoji are only 100 code points but 200 units — a code-point-based clamp
    lets them straight through into a 128-unit array.
    """
    fitted = app._fit_tooltip("\U0001F600" * 100)

    # The real contract: this is the assignment pystray performs.
    (ctypes.c_wchar * 128)().value = fitted
    # And truncating mid-pair would leave an unencodable lone surrogate.
    assert fitted.encode("utf-16-le").decode("utf-16-le") == fitted


def test_fit_tooltip_collapses_whitespace():
    """Exception messages routinely span lines; szTip renders them badly."""
    assert app._fit_tooltip("Error: failed\n  at line 2\n") == "Error: failed at line 2"


@pytest.mark.parametrize("size", [0, 126, 127, 128, 129, 500])
def test_fit_tooltip_leaves_room_for_the_terminator(size):
    """Guard on the off-by-one: ctypes takes 128 units, Win32 wants a NUL too.

    128 would satisfy the ctypes assignment and still hand Shell_NotifyIcon an
    unterminated szTip, so the cap is 127 — easy to 'tidy' back to 128.
    """
    fitted = app._fit_tooltip("x" * size)

    assert _title_units(fitted) <= 127
    assert _title_units(fitted) == min(size, 127)


def test_begin_processing_survives_a_failing_tray(monkeypatch):
    """A cosmetic tray failure must not wedge the state machine.

    _begin_processing sets processing = True before touching the tray, so an
    exception there would strand it True forever and every later hotkey press
    would be silently ignored. Shell_NotifyIcon can fail for reasons other than
    length — an explorer.exe restart, for one.
    """
    rec = FakeRecorder(audio="AUDIO")
    rec._recording = True
    monkeypatch.setattr(app, "recorder", rec)
    monkeypatch.setattr(app.threading, "Thread", NullThread)
    app.tray_icon = ExplodingTrayIcon()
    app._start_record_timer()
    timer = FakeTimer.instances[-1]

    app._begin_processing()

    # The transition completed: worker handed off and the safety-cap cancelled.
    assert timer.cancelled is True
    assert app.processing is True  # NullThread never runs, so it stays in flight


def test_update_tray_survives_a_failing_tray():
    """update_tray itself never raises — callers hold _state_lock."""
    app.tray_icon = ExplodingTrayIcon()

    app.update_tray("idle")


def test_idle_tooltip_honours_refiner_and_hotkey(monkeypatch):
    """The idle title is built from config, not from a frozen string."""
    tray = FakeTrayIcon()
    app.tray_icon = tray
    monkeypatch.setattr(config, "USE_REFINER", True)
    monkeypatch.setattr(config, "HOTKEY", "ctrl+alt+d")
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", False)

    app.update_tray("idle")

    assert tray.title == "Dictation+LLM — Ready (ctrl+alt+d)"


@pytest.mark.parametrize("state", ["idle", "recording", "processing"])
def test_tooltip_flags_transcript_logging_when_on(monkeypatch, state):
    """LOG_TRANSCRIPTS is durable now (settings file, not just --log-transcripts),
    so every state's tooltip must say so — nothing else on screen would.
    """
    tray = FakeTrayIcon()
    app.tray_icon = tray
    monkeypatch.setattr(config, "USE_REFINER", False)
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", True)

    app.update_tray(state)

    assert "logging transcripts" in tray.title


@pytest.mark.parametrize("state", ["idle", "recording", "processing"])
def test_tooltip_omits_logging_marker_when_off(monkeypatch, state):
    tray = FakeTrayIcon()
    app.tray_icon = tray
    monkeypatch.setattr(config, "USE_REFINER", False)
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", False)

    app.update_tray(state)

    assert "logging transcripts" not in tray.title


def test_preload_survives_a_long_model_error(monkeypatch):
    """A long model-load error must not kill the preload thread.

    It would otherwise die on the title assignment, stranding the tray on
    "Loading model…" with no indication that anything went wrong.
    """
    tray = FakeTrayIcon()
    app.tray_icon = tray
    monkeypatch.setattr(config, "USE_REFINER", False)

    def boom():
        raise RuntimeError("could not load model: " + "detail " * 40)

    monkeypatch.setattr(app.transcriber, "preload", boom)

    app._preload_model()

    assert _title_units(app._startup_title) <= 127
    assert "Model load error" in tray.title


def test_preload_survives_a_long_model_error_with_logging_marker(monkeypatch):
    """Same regression as above, but with the logging-transcripts suffix in
    play — it eats into the same 127-unit budget as the exception text, so the
    clamp has to hold with both present at once.
    """
    tray = FakeTrayIcon()
    app.tray_icon = tray
    monkeypatch.setattr(config, "USE_REFINER", False)
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", True)

    def boom():
        raise RuntimeError("could not load model: " + "detail " * 40)

    monkeypatch.setattr(app.transcriber, "preload", boom)

    app._preload_model()

    assert _title_units(app._startup_title) <= 127


def test_processing_error_tooltip_is_clamped(monkeypatch):
    """Regression guard for the worker path.

    Not a driver — the clamp in update_tray already covers this. It pins the
    behaviour so a later edit cannot reintroduce the crash here, where it would
    kill the worker thread and strand the tray on the processing icon.
    """
    rec = FakeRecorder(audio="AUDIO")
    rec._recording = True
    monkeypatch.setattr(app, "recorder", rec)
    monkeypatch.setattr(app.threading, "Thread", SyncThread)
    monkeypatch.setattr(config, "USE_REFINER", False)
    monkeypatch.setattr(app, "paste_text", lambda text: None)
    tray = FakeTrayIcon()
    app.tray_icon = tray

    def boom(audio):
        raise RuntimeError("transcription failed: " + "detail " * 40)

    monkeypatch.setattr(app, "transcribe", boom)

    app.on_hotkey()

    assert app.processing is False
    assert _title_units(tray.title) <= 127


# --------------------------------------------------------------------------- #
# Hotkey registration (_register_hotkey)
#
# config.HOTKEY, app._hotkey_handle and app._hotkey_error are all restored by
# the autouse reset_app_state fixture, so no test here unwinds its own state —
# a failing assertion would skip an in-test restore and poison the session.
# --------------------------------------------------------------------------- #
def _record_registrations(monkeypatch):
    """Stand in for keyboard.add_hotkey, returning the combos it was given."""
    registered = []

    def fake_add_hotkey(hotkey, callback, **kwargs):
        registered.append(hotkey)
        return "HANDLE"

    monkeypatch.setattr(app.keyboard, "add_hotkey", fake_add_hotkey)
    return registered


def _always_fail(monkeypatch):
    def fake_add_hotkey(hotkey, callback, **kwargs):
        raise RuntimeError("add_hotkey failed")

    monkeypatch.setattr(app.keyboard, "add_hotkey", fake_add_hotkey)


def test_a_valid_hotkey_is_registered_unchanged(monkeypatch):
    config.HOTKEY = "ctrl+alt+d"
    registered = _record_registrations(monkeypatch)

    app._register_hotkey()

    assert registered == ["ctrl+alt+d"]
    assert config.HOTKEY == "ctrl+alt+d"
    assert app._hotkey_error is None


def test_a_padded_hotkey_is_stripped_without_being_called_a_fallback(monkeypatch):
    """Padding is cleaned up silently, not reported as a failure.

    keyboard.parse_hotkey rejects surrounding spaces, and neither an ini value
    nor a quoted flag arrives stripped — so stripping is routine. Setting
    _hotkey_error here would put a message box in front of a frozen user over a
    trailing space.
    """
    config.HOTKEY = "  ctrl+alt+d  "
    registered = _record_registrations(monkeypatch)

    app._register_hotkey()

    assert registered == ["ctrl+alt+d"]
    assert config.HOTKEY == "ctrl+alt+d"
    assert app._hotkey_error is None


def test_an_unparseable_hotkey_falls_back_to_the_default(monkeypatch):
    config.HOTKEY = "ctrl+shift+zzzz"
    registered = _record_registrations(monkeypatch)

    app._register_hotkey()

    assert registered == [config.DEFAULT_HOTKEY]
    assert config.HOTKEY == config.DEFAULT_HOTKEY
    assert app._hotkey_error


def test_registration_failing_on_every_candidate_leaves_no_hotkey(monkeypatch):
    """Both candidates failing must still return normally.

    _register_hotkey runs from main() before the tray icon exists, in a process
    that may have no console, and from on_resume() on the power-monitor daemon
    thread. Raising in either place is invisible to the user.
    """
    config.HOTKEY = "ctrl+alt+d"
    _always_fail(monkeypatch)

    app._register_hotkey()

    assert config.HOTKEY is None
    assert app._hotkey_handle is None
    assert app._hotkey_error


# --------------------------------------------------------------------------- #
# Resume recovery (on_resume)
# --------------------------------------------------------------------------- #
def test_resume_recovery_serializes_hotkey_removal_and_registration(monkeypatch):
    """A second resume must remove the first recovery's replacement handle."""
    first_registration_entered = threading.Event()
    release_first_registration = threading.Event()
    second_lock_attempted = threading.Event()
    removed_handles = []
    registration_count = 0

    class LockThatReportsSecondAttempt:
        def __init__(self):
            self._lock = threading.Lock()
            self._attempt_count = 0
            self._attempt_count_lock = threading.Lock()

        def __enter__(self):
            with self._attempt_count_lock:
                self._attempt_count += 1
                if self._attempt_count == 2:
                    second_lock_attempted.set()
            self._lock.acquire()
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            self._lock.release()

    def remove_hotkey(handle):
        removed_handles.append(handle)

    def register_hotkey():
        nonlocal registration_count
        registration_count += 1
        if registration_count == 1:
            first_registration_entered.set()
            assert release_first_registration.wait(timeout=1)
            app._hotkey_handle = "first replacement"
        else:
            app._hotkey_handle = "second replacement"

    monkeypatch.setattr(app.keyboard, "remove_hotkey", remove_hotkey)
    monkeypatch.setattr(app, "_register_hotkey", register_hotkey)
    monkeypatch.setattr(app, "_resume_lock", LockThatReportsSecondAttempt())
    app._hotkey_handle = "original handle"

    first = threading.Thread(target=app.on_resume)
    second = threading.Thread(target=app.on_resume)
    first.start()
    assert first_registration_entered.wait(timeout=1)
    second.start()

    try:
        assert second_lock_attempted.wait(timeout=1)
        assert removed_handles == ["original handle"]
    finally:
        release_first_registration.set()
        first.join(timeout=1)
        second.join(timeout=1)

    assert not first.is_alive()
    assert not second.is_alive()
    assert removed_handles == ["original handle", "first replacement"]


def test_resume_recovery_does_not_reregister_after_unexpected_removal_failure(monkeypatch):
    """A failed removal leaves the tracked handle in place and stops recovery."""
    registered = []

    def remove_hotkey(handle):
        raise RuntimeError("keyboard hook is unavailable")

    monkeypatch.setattr(app.keyboard, "remove_hotkey", remove_hotkey)
    monkeypatch.setattr(app, "_register_hotkey", lambda: registered.append(True))
    app._hotkey_handle = "existing handle"

    app.on_resume()

    assert registered == []
    assert app._hotkey_handle == "existing handle"


def test_resume_recovery_warns_when_registration_leaves_no_usable_handle(monkeypatch, caplog):
    """A recovery without a handle must not claim that hotkey registration succeeded."""
    monkeypatch.setattr(app, "_register_hotkey", lambda: None)
    app._hotkey_handle = None
    caplog.set_level(logging.INFO, logger="whisper-paste")

    app.on_resume()

    assert "Resume recovery completed; hotkey re-registered." not in caplog.messages
    assert "Resume recovery completed without a usable hotkey." in caplog.messages


def test_idle_title_says_so_when_there_is_no_hotkey():
    config.HOTKEY = None

    title = app._idle_title()

    assert _title_units(title) <= app._MAX_TOOLTIP
    assert "None" not in title
    assert "usable hotkey" in title.lower()


def test_idle_title_is_clamped_for_a_long_user_supplied_hotkey():
    """A hotkey long enough to overflow szTip on its own must be clamped.

    keyboard accepts comma-separated *sequences*, so a parseable hotkey has no
    practical length limit — which is why _idle_title has to go through
    _fit_tooltip now that config.HOTKEY comes from the ini or --hotkey.
    """
    config.HOTKEY = ", ".join("abcdefghijklmnopqrstuvwxyz" * 8)
    assert _title_units(config.HOTKEY) > app._MAX_TOOLTIP

    title = app._idle_title()

    assert _title_units(title) <= app._MAX_TOOLTIP


# --------------------------------------------------------------------------- #
# Windows key is rejected by _validate_hotkey
#
# Windows handles win-key combinations above the low-level keyboard hook, so
# such a hotkey "registers" successfully and then silently never fires — the
# worst possible outcome. _validate_hotkey rejects them up front so the
# existing fallback machinery in _register_hotkey takes over instead.
# --------------------------------------------------------------------------- #
def test_a_windows_key_combo_is_rejected():
    assert app._validate_hotkey("win+alt+d") is None


def test_a_non_windows_combo_is_still_accepted():
    """The Windows-key guard must not over-reach onto ordinary combos."""
    assert app._validate_hotkey("ctrl+alt+d") == "ctrl+alt+d"


@pytest.mark.parametrize(
    "hotkey",
    [
        "windows+d",
        "cmd+d",
        "left windows+d",
        "right windows+d",
        "win",
    ],
)
def test_every_windows_key_spelling_is_rejected(hotkey):
    assert app._validate_hotkey(hotkey) is None


def test_a_windows_key_in_a_later_sequence_step_is_still_rejected():
    """A naive "check only the first step" implementation would miss this.

    keyboard.parse_hotkey("a, win+b") puts the Windows key in the SECOND step,
    not the first, so the whole parsed structure must be checked.
    """
    assert app._validate_hotkey("a, win+b") is None


def test_a_windows_key_hotkey_falls_back_to_the_default(monkeypatch):
    """win+alt+d "registers" but never fires, so it must fall back like an
    unparseable hotkey does — modeled on
    test_an_unparseable_hotkey_falls_back_to_the_default.
    """
    config.HOTKEY = "win+alt+d"
    registered = _record_registrations(monkeypatch)

    app._register_hotkey()

    assert registered == [config.DEFAULT_HOTKEY]
    assert config.HOTKEY == config.DEFAULT_HOTKEY
    assert app._hotkey_error


# --------------------------------------------------------------------------- #
# Low-RAM model lifecycle: preload=false, async load, idle unload
# --------------------------------------------------------------------------- #
class FakeTranscriber:
    """Records lifecycle calls made by app.py against the transcriber module."""

    def __init__(self, monkeypatch, loaded=False, loading=False):
        self.loaded = loaded
        self.loading = loading
        self.load_calls = 0
        self.preload_calls = 0
        self.unload_calls = []
        monkeypatch.setattr(app.transcriber, "is_loaded", lambda: self.loaded)
        monkeypatch.setattr(app.transcriber, "is_loading", lambda: self.loading)
        monkeypatch.setattr(app.transcriber, "load", self.load)
        monkeypatch.setattr(app.transcriber, "preload", self.preload)
        monkeypatch.setattr(app.transcriber, "unload", self.unload)

    def load(self):
        self.load_calls += 1
        self.loaded = True
        return 1.25

    def preload(self):
        self.preload_calls += 1
        self.loaded = True

    def unload(self, can_unload=None, guard_lock=None):
        ctx = guard_lock if guard_lock is not None else contextlib.nullcontext()
        with ctx:
            allowed = can_unload() if can_unload is not None else True
            self.unload_calls.append(allowed)
            if allowed:
                self.loaded = False
        return allowed


def _idle_timers():
    return [t for t in FakeTimer.instances if t.function == app._on_idle_timeout]


def _run_one_dictation(monkeypatch, audio="AUDIO", transcribe=lambda audio: "hi"):
    rec = FakeRecorder(audio=audio)
    monkeypatch.setattr(app, "recorder", rec)
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", SyncThread)
    monkeypatch.setattr(config, "USE_REFINER", False)
    monkeypatch.setattr(app, "transcribe", transcribe)
    monkeypatch.setattr(app, "paste_text", lambda text: None)
    app.on_hotkey()  # start
    app.on_hotkey()  # stop -> process inline
    return rec


def test_startup_without_preload_skips_the_model_and_is_ready(monkeypatch):
    fake = FakeTranscriber(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", RecordingThread)
    config.PRELOAD_MODEL = False
    config.USE_REFINER = False

    title = app._start_model_lifecycle()

    assert fake.preload_calls == 0
    assert RecordingThread.started == []
    assert title == app._idle_title()
    assert "Loading" not in title


def test_startup_without_preload_still_probes_ollama_when_refining(monkeypatch):
    fake = FakeTranscriber(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", SyncThread)
    probes = []
    monkeypatch.setattr(app.refiner, "probe", lambda: probes.append(True) or (True, "ok"))
    config.PRELOAD_MODEL = False
    config.USE_REFINER = True

    app._start_model_lifecycle()

    assert probes == [True]
    assert fake.preload_calls == 0


def test_startup_with_preload_spawns_the_preload_thread(monkeypatch):
    FakeTranscriber(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", RecordingThread)
    config.PRELOAD_MODEL = True

    title = app._start_model_lifecycle()

    assert RecordingThread.started == [app._preload_model]
    assert "Loading model" in title


def test_recording_start_loads_the_model_in_the_background_without_preload(monkeypatch):
    fake = FakeTranscriber(monkeypatch)
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", RecordingThread)
    config.PRELOAD_MODEL = False

    app.on_hotkey()

    assert RecordingThread.started == [app._load_model_async]
    RecordingThread.started[0]()
    assert fake.load_calls == 1


def test_recording_start_loads_in_the_background_when_idle_unload_is_on(monkeypatch):
    FakeTranscriber(monkeypatch)
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", RecordingThread)
    config.PRELOAD_MODEL = True
    config.IDLE_UNLOAD_MINUTES = 5

    app.on_hotkey()

    assert RecordingThread.started == [app._load_model_async]


@pytest.mark.parametrize("loaded, loading", [(True, False), (False, True)])
def test_recording_start_skips_the_background_load_when_not_needed(monkeypatch, loaded, loading):
    FakeTranscriber(monkeypatch, loaded=loaded, loading=loading)
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", RecordingThread)
    config.PRELOAD_MODEL = False

    app.on_hotkey()

    assert RecordingThread.started == []


def test_default_mode_never_loads_on_recording_start(monkeypatch):
    """preload=true, idle_unload=0: unchanged behaviour, no extra thread."""
    FakeTranscriber(monkeypatch)
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", RecordingThread)

    app.on_hotkey()

    assert RecordingThread.started == []


def test_mic_failure_does_not_start_a_background_load(monkeypatch):
    FakeTranscriber(monkeypatch)
    monkeypatch.setattr(app, "recorder", FakeRecorder(start_error=RuntimeError("no mic")))
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", RecordingThread)
    config.PRELOAD_MODEL = False
    config.IDLE_UNLOAD_MINUTES = 5

    app.on_hotkey()

    assert RecordingThread.started == []
    assert FakeTimer.instances == []


def test_async_load_failure_is_logged_not_raised(monkeypatch, caplog):
    def boom():
        raise RuntimeError("weights missing")

    monkeypatch.setattr(app.transcriber, "load", boom)

    with caplog.at_level("ERROR", logger="whisper-paste"):
        app._load_model_async()

    assert "Background model load failed" in caplog.text


def test_async_load_logs_its_duration(monkeypatch, caplog):
    FakeTranscriber(monkeypatch)

    with caplog.at_level("INFO", logger="whisper-paste"):
        app._load_model_async()

    assert "Async model load finished in 1.25s." in caplog.text


def test_preload_arms_the_idle_timer_when_idle_unload_is_on(monkeypatch):
    FakeTranscriber(monkeypatch)
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    config.USE_REFINER = False
    config.IDLE_UNLOAD_MINUTES = 5

    app._preload_model()

    timers = _idle_timers()
    assert len(timers) == 1
    assert timers[0].interval == 300.0
    assert timers[0].started is True
    assert timers[0].daemon is True
    assert app._idle_timer is timers[0]


def test_preload_does_not_arm_the_idle_timer_by_default(monkeypatch):
    FakeTranscriber(monkeypatch)
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    config.USE_REFINER = False

    app._preload_model()

    assert _idle_timers() == []
    assert app._idle_timer is None


def test_preload_does_not_arm_the_idle_timer_or_clobber_tray_mid_recording(monkeypatch):
    """M1 regression: preload finishing mid-recording must keep the Recording tooltip."""
    FakeTranscriber(monkeypatch)
    rec = FakeRecorder()
    rec._recording = True
    monkeypatch.setattr(app, "recorder", rec)
    tray = FakeTrayIcon()
    app.tray_icon = tray
    app.update_tray("recording")
    recording_title = tray.title
    config.USE_REFINER = False
    config.IDLE_UNLOAD_MINUTES = 5

    app._preload_model()

    assert _idle_timers() == []
    assert tray.title == recording_title


def test_preload_error_and_delayed_probe_do_not_clobber_active_tray(monkeypatch):
    """M1 regression: preload error or late Ollama probe never overwrites active state."""
    rec = FakeRecorder()
    monkeypatch.setattr(app, "recorder", rec)
    tray = FakeTrayIcon()
    app.tray_icon = tray

    def failing_preload():
        rec._recording = True
        app.update_tray("recording")
        raise RuntimeError("weights missing")

    def slow_probe():
        # Still recording when the probe returns.
        return (True, "ok")

    monkeypatch.setattr(app.transcriber, "preload", failing_preload)
    monkeypatch.setattr(app.refiner, "probe", slow_probe)
    config.USE_REFINER = True

    app._preload_model()

    assert "Recording" in tray.title

    # Also verify _sync_startup_title during processing and after shutdown.
    rec._recording = False
    app.processing = True
    app.update_tray("processing")
    processing_title = tray.title
    app._sync_startup_title()
    assert tray.title == processing_title


def test_background_load_thread_start_failure_does_not_escape_on_hotkey(monkeypatch, caplog):
    """M6 regression: thread exhaustion must not leak out of the keyboard hook."""
    FakeTranscriber(monkeypatch, loaded=False, loading=False)
    rec = FakeRecorder()
    monkeypatch.setattr(app, "recorder", rec)
    _capture_tray(monkeypatch)
    config.PRELOAD_MODEL = False

    class ExplodingThread:
        def __init__(self, target=None, daemon=None, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(app.threading, "Thread", ExplodingThread)

    with caplog.at_level("ERROR", logger="whisper-paste"):
        app.on_hotkey()

    assert rec.is_recording is True
    assert "Failed to start background model load" in caplog.text


def test_preload_logs_its_duration(monkeypatch, caplog):
    FakeTranscriber(monkeypatch)
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    config.USE_REFINER = False

    with caplog.at_level("INFO", logger="whisper-paste"):
        app._preload_model()

    assert re.search(r"Model preloaded and ready in \d+\.\d\ds\.", caplog.text)


@pytest.mark.parametrize("audio, transcribe", [
    ("AUDIO", lambda audio: "hi"),
    (None, lambda audio: "hi"),
    ("AUDIO", lambda audio: ""),
    ("AUDIO", lambda audio: (_ for _ in ()).throw(RuntimeError("boom"))),
], ids=["pasted", "no-audio", "no-speech", "error"])
def test_processing_completion_arms_the_idle_timer(monkeypatch, audio, transcribe):
    FakeTranscriber(monkeypatch, loaded=True)
    config.IDLE_UNLOAD_MINUTES = 0.5

    _run_one_dictation(monkeypatch, audio=audio, transcribe=transcribe)

    assert app.processing is False
    timers = _idle_timers()
    assert len(timers) == 1
    assert timers[0].interval == 30.0
    assert timers[0].started is True


def test_processing_completion_does_not_arm_by_default(monkeypatch):
    FakeTranscriber(monkeypatch, loaded=True)

    _run_one_dictation(monkeypatch)

    assert _idle_timers() == []


def test_idle_timeout_unloads_when_idle(monkeypatch):
    fake = FakeTranscriber(monkeypatch, loaded=True)
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    config.IDLE_UNLOAD_MINUTES = 5
    with app._state_lock:
        app._arm_idle_timer()
    timer = _idle_timers()[-1]

    timer.fire()

    assert fake.unload_calls == [True]
    assert fake.loaded is False
    assert app._idle_timer is None


def test_recording_start_cancels_the_idle_timer(monkeypatch):
    fake = FakeTranscriber(monkeypatch, loaded=True)
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", RecordingThread)
    config.IDLE_UNLOAD_MINUTES = 5
    with app._state_lock:
        app._arm_idle_timer()
    timer = _idle_timers()[-1]

    app.on_hotkey()  # start recording
    assert timer.cancelled is True
    assert app._idle_timer is None

    timer.fire()  # a late fire of the cancelled timer
    assert fake.unload_calls == []
    assert fake.loaded is True


def test_a_stale_generation_is_a_noop(monkeypatch):
    fake = FakeTranscriber(monkeypatch, loaded=True)
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    config.IDLE_UNLOAD_MINUTES = 5
    with app._state_lock:
        app._arm_idle_timer()
    stale = _idle_timers()[-1]
    with app._state_lock:
        app._arm_idle_timer()  # re-armed: the first timer is now stale
    current = _idle_timers()[-1]

    stale.fire()
    assert fake.unload_calls == []
    assert app._idle_timer is current

    current.fire()
    assert fake.unload_calls == [True]


@pytest.mark.parametrize("state", ["recording", "processing", "shutting_down"])
def test_idle_timeout_never_unloads_while_busy(monkeypatch, state):
    fake = FakeTranscriber(monkeypatch, loaded=True)
    rec = FakeRecorder()
    monkeypatch.setattr(app, "recorder", rec)
    config.IDLE_UNLOAD_MINUTES = 5
    with app._state_lock:
        app._arm_idle_timer()
    timer = _idle_timers()[-1]
    if state == "recording":
        rec._recording = True
    elif state == "processing":
        app.processing = True
    else:
        app._shutting_down = True

    timer.fire()

    assert fake.unload_calls == []
    assert fake.loaded is True


def test_the_unload_veto_rechecks_state_atomically(monkeypatch):
    """H2 regression: recording cannot start between the veto and _model = None."""
    real_thread = threading.Thread
    rec = FakeRecorder()
    monkeypatch.setattr(app, "recorder", rec)
    _capture_tray(monkeypatch)
    monkeypatch.setattr(app.threading, "Thread", RecordingThread)
    config.IDLE_UNLOAD_MINUTES = 5

    # Use real transcriber.unload + a real threading.Lock for _state_lock so a
    # concurrent hotkey attempt genuinely blocks until _model is cleared.
    real_lock = threading.Lock()
    monkeypatch.setattr(app, "_state_lock", real_lock)
    monkeypatch.setattr(app.transcriber, "_model", object())
    monkeypatch.setattr(app.transcriber, "_backend", "faster-whisper")
    monkeypatch.setattr(app.transcriber, "_in_use", 0)

    veto_entered = threading.Event()
    release_veto = threading.Event()
    orig_check = app._is_idle_for_generation_locked

    def blocking_check(gen):
        veto_entered.set()
        assert release_veto.wait(5)
        return orig_check(gen)

    monkeypatch.setattr(app, "_is_idle_for_generation_locked", blocking_check)
    with app._state_lock:
        app._arm_idle_timer()
    timer = _idle_timers()[-1]

    unload_thread = real_thread(target=timer.fire)
    hotkey_thread = real_thread(target=app.on_hotkey)
    unload_thread.start()
    assert veto_entered.wait(5)

    # Start hotkey while unload holds _state_lock at the veto: hotkey must block
    # until unload finishes clearing _model, then see is_loaded() == False and
    # schedule the background reload.
    hotkey_thread.start()
    release_veto.set()
    unload_thread.join(5)
    hotkey_thread.join(5)
    assert not unload_thread.is_alive()
    assert not hotkey_thread.is_alive()

    assert rec.is_recording is True
    assert app.transcriber.is_loaded() is False
    assert RecordingThread.started == [app._load_model_async]


def test_idle_timeout_survives_an_unload_error(monkeypatch, caplog):
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    config.IDLE_UNLOAD_MINUTES = 5

    def boom(can_unload=None, guard_lock=None):
        raise RuntimeError("free failed")

    monkeypatch.setattr(app.transcriber, "unload", boom)
    with app._state_lock:
        app._arm_idle_timer()

    with caplog.at_level("ERROR", logger="whisper-paste"):
        _idle_timers()[-1].fire()  # must not raise out of the timer thread

    assert "Idle model unload failed" in caplog.text


def test_shutdown_cancels_both_timers_and_blocks_late_callbacks(monkeypatch):
    """M2 regression: late record timer, late idle timer, and queued hotkey no-op after shutdown."""
    fake = FakeTranscriber(monkeypatch, loaded=True)
    rec = FakeRecorder()
    rec._recording = True
    monkeypatch.setattr(app, "recorder", rec)
    monkeypatch.setattr(app.keyboard, "unhook_all", lambda: None)
    monkeypatch.setattr(app.threading, "Thread", RecordingThread)
    config.IDLE_UNLOAD_MINUTES = 5
    with app._state_lock:
        app._start_record_timer()
        app._arm_idle_timer()
    record_timer = app._record_timer
    idle_timer = app._idle_timer

    app._shutdown()

    assert record_timer.cancelled is True
    assert idle_timer.cancelled is True
    assert app._record_timer is None
    assert app._idle_timer is None

    # Late idle timer fire after shutdown must not unload.
    idle_timer.fire()
    assert fake.unload_calls == []

    # Late record timeout after shutdown must not start processing.
    record_timer.fire()
    assert app.processing is False
    assert RecordingThread.started == []

    # Queued hotkey after shutdown must neither stop nor start a new recording.
    app.on_hotkey()
    assert app.processing is False
    rec._recording = False
    app.on_hotkey()
    assert rec.start_calls == 0
    assert app._record_timer is None


def test_idle_timer_is_not_armed_after_shutdown(monkeypatch):
    monkeypatch.setattr(app, "recorder", FakeRecorder())
    config.IDLE_UNLOAD_MINUTES = 5
    app._shutting_down = True

    with app._state_lock:
        app._arm_idle_timer()

    assert _idle_timers() == []
