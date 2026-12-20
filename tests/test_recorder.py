"""Tests for the Recorder — sounddevice.InputStream is mocked so no mic is needed."""

import numpy as np
import pytest
import sounddevice

from whisper_paste.recorder import Recorder


def _make_fake_stream(store, start=None, stop=None, close=None):
    """Return a FakeInputStream class that records the created instance in `store`."""

    class FakeInputStream:
        def __init__(self, **kwargs):
            self.callback = kwargs["callback"]
            self.started = False
            self.closed = False
            self.close_calls = 0
            store["stream"] = self

        def start(self):
            if start is not None:
                start(self)
            self.started = True

        def stop(self):
            if stop is not None:
                stop(self)
            self.started = False

        def close(self):
            self.close_calls += 1
            if close is not None:
                close(self)
            self.closed = True

    return FakeInputStream


def test_stop_returns_concatenated_1d_float32_array(monkeypatch):
    store = {}
    monkeypatch.setattr(sounddevice, "InputStream", _make_fake_stream(store))

    rec = Recorder()
    rec.start()
    assert rec.is_recording is True

    stream = store["stream"]
    # Frames arrive shaped (n, 1) from a mono InputStream.
    stream.callback(np.array([[0.1], [0.2]], dtype=np.float32), 2, None, None)
    stream.callback(np.array([[0.3]], dtype=np.float32), 1, None, None)

    audio = rec.stop()

    assert isinstance(audio, np.ndarray)
    assert audio.dtype == np.float32
    assert audio.ndim == 1
    assert np.allclose(audio, [0.1, 0.2, 0.3])
    assert rec.is_recording is False
    assert stream.closed is True


def test_stop_with_no_frames_returns_none(monkeypatch):
    store = {}
    monkeypatch.setattr(sounddevice, "InputStream", _make_fake_stream(store))

    rec = Recorder()
    rec.start()
    audio = rec.stop()

    assert audio is None


def test_start_failure_leaves_recorder_not_recording(monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("no microphone")

    monkeypatch.setattr(sounddevice, "InputStream", boom)

    rec = Recorder()
    with pytest.raises(RuntimeError):
        rec.start()

    assert rec.is_recording is False


def test_start_failure_on_stream_start(monkeypatch):
    """If .start() raises after construction, the stream is closed and idle."""
    store = {}

    def raising_start(self):
        raise RuntimeError("device busy")

    monkeypatch.setattr(
        sounddevice, "InputStream", _make_fake_stream(store, start=raising_start)
    )

    rec = Recorder()
    with pytest.raises(RuntimeError, match="device busy"):
        rec.start()

    assert rec.is_recording is False
    assert store["stream"].close_calls == 1
    assert store["stream"].closed is True


def test_start_failure_cleanup_error_preserves_original_exception(monkeypatch):
    """If close() also raises during failed-start cleanup, keep the start error."""
    store = {}

    def raising_start(self):
        raise RuntimeError("original start error")

    def raising_close(self):
        raise OSError("close failed")

    monkeypatch.setattr(
        sounddevice,
        "InputStream",
        _make_fake_stream(store, start=raising_start, close=raising_close),
    )

    rec = Recorder()
    with pytest.raises(RuntimeError, match="original start error"):
        rec.start()

    assert rec.is_recording is False
    assert store["stream"].close_calls == 1


def test_start_succeeds_after_failed_start(monkeypatch):
    store = {}
    attempts = {"count": 0}

    def flaky_start(self):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("transient error")

    monkeypatch.setattr(
        sounddevice, "InputStream", _make_fake_stream(store, start=flaky_start)
    )

    rec = Recorder()
    with pytest.raises(RuntimeError, match="transient error"):
        rec.start()
    first_stream = store["stream"]
    assert first_stream.close_calls == 1

    rec.start()
    assert rec.is_recording is True
    assert store["stream"] is not first_stream
    rec.stop()
    assert store["stream"].close_calls == 1


def test_stop_closes_stream_even_when_stream_stop_raises(monkeypatch):
    store = {}

    def raising_stop(self):
        raise RuntimeError("stop failed")

    monkeypatch.setattr(
        sounddevice, "InputStream", _make_fake_stream(store, stop=raising_stop)
    )

    rec = Recorder()
    rec.start()
    stream = store["stream"]

    with pytest.raises(RuntimeError, match="stop failed"):
        rec.stop()

    assert rec.is_recording is False
    assert rec._stream is None
    assert stream.close_calls == 1
    assert stream.closed is True


def test_stop_cleanup_error_preserves_original_stop_exception(monkeypatch):
    """If close() also raises after stop() fails, keep the original stop error."""
    store = {}

    def raising_stop(self):
        raise RuntimeError("original stop error")

    def raising_close(self):
        raise OSError("close failed")

    monkeypatch.setattr(
        sounddevice,
        "InputStream",
        _make_fake_stream(store, stop=raising_stop, close=raising_close),
    )

    rec = Recorder()
    rec.start()
    stream = store["stream"]

    with pytest.raises(RuntimeError, match="original stop error"):
        rec.stop()

    assert rec.is_recording is False
    assert rec._stream is None
    assert stream.close_calls == 1
