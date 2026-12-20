"""Tests for log placement and for keeping transcripts out of the log.

The log is a durable plaintext artifact: everything dictated would otherwise be
persisted forever, and its file permissions would depend on wherever the repo
happened to be cloned. These tests pin both behaviours.
"""

import logging
import os
import re

import pytest

from whisper_paste import app
from whisper_paste import config


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
class _FakeRecorder:
    is_recording = False

    def stop(self):
        return "AUDIO"


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)

    @property
    def messages(self):
        return [r.getMessage() for r in self.records]


@pytest.fixture(autouse=True)
def restore_logging():
    """_setup_logging() rewires the root logger; put it back afterwards."""
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_root_level = root.level
    app_logger = logging.getLogger("whisper-paste")
    saved_app_level = app_logger.level
    saved_log_dir = config.LOG_DIR
    saved_log_transcripts = config.LOG_TRANSCRIPTS
    yield
    root.handlers[:] = saved_handlers
    root.setLevel(saved_root_level)
    app_logger.setLevel(saved_app_level)
    config.LOG_DIR = saved_log_dir
    config.LOG_TRANSCRIPTS = saved_log_transcripts


def _run_pipeline(monkeypatch, transcript, level, refined=None):
    """Run process_recording with fake collaborators; return the log messages.

    With `refined` set, refinement is enabled and returns that text.
    """
    monkeypatch.setattr(app, "recorder", _FakeRecorder())
    monkeypatch.setattr(app, "transcribe", lambda audio: transcript)
    monkeypatch.setattr(app, "paste_text", lambda text: None)
    monkeypatch.setattr(app, "update_tray", lambda state, tooltip=None: None)
    monkeypatch.setattr(config, "USE_REFINER", refined is not None)
    monkeypatch.setattr(app, "refine", lambda text: refined)

    logger = logging.getLogger("whisper-paste")
    handler = _Capture()
    logger.setLevel(level)
    logger.addHandler(handler)
    try:
        app.process_recording()
    finally:
        logger.removeHandler(handler)
    return handler.messages


# --------------------------------------------------------------------------- #
# Where the log lives
# --------------------------------------------------------------------------- #
def test_log_dir_defaults_to_a_private_per_user_directory(monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", None)
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\someone\AppData\Local")

    resolved = app._resolve_log_dir()

    assert resolved == os.path.join(
        r"C:\Users\someone\AppData\Local", "WhisperPaste", "logs"
    )


def test_log_dir_is_not_inside_the_repository_by_default(monkeypatch):
    """The whole point: the log must not inherit the clone location's ACL."""
    monkeypatch.setattr(config, "LOG_DIR", None)
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\someone\AppData\Local")

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(app.__file__)))

    assert not app._resolve_log_dir().startswith(repo_root)


def test_configured_log_dir_overrides_the_default(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LOG_DIR", str(tmp_path))

    assert app._resolve_log_dir() == str(tmp_path)


def test_log_dir_falls_back_to_home_when_localappdata_is_absent(monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", None)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    assert app._resolve_log_dir().startswith(os.path.expanduser("~"))


# --------------------------------------------------------------------------- #
# What goes into it
# --------------------------------------------------------------------------- #
def test_transcript_text_is_not_logged_by_default(monkeypatch):
    secret = "my banking password is hunter two"

    messages = _run_pipeline(monkeypatch, secret, level=logging.INFO)

    assert not any(secret in m for m in messages)
    # Metadata is still logged so the pipeline stays debuggable.
    assert any("chars" in m for m in messages)


def test_stage_timings_are_logged_with_durations_and_char_counts(monkeypatch):
    messages = _run_pipeline(monkeypatch, "hello world", level=logging.INFO)

    assert any(re.fullmatch(r"Transcript ready \(11 chars, \d+\.\d\ds\)\.", m) for m in messages)
    assert any(re.fullmatch(r"Text pasted \(11 chars, \d+\.\d\ds\)\.", m) for m in messages)
    assert any(re.fullmatch(
        r"Pipeline timing: transcribe=\d+\.\d\ds, refine=skipped, "
        r"paste=\d+\.\d\ds, total=\d+\.\d\ds \(11 chars\)\.", m) for m in messages)
    assert not any(m.startswith("Refined transcript") for m in messages)


def test_refinement_timing_is_logged_when_enabled(monkeypatch):
    messages = _run_pipeline(monkeypatch, "um hello world", level=logging.INFO,
                             refined="Hello, world.")

    assert any(re.fullmatch(r"Refined transcript \(13 chars, \d+\.\d\ds\)\.", m) for m in messages)
    assert any(re.fullmatch(r"Text pasted \(13 chars, \d+\.\d\ds\)\.", m) for m in messages)
    assert any(re.search(r"refine=\d+\.\d\ds,", m) for m in messages)


def test_timing_logs_never_contain_transcript_text(monkeypatch):
    raw = "my banking password is hunter two"
    refined = "My banking password is Hunter Two."

    handler = _Capture()
    logging.getLogger("whisper-paste").addHandler(handler)
    try:
        _run_pipeline(monkeypatch, raw, level=logging.INFO, refined=refined)
    finally:
        logging.getLogger("whisper-paste").removeHandler(handler)

    info = [r.getMessage() for r in handler.records if r.levelno >= logging.INFO]
    assert any("Pipeline timing" in m for m in info)
    for message in info:
        assert raw not in message
        assert refined not in message
        assert "hunter" not in message.lower()


def test_transcript_text_is_logged_when_explicitly_enabled(monkeypatch):
    secret = "my banking password is hunter two"

    messages = _run_pipeline(monkeypatch, secret, level=logging.DEBUG)

    assert any(secret in m for m in messages)


def test_setup_logging_enables_transcript_debug_only_when_configured(monkeypatch, tmp_path):
    app_logger = logging.getLogger("whisper-paste")

    monkeypatch.setattr(config, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", False)
    app._setup_logging()
    assert app_logger.isEnabledFor(logging.DEBUG) is False

    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", True)
    app._setup_logging()
    assert app_logger.isEnabledFor(logging.DEBUG) is True


def test_setup_logging_writes_into_the_resolved_directory(monkeypatch, tmp_path):
    log_dir = tmp_path / "nested"
    monkeypatch.setattr(config, "LOG_DIR", str(log_dir))
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", False)

    app._setup_logging()
    logging.getLogger("whisper-paste").info("hello")

    assert (log_dir / "whisper-paste.log").exists()


# --------------------------------------------------------------------------- #
# Windowed process (pythonw.exe / PyInstaller --windowed): sys.stderr is None
#
# A StreamHandler built on a None stream does not crash — emit() raises
# AttributeError and Handler.handleError checks `if raiseExceptions and
# sys.stderr:`, sees None and returns. Every record would then be discarded
# silently, so the handler must not be created at all.
# --------------------------------------------------------------------------- #
def _console_handlers(root):
    """Plain StreamHandlers only.

    `type(...) is` and NOT isinstance: RotatingFileHandler -> FileHandler ->
    StreamHandler, so an isinstance check matches the file handler too and the
    assertions below would pass vacuously.
    """
    return [h for h in root.handlers if type(h) is logging.StreamHandler]


def test_no_console_handler_when_stderr_is_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", False)
    monkeypatch.setattr(app.sys, "stderr", None)

    app._setup_logging()

    assert _console_handlers(logging.getLogger()) == []


def test_log_file_is_still_written_when_stderr_is_missing(monkeypatch, tmp_path):
    """The rotating file is the real log — it must survive losing the console."""
    log_dir = tmp_path / "nested"
    monkeypatch.setattr(config, "LOG_DIR", str(log_dir))
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", False)
    monkeypatch.setattr(app.sys, "stderr", None)

    app._setup_logging()
    logging.getLogger("whisper-paste").info("hello from a windowed process")

    log_file = log_dir / "whisper-paste.log"
    assert log_file.exists()
    assert "hello from a windowed process" in log_file.read_text(encoding="utf-8")


def test_console_handler_is_added_when_stderr_exists(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", False)

    app._setup_logging()

    assert len(_console_handlers(logging.getLogger())) == 1
