"""Speech-to-text transcription — supports faster-whisper (CPU) and whisper.cpp (GPU/Vulkan)."""

import contextlib
import gc
import logging
import os
import threading
import time

import numpy as np

from whisper_paste import bundle
from whisper_paste import config
from whisper_paste import model_cache

logger = logging.getLogger(__name__)

_model = None
_backend = None
_model_lock = threading.Lock()
# Both guarded by _model_lock (written only while it is held).
_in_use = 0        # transcribe() calls currently running inference
_loading = False   # True while _load_model_locked() is constructing the model


def _resolve_faster_whisper_model():
    """Resolve a faster-whisper model without an unpinned network fallback.

    `config.WHISPER_MODEL` is read here, at call time, not at import time —
    `main()` rewrites config attributes from the CLI after this module is
    imported (see CLAUDE.md, "Config module is mutated at startup").

    The order is deliberately policy-bearing: a bundled directory wins, then
    an explicit existing local directory, then the manifest-backed managed
    cache. Unknown names and Hugging Face repo IDs are rejected by
    ``model_cache`` rather than being handed to faster-whisper's unpinned
    downloader.
    """
    name = config.WHISPER_MODEL
    bundled = bundle.bundled_model_dir(name)
    if bundled:
        return bundled
    if os.path.isdir(name):
        return os.path.abspath(name)
    return model_cache.ensure_model(name)


def is_loaded() -> bool:
    """True when a model is in memory. Lock-free on purpose.

    Callers include app.on_hotkey while it holds ``app._state_lock``; taking
    ``_model_lock`` there would invert the lock order documented on ``unload``.
    A single reference read is atomic, and a stale answer only costs an
    unnecessary (and harmless, because ``load`` re-checks) background load.
    """
    return _model is not None


def is_loading() -> bool:
    """True while model weights are being loaded. Lock-free, see ``is_loaded``."""
    return _loading


def _load_model_locked() -> float:
    """Load the configured model. Caller holds ``_model_lock`` and ``_model is None``.

    Returns the load time in seconds. ``_model``/``_backend`` are only assigned
    once construction succeeds, so a failed load leaves the module cleanly
    unloaded and the next call simply tries again.
    """
    global _model, _backend, _loading
    _loading = True
    started = time.perf_counter()
    try:
        if config.USE_GPU:
            # Reject --gpu here, *before* importing pywhispercpp: the portable
            # build ships no Vulkan-enabled pywhispercpp, so the import would
            # fail with a bare ModuleNotFoundError. This is the one chokepoint
            # every transcription path crosses, so raising a RuntimeError with
            # an actionable message means it reaches the user as a tray tooltip
            # via _preload_model in app.py. Keep the check above the import.
            if bundle.is_frozen():
                raise RuntimeError(bundle.GPU_UNSUPPORTED_MESSAGE)

            from pywhispercpp.model import Model

            logger.info("Loading whisper.cpp model '%s' (GPU/Vulkan)...", config.WHISPER_MODEL)
            model = Model(config.WHISPER_MODEL)
            backend = "whisper.cpp"
        else:
            # Resolve before importing/constructing WhisperModel so an
            # unknown name cannot reach its unpinned Hugging Face fallback.
            model_ref = _resolve_faster_whisper_model()
            from faster_whisper import WhisperModel

            logger.info("Loading faster-whisper model '%s' on CPU...", model_ref)
            model = WhisperModel(
                str(model_ref), device="cpu", compute_type="int8"
            )
            backend = "faster-whisper"
        _model, _backend = model, backend
    finally:
        _loading = False
    elapsed = time.perf_counter() - started
    logger.info("%s model loaded in %.2fs.", backend, elapsed)
    return elapsed


def load() -> float:
    """Load the model if it is not already loaded.

    Returns the load time in seconds, or 0.0 when the model was already in
    memory (or another thread loaded it while this one waited for the lock).
    """
    with _model_lock:
        if _model is None:
            return _load_model_locked()
        return 0.0


def _get_model():
    # Always under the lock: now that unload() can reset _model to None, the old
    # unlocked fast path was a check-then-use race.
    with _model_lock:
        if _model is None:
            _load_model_locked()
        return _model


def unload(can_unload=None, guard_lock=None) -> bool:
    """Free the model. Returns True only if a model was actually released.

    Refuses while any ``transcribe()`` call is running (``_in_use``) and when
    the optional ``can_unload`` veto returns False. When ``guard_lock`` is
    supplied (typically ``app._state_lock``), it is held continuously across
    both the ``can_unload`` check and clearing ``_model``/``_backend`` — that
    prevents a hotkey press from observing ``is_loaded() == True`` after the
    veto succeeded and then having the model cleared underneath it.

    Lock order: ``_model_lock`` -> ``guard_lock`` (``app._state_lock``).
    Nothing that holds ``_state_lock`` ever takes ``_model_lock`` —
    ``is_loaded``/``is_loading`` are lock-free for exactly that reason — so
    this cannot deadlock.
    """
    global _model, _backend
    with _model_lock:
        if _model is None or _in_use > 0:
            return False
        ctx = guard_lock if guard_lock is not None else contextlib.nullcontext()
        with ctx:
            if can_unload is not None and not can_unload():
                return False
            old_model = _model
            _model = None
            _backend = None
    # Release the weights outside both locks: freeing a few hundred MB is not
    # instant and nothing else needs to wait for it.
    del old_model
    gc.collect()
    logger.info("Whisper model unloaded.")
    return True


def transcribe(audio) -> str:
    """Transcribe a 1-D float32 numpy array (16kHz mono) and return the raw text."""
    global _in_use
    with _model_lock:
        if _model is None:
            _load_model_locked()
        # Local copies: unload() may clear the globals once _in_use drops, and
        # inference runs outside the lock so it never blocks a parallel load().
        model, backend = _model, _backend
        _in_use += 1
    try:
        if backend == "whisper.cpp":
            # pywhispercpp's Model.transcribe accepts a float32 numpy array directly.
            # "" means auto-detect, matching the faster-whisper branch's language=None.
            # It has to be passed explicitly: whisper.cpp defaults params.language to
            # "en", so omitting the kwarg silently forces English instead of detecting.
            # "auto" is not usable here — whisper_lang_id() doesn't know it, and the
            # binding's setter drops it, leaving "" behind anyway.
            segments = model.transcribe(audio, language=config.WHISPER_LANGUAGE or "")
            text = " ".join(seg.text.strip() for seg in segments)
        else:
            # faster-whisper accepts numpy arrays natively. Its segments are a
            # lazy generator, so the join below is where decoding actually runs
            # and must stay inside the _in_use window.
            segments, info = model.transcribe(
                audio,
                language=config.WHISPER_LANGUAGE,
                beam_size=config.BEAM_SIZE,
                vad_filter=True,
            )
            text = " ".join(seg.text.strip() for seg in segments)
    finally:
        with _model_lock:
            _in_use -= 1

    return text.strip()


def preload():
    """Load the model and run a warm-up transcription so the first dictation is fast.

    Model-load errors propagate, but a failure of the warm-up transcription is
    logged and swallowed — it must never take the app down at startup.
    """
    load()
    try:
        transcribe(np.zeros(8000, dtype=np.float32))
    except Exception:
        logger.warning("Warm-up transcription failed (continuing anyway)", exc_info=True)
