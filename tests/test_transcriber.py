"""Tests for the transcriber — real whisper backends are replaced via sys.modules."""

import os
import re
import sys
import threading
import time
import types

import numpy as np
import pytest

from whisper_paste import bundle
from whisper_paste import config
from whisper_paste import model_cache
from whisper_paste import transcriber


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    """Reset lazy model globals and restore mutated config flags around each test.

    WHISPER_MODEL is saved/restored too: config is process-global and mutated in
    place, so a test that leaves a model name behind would surface as a failure
    in an unrelated file (tests/test_cli.py).
    """
    transcriber._model = None
    transcriber._backend = None
    transcriber._in_use = 0
    transcriber._loading = False
    monkeypatch.setattr(
        transcriber.model_cache,
        "ensure_model",
        lambda name: os.path.join("managed-models", name),
    )
    saved_gpu = config.USE_GPU
    saved_lang = config.WHISPER_LANGUAGE
    saved_model = config.WHISPER_MODEL
    saved_beam = config.BEAM_SIZE
    yield
    transcriber._model = None
    transcriber._backend = None
    transcriber._in_use = 0
    transcriber._loading = False
    config.BEAM_SIZE = saved_beam
    config.USE_GPU = saved_gpu
    config.WHISPER_LANGUAGE = saved_lang
    config.WHISPER_MODEL = saved_model


@pytest.fixture
def frozen(monkeypatch, tmp_path):
    """Pose as a PyInstaller onedir bundle rooted at tmp_path (see tests/test_bundle.py)."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_internal"), raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "WhisperPaste.exe"))
    return tmp_path


class _Seg:
    def __init__(self, text):
        self.text = text


def _install_faster_whisper(monkeypatch, model_cls):
    mod = types.ModuleType("faster_whisper")
    mod.WhisperModel = model_cls
    monkeypatch.setitem(sys.modules, "faster_whisper", mod)


def _install_whisper_cpp(monkeypatch, model_cls):
    pkg = types.ModuleType("pywhispercpp")
    model_mod = types.ModuleType("pywhispercpp.model")
    model_mod.Model = model_cls
    pkg.model = model_mod
    monkeypatch.setitem(sys.modules, "pywhispercpp", pkg)
    monkeypatch.setitem(sys.modules, "pywhispercpp.model", model_mod)


def test_faster_whisper_branch(monkeypatch):
    config.USE_GPU = False
    config.WHISPER_LANGUAGE = "en"
    calls = {}

    class FakeModel:
        def __init__(self, *args, **kwargs):
            calls["init"] = (args, kwargs)

        def transcribe(self, audio, language=None, beam_size=None, vad_filter=None):
            calls["audio"] = audio
            calls["language"] = language
            calls["beam_size"] = beam_size
            calls["vad_filter"] = vad_filter
            return ([_Seg("hello"), _Seg("world")], object())

    _install_faster_whisper(monkeypatch, FakeModel)

    audio = np.zeros(10, dtype=np.float32)
    result = transcriber.transcribe(audio)

    assert result == "hello world"
    assert transcriber._backend == "faster-whisper"
    assert calls["audio"] is audio
    assert calls["language"] == "en"
    assert calls["beam_size"] == config.BEAM_SIZE
    assert calls["vad_filter"] is True


def test_whisper_cpp_branch(monkeypatch):
    config.USE_GPU = True
    config.WHISPER_LANGUAGE = "fr"
    calls = {}

    class FakeModel:
        def __init__(self, *args, **kwargs):
            calls["init"] = (args, kwargs)

        def transcribe(self, media, **kwargs):
            calls["media"] = media
            calls["kwargs"] = kwargs
            return [_Seg("bonjour"), _Seg("monde")]

    _install_whisper_cpp(monkeypatch, FakeModel)

    audio = np.zeros(10, dtype=np.float32)
    result = transcriber.transcribe(audio)

    assert result == "bonjour monde"
    assert transcriber._backend == "whisper.cpp"
    assert calls["media"] is audio
    assert calls["kwargs"].get("language") == "fr"


def test_whisper_cpp_auto_detects_when_language_unset(monkeypatch):
    """No --lang must mean auto-detect on whisper.cpp too, not its 'en' default.

    whisper.cpp's own default for params.language is "en", so omitting the kwarg
    silently forces English. Passing "" is what makes it run language detection
    (it rejects "auto"), matching the faster-whisper branch's language=None.
    """
    config.USE_GPU = True
    config.WHISPER_LANGUAGE = None
    calls = {}

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, media, **kwargs):
            calls["kwargs"] = kwargs
            return [_Seg("hola")]

    _install_whisper_cpp(monkeypatch, FakeModel)

    transcriber.transcribe(np.zeros(10, dtype=np.float32))

    assert calls["kwargs"].get("language") == ""


def test_model_loaded_exactly_once_under_concurrency(monkeypatch):
    config.USE_GPU = False
    config.WHISPER_LANGUAGE = None
    init_count = {"n": 0}

    class SlowModel:
        def __init__(self, *args, **kwargs):
            # Sleep to widen the race window so a missing lock would load twice.
            time.sleep(0.05)
            init_count["n"] += 1

        def transcribe(self, audio, **kwargs):
            return ([], object())

    _install_faster_whisper(monkeypatch, SlowModel)

    audio = np.zeros(10, dtype=np.float32)
    errors = []

    def worker():
        try:
            transcriber.transcribe(audio)
        except Exception as exc:  # pragma: no cover - surfaced via assert below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert init_count["n"] == 1


def test_preload_runs_one_warmup(monkeypatch):
    config.USE_GPU = False
    config.WHISPER_LANGUAGE = None
    calls = {"n": 0, "len": None}

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, audio, **kwargs):
            calls["n"] += 1
            calls["len"] = len(audio)
            return ([], object())

    _install_faster_whisper(monkeypatch, FakeModel)

    transcriber.preload()

    assert calls["n"] == 1
    assert calls["len"] == 8000


def test_preload_warmup_failure_does_not_raise(monkeypatch):
    config.USE_GPU = False
    config.WHISPER_LANGUAGE = None

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, audio, **kwargs):
            raise RuntimeError("warm-up boom")

    _install_faster_whisper(monkeypatch, FakeModel)

    # Must not raise despite the transcription failure.
    transcriber.preload()
    assert transcriber._model is not None


def _install_recording_faster_whisper(monkeypatch, calls):
    class FakeModel:
        def __init__(self, *args, **kwargs):
            calls["init"] = (args, kwargs)

        def transcribe(self, audio, **kwargs):
            return ([], object())

    _install_faster_whisper(monkeypatch, FakeModel)


def test_frozen_loads_the_bundled_model_directory(monkeypatch, frozen):
    """A shipped model must be loaded from disk, not re-downloaded by name.

    WhisperModel accepts a directory as its first argument, which is what makes
    swapping the bare name for the bundled path safe.
    """
    config.USE_GPU = False
    model_dir = frozen / "models" / "small"
    model_dir.mkdir(parents=True)
    config.WHISPER_MODEL = "small"
    calls = {}
    _install_recording_faster_whisper(monkeypatch, calls)

    transcriber._get_model()

    args, kwargs = calls["init"]
    assert os.path.normcase(args[0]) == os.path.normcase(str(model_dir))
    assert kwargs == {"device": "cpu", "compute_type": "int8"}


def test_source_checkout_uses_the_managed_model_cache(monkeypatch):
    config.USE_GPU = False
    config.WHISPER_MODEL = "small"
    calls = {}
    _install_recording_faster_whisper(monkeypatch, calls)

    assert bundle.is_frozen() is False

    transcriber._get_model()

    args, kwargs = calls["init"]
    assert os.path.normcase(args[0]) == os.path.normcase(
        os.path.join("managed-models", "small")
    )
    assert kwargs == {"device": "cpu", "compute_type": "int8"}


def test_local_model_path_is_passed_to_faster_whisper_as_a_string(
    monkeypatch, tmp_path
):
    """ctranslate2's local-path binding accepts str, not pathlib.Path."""
    config.USE_GPU = False
    config.WHISPER_MODEL = "small"
    managed_model = tmp_path / "managed-model"
    calls = {}
    monkeypatch.setattr(
        transcriber.model_cache,
        "ensure_model",
        lambda name: managed_model,
    )
    _install_recording_faster_whisper(monkeypatch, calls)

    transcriber._get_model()

    args, _kwargs = calls["init"]
    assert args[0] == str(managed_model)
    assert isinstance(args[0], str)


def test_explicit_existing_local_model_directory_precedes_managed_cache(
    monkeypatch, tmp_path
):
    config.USE_GPU = False
    local_model = tmp_path / "my-model"
    local_model.mkdir()
    config.WHISPER_MODEL = str(local_model)
    calls = {}
    _install_recording_faster_whisper(monkeypatch, calls)

    transcriber._get_model()

    args, _kwargs = calls["init"]
    assert os.path.normcase(args[0]) == os.path.normcase(str(local_model))


def test_unknown_model_is_rejected_before_whisper_model(monkeypatch):
    """Unknown names must never reach faster-whisper's unpinned downloader."""
    config.USE_GPU = False
    config.WHISPER_MODEL = "medium"
    constructed = []

    class FakeModel:
        def __init__(self, *args, **kwargs):
            constructed.append((args, kwargs))

    _install_faster_whisper(monkeypatch, FakeModel)
    monkeypatch.setattr(
        transcriber.model_cache,
        "ensure_model",
        lambda name: (_ for _ in ()).throw(
            model_cache.ModelDownloadError(
                "Model 'medium' is not in the trusted manifest; use a supported model or local directory."
            )
        ),
    )

    with pytest.raises(model_cache.ModelDownloadError, match="trusted manifest"):
        transcriber._get_model()

    assert constructed == []


def test_gpu_is_rejected_when_frozen_before_importing_pywhispercpp(monkeypatch, frozen):
    """--gpu must fail with the actionable message, not a bare ModuleNotFoundError.

    A perfectly working fake pywhispercpp is installed on purpose: the model
    never being constructed is what proves the check runs *before* the import,
    which is the only placement where a source-built Vulkan wheel is irrelevant.
    """
    config.USE_GPU = True
    constructed = []

    class FakeModel:
        def __init__(self, *args, **kwargs):
            constructed.append(args)

        def transcribe(self, media, **kwargs):
            return []

    _install_whisper_cpp(monkeypatch, FakeModel)

    with pytest.raises(RuntimeError, match=re.escape("not available in the portable build")):
        transcriber._get_model()

    assert constructed == []
    assert transcriber._model is None


def test_gpu_from_source_still_loads_whisper_cpp(monkeypatch):
    """The frozen guard must not touch the source path --gpu was built for."""
    config.USE_GPU = True
    config.WHISPER_MODEL = "small"
    calls = {}

    class FakeModel:
        def __init__(self, *args, **kwargs):
            calls["init"] = (args, kwargs)

        def transcribe(self, media, **kwargs):
            return []

    _install_whisper_cpp(monkeypatch, FakeModel)

    assert bundle.is_frozen() is False

    transcriber._get_model()

    assert transcriber._backend == "whisper.cpp"
    assert calls["init"][0] == ("small",)


# --------------------------------------------------------------------------- #
# Low-resource tuning: beam size, load/unload lifecycle, load timing
# --------------------------------------------------------------------------- #
class _CountingModel:
    """faster-whisper stand-in that counts constructions."""

    inits = 0

    def __init__(self, *args, **kwargs):
        time.sleep(0.002)  # a cold load must measure as > 0 seconds
        type(self).inits += 1

    def transcribe(self, audio, **kwargs):
        return ([_Seg("ok")], object())


@pytest.fixture
def counting_model(monkeypatch):
    config.USE_GPU = False
    config.WHISPER_LANGUAGE = None

    class Model(_CountingModel):
        inits = 0

    _install_faster_whisper(monkeypatch, Model)
    return Model


def test_beam_size_is_read_at_call_time(monkeypatch):
    config.USE_GPU = False
    config.BEAM_SIZE = 1
    seen = {}

    class FakeModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, audio, **kwargs):
            seen["beam_size"] = kwargs.get("beam_size")
            return ([], object())

    _install_faster_whisper(monkeypatch, FakeModel)

    transcriber.transcribe(np.zeros(10, dtype=np.float32))

    assert seen["beam_size"] == 1


def test_load_loads_once_and_reports_elapsed_time(counting_model, caplog):
    with caplog.at_level("INFO", logger=transcriber.logger.name):
        first = transcriber.load()
        second = transcriber.load()

    assert first > 0
    assert second == 0.0
    assert counting_model.inits == 1
    assert re.search(r"faster-whisper model loaded in \d+\.\d\ds\.", caplog.text)


def test_is_loaded_tracks_load_unload_reload(counting_model):
    assert transcriber.is_loaded() is False
    assert transcriber.is_loading() is False

    transcriber.load()
    assert transcriber.is_loaded() is True

    assert transcriber.unload() is True
    assert transcriber.is_loaded() is False

    transcriber.load()
    assert transcriber.is_loaded() is True
    assert counting_model.inits == 2


def test_unload_clears_state_and_transcribe_reloads(counting_model, caplog):
    transcriber.load()

    with caplog.at_level("INFO", logger=transcriber.logger.name):
        assert transcriber.unload() is True
    assert transcriber._model is None
    assert transcriber._backend is None
    assert "Whisper model unloaded." in caplog.text
    assert transcriber.unload() is False

    assert transcriber.transcribe(np.zeros(10, dtype=np.float32)) == "ok"
    assert transcriber.is_loaded() is True
    assert counting_model.inits == 2


def test_unload_refuses_while_a_transcription_is_running(monkeypatch):
    config.USE_GPU = False
    entered = threading.Event()
    release = threading.Event()

    class BlockingModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, audio, **kwargs):
            entered.set()
            assert release.wait(5)
            return ([_Seg("done")], object())

    _install_faster_whisper(monkeypatch, BlockingModel)
    result = {}
    worker = threading.Thread(
        target=lambda: result.update(text=transcriber.transcribe(np.zeros(10, dtype=np.float32)))
    )
    worker.start()
    try:
        assert entered.wait(5)
        assert transcriber._in_use == 1

        assert transcriber.unload() is False
        assert transcriber.is_loaded() is True
    finally:
        release.set()
        worker.join(5)
        assert not worker.is_alive()

    assert result["text"] == "done"
    assert transcriber._in_use == 0
    assert transcriber.unload() is True


def test_unload_refuses_while_lazy_segment_generator_is_iterating(monkeypatch):
    """faster-whisper yields segments lazily; _in_use must cover iteration too."""
    config.USE_GPU = False
    iter_entered = threading.Event()
    release = threading.Event()

    class LazyModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, audio, **kwargs):
            def gen():
                iter_entered.set()
                assert release.wait(5)
                yield _Seg("lazy")
            return (gen(), object())

    _install_faster_whisper(monkeypatch, LazyModel)
    result = {}
    worker = threading.Thread(
        target=lambda: result.update(text=transcriber.transcribe(np.zeros(10, dtype=np.float32)))
    )
    worker.start()
    try:
        assert iter_entered.wait(5)
        assert transcriber._in_use == 1
        assert transcriber.unload() is False
        assert transcriber.is_loaded() is True
    finally:
        release.set()
        worker.join(5)
        assert not worker.is_alive()

    assert result["text"] == "lazy"
    assert transcriber._in_use == 0
    assert transcriber.unload() is True


def test_in_use_is_released_when_lazy_segment_generator_raises(monkeypatch):
    config.USE_GPU = False

    class FailingLazyModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, audio, **kwargs):
            def gen():
                yield _Seg("partial")
                raise RuntimeError("mid-stream boom")
            return (gen(), object())

    _install_faster_whisper(monkeypatch, FailingLazyModel)

    with pytest.raises(RuntimeError, match="mid-stream boom"):
        transcriber.transcribe(np.zeros(10, dtype=np.float32))

    assert transcriber._in_use == 0
    assert transcriber.unload() is True


def test_in_use_is_released_when_transcription_raises(monkeypatch):
    config.USE_GPU = False

    class FailingModel:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, audio, **kwargs):
            raise RuntimeError("decode boom")

    _install_faster_whisper(monkeypatch, FailingModel)

    with pytest.raises(RuntimeError):
        transcriber.transcribe(np.zeros(10, dtype=np.float32))

    assert transcriber._in_use == 0
    assert transcriber.unload() is True


def test_unload_respects_the_can_unload_veto(counting_model):
    transcriber.load()

    assert transcriber.unload(can_unload=lambda: False) is False
    assert transcriber.is_loaded() is True

    assert transcriber.unload(can_unload=lambda: True) is True
    assert transcriber.is_loaded() is False


def test_is_loading_is_true_only_while_weights_load(monkeypatch):
    config.USE_GPU = False
    entered = threading.Event()
    release = threading.Event()

    class SlowModel:
        def __init__(self, *args, **kwargs):
            entered.set()
            assert release.wait(5)

    _install_faster_whisper(monkeypatch, SlowModel)
    worker = threading.Thread(target=transcriber.load)
    worker.start()
    try:
        assert entered.wait(5)
        assert transcriber.is_loading() is True
        assert transcriber.is_loaded() is False
    finally:
        release.set()
        worker.join(5)

    assert transcriber.is_loading() is False
    assert transcriber.is_loaded() is True


def test_failed_load_clears_the_loading_flag(monkeypatch):
    config.USE_GPU = False

    class BrokenModel:
        def __init__(self, *args, **kwargs):
            raise OSError("weights missing")

    _install_faster_whisper(monkeypatch, BrokenModel)

    with pytest.raises(OSError):
        transcriber.load()

    assert transcriber.is_loading() is False
    assert transcriber.is_loaded() is False


def test_unload_holds_guard_lock_across_veto_and_model_detachment(counting_model):
    """H2 regression: guard_lock stays held from veto until _model is None."""
    transcriber.load()
    lock = threading.Lock()
    events = []

    class TrackingLock:
        def __enter__(self):
            lock.acquire()
            events.append(("enter", transcriber._model is not None))
            return self

        def __exit__(self, *exc):
            events.append(("exit", transcriber._model is not None))
            lock.release()

    def veto():
        assert lock.locked()
        events.append(("veto", transcriber._model is not None))
        return True

    assert transcriber.unload(can_unload=veto, guard_lock=TrackingLock()) is True
    assert events == [("enter", True), ("veto", True), ("exit", False)]
    assert transcriber.is_loaded() is False


def test_concurrent_load_and_transcribe_load_exactly_once(counting_model):
    errors = []

    def run(target):
        try:
            target()
        except Exception as exc:  # pragma: no cover - surfaced via assert below
            errors.append(exc)

    audio = np.zeros(10, dtype=np.float32)
    threads = [threading.Thread(target=run, args=(transcriber.load,)) for _ in range(4)]
    threads += [
        threading.Thread(target=run, args=(lambda: transcriber.transcribe(audio),))
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
        assert not t.is_alive()

    assert errors == []
    assert counting_model.inits == 1
    assert transcriber._in_use == 0
