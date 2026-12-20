"""Benchmark faster-whisper on local WAV clips (developer tool, Windows).

Measures, for every (model, beam size) combination:

* cold load time - constructing ``WhisperModel`` in this process (the OS file
  cache may already hold the weights from an earlier combination, so this is
  the in-process load cost, not a first-boot disk read);
* warm latency - p50/p95 over ``--runs`` timed transcriptions per clip, after
  one untimed warm-up per clip, plus the median real-time factor
  (latency / clip duration; below 1.0 is faster than real time);
* RAM - working set before the load, after it, the peak sampled across the
  timed runs, and after the model is released (Win32 only);
* WER - micro-averaged word error rate when reference transcripts are given
  (``--refs``), on text normalised to lowercase words without punctuation,
  keeping accented letters such as Spanish a/e/i/o/u with acute, n with
  tilde and u with diaeresis.

Decoding mirrors WhisperPaste: CPU, ``compute_type=int8``, ``vad_filter`` on.
Named models resolve through ``whisper_paste.model_cache`` - the same verified,
manifest-pinned cache the app uses - and a local directory is used as is.

Dev-only: never imported by ``whisper_paste``, not installed with the package
and not bundled in the portable ZIP. No dependencies beyond the app's own
(numpy, faster-whisper) and the standard library.

Example (Windows, from the repository root)::

    .venv\\Scripts\\python.exe scripts\\benchmark_whisper.py ^
        --clips clips\\ --refs clips\\refs.json --lang es --json-out bench.json
"""

import argparse
import ctypes
import dataclasses
import gc
import json
import os
import platform
import re
import sys
import time
import unicodedata
import wave
from pathlib import Path

import numpy as np

TARGET_RATE = 16000


# --------------------------------------------------------------------------- #
# Audio
# --------------------------------------------------------------------------- #
@dataclasses.dataclass
class Clip:
    name: str
    audio: np.ndarray
    duration_s: float
    reference: str = None


def load_wav(path):
    """Read a PCM WAV as 16 kHz mono float32 in [-1, 1].

    Returns ``(audio, duration_s)``. Multi-channel audio is downmixed by
    averaging the channels; any other sample rate is linearly resampled to
    16 kHz (good enough for benchmarking, and it keeps numpy the only
    dependency). 8-bit (unsigned), 16-bit and 32-bit integer PCM are supported.
    """
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())

    if width == 1:
        audio = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif width == 2:
        audio = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 4:
        audio = (np.frombuffer(frames, dtype="<i4").astype(np.float64) / 2147483648.0
                 ).astype(np.float32)
    else:
        raise ValueError(
            f"{path}: unsupported sample width of {width} bytes "
            "(use 8-, 16- or 32-bit integer PCM)"
        )

    if len(audio) == 0:
        raise ValueError(f"{path}: WAV file contains no audio samples")

    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1, dtype=np.float32)

    if rate != TARGET_RATE:
        print(f"warning: {Path(path).name}: resampling {rate} Hz -> {TARGET_RATE} Hz",
              file=sys.stderr)
        count = max(1, int(round(len(audio) * TARGET_RATE / rate)))
        positions = np.arange(count, dtype=np.float64) * (rate / TARGET_RATE)
        audio = np.interp(positions, np.arange(len(audio)), audio).astype(np.float32)

    audio = np.ascontiguousarray(audio, dtype=np.float32)
    return audio, len(audio) / TARGET_RATE


def discover_clips(paths):
    """Expand files and directories into a sorted, de-duplicated list of WAVs."""
    found = set()
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            found.update(p for p in path.iterdir()
                         if p.is_file() and p.suffix.lower() == ".wav")
        elif path.is_file():
            if path.suffix.lower() != ".wav":
                raise ValueError(f"{path}: not a .wav file")
            found.add(path)
        else:
            raise FileNotFoundError(f"{path}: no such file or directory")
    return sorted({p.resolve(): p for p in found}.values(),
                  key=lambda p: (p.name.lower(), str(p)))


# --------------------------------------------------------------------------- #
# References and WER
# --------------------------------------------------------------------------- #
def load_references(path):
    """Load reference transcripts keyed by clip filename or stem.

    ``path`` is either a JSON object (``{"clip.wav": "text"}`` or
    ``{"clip": "text"}``) or a directory of ``<stem>.txt`` files (UTF-8).
    """
    path = Path(path)
    if path.is_dir():
        return {p.stem: p.read_text(encoding="utf-8-sig").strip()
                for p in sorted(path.glob("*.txt"))}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise ValueError(f"{path}: expected a JSON object mapping clip names to text")
    return {str(k): v.strip() for k, v in data.items()}


def reference_for(refs, clip_path):
    """The reference for a clip, matched by filename first, then by stem."""
    clip_path = Path(clip_path)
    if clip_path.name in refs:
        return refs[clip_path.name]
    return refs.get(clip_path.stem)


def normalize_text(text):
    """Lowercase words with punctuation removed, accented letters kept.

    NFKC first, so a decomposed "n + combining tilde" and a precomposed n with
    tilde compare equal and ligatures such as "fi" unfold. ``\\w`` is
    Unicode-aware, so accented letters survive while punctuation such as the
    Spanish inverted question/exclamation marks is dropped. Apostrophes are
    removed rather than split on, so "it's" becomes "its".
    """
    text = unicodedata.normalize("NFKC", text).lower()
    text = re.sub(r"[^\w\s]", "", text)
    return text.split()


def _edit_distance(ref, hyp):
    previous = list(range(len(hyp) + 1))
    for i, ref_word in enumerate(ref, 1):
        current = [i]
        for j, hyp_word in enumerate(hyp, 1):
            current.append(min(
                previous[j] + 1,                            # deletion
                current[j - 1] + 1,                         # insertion
                previous[j - 1] + (ref_word != hyp_word),   # substitution
            ))
        previous = current
    return previous[-1]


def word_edits(reference, hypothesis):
    """``(word-level Levenshtein distance, reference word count)``."""
    ref = normalize_text(reference)
    hyp = normalize_text(hypothesis)
    return _edit_distance(ref, hyp), len(ref)


def compute_wer(reference, hypothesis):
    """Word error rate of one hypothesis.

    An empty reference has no defined WER; it scores 0.0 for an empty
    hypothesis and 1.0 for anything else, so a hallucination on silence is not
    silently counted as perfect.
    """
    edits, words = word_edits(reference, hypothesis)
    if words == 0:
        return 0.0 if edits == 0 else 1.0
    return edits / words


# --------------------------------------------------------------------------- #
# Statistics and memory
# --------------------------------------------------------------------------- #
def percentile(values, q):
    """Linearly interpolated percentile (numpy's default method), q in 0..100."""
    if not values:
        raise ValueError("percentile of an empty sequence")
    ordered = sorted(values)
    position = (len(ordered) - 1) * (q / 100.0)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


class _ProcessMemoryCountersEx(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


def get_process_memory_mb():
    """This process's working set, peak working set and private bytes, in MB.

    Win32 ``K32GetProcessMemoryInfo`` via ctypes (no psutil dependency).
    Returns None off Windows or if the call fails.
    """
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.K32GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_ProcessMemoryCountersEx), ctypes.c_ulong,
        ]
        kernel32.K32GetProcessMemoryInfo.restype = ctypes.c_int
        counters = _ProcessMemoryCountersEx()
        counters.cb = ctypes.sizeof(counters)
        if not kernel32.K32GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
        ):
            return None
    except (AttributeError, OSError):
        return None
    mb = 1024.0 * 1024.0
    return {
        "working_set_mb": counters.WorkingSetSize / mb,
        "peak_working_set_mb": counters.PeakWorkingSetSize / mb,
        "private_mb": counters.PrivateUsage / mb,
    }


def _working_set(sample):
    return None if sample is None else sample["working_set_mb"]


# --------------------------------------------------------------------------- #
# Benchmark
# --------------------------------------------------------------------------- #
def resolve_model(name):
    """A local model directory as is, otherwise the app's verified model cache."""
    if os.path.isdir(name):
        return os.path.abspath(name)
    try:
        from whisper_paste import model_cache
    except ImportError:
        # Run from a checkout without `pip install -e .`: use the repo copy.
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from whisper_paste import model_cache
    return str(model_cache.ensure_model(name))


def make_model_factory(compute_type, cpu_threads):
    """Return ``factory(model_ref) -> WhisperModel`` (faster-whisper on CPU).

    ``model_ref`` must already be resolved (e.g. via ``resolve_model``) before
    the cold-load timer starts, so downloads and hash verification are never
    counted as model construction time.
    """
    def factory(model_ref):
        from faster_whisper import WhisperModel

        return WhisperModel(model_ref, device="cpu",
                            compute_type=compute_type, cpu_threads=cpu_threads)
    return factory


def _transcribe(model, audio, language, beam_size, vad):
    segments, _info = model.transcribe(audio, language=language, beam_size=beam_size,
                                       vad_filter=vad)
    # Segments are a lazy generator: decoding happens while joining.
    return " ".join(seg.text.strip() for seg in segments).strip()


def benchmark_config(model_name, beam_size, clips, *, runs, language, vad,
                     model_factory, model_resolver=None,
                     include_transcripts=False,
                     clock=time.perf_counter,
                     memory_reader=get_process_memory_mb):
    """Benchmark one (model, beam size) combination and return its metrics.

    ``model_resolver``, when given, runs before idle memory is sampled and
    before the cold-load clock starts, so cache downloads/verification do not
    skew cold-load timings.
    """
    model_ref = model_resolver(model_name) if model_resolver is not None else model_name

    gc.collect()
    idle = memory_reader()

    started = clock()
    model = model_factory(model_ref)
    cold_load_s = clock() - started
    loaded = memory_reader()
    peak = _working_set(loaded)

    latencies, rtfs, clip_results = [], [], []
    total_edits = total_words = 0
    for clip in clips:
        _transcribe(model, clip.audio, language, beam_size, vad)  # warm-up
        transcript = None
        clip_latencies = []
        for _ in range(runs):
            started = clock()
            text = _transcribe(model, clip.audio, language, beam_size, vad)
            elapsed = clock() - started
            if transcript is None:
                transcript = text
            clip_latencies.append(elapsed)
            if clip.duration_s > 0:
                rtfs.append(elapsed / clip.duration_s)
            sample = _working_set(memory_reader())
            if sample is not None:
                peak = sample if peak is None else max(peak, sample)
        latencies.extend(clip_latencies)

        clip_wer = None
        if clip.reference is not None:
            edits, words = word_edits(clip.reference, transcript or "")
            total_edits += edits
            total_words += words
            clip_wer = compute_wer(clip.reference, transcript or "")
        entry = {
            "name": clip.name,
            "duration_s": clip.duration_s,
            "warm_p50_s": percentile(clip_latencies, 50),
            "wer": clip_wer,
        }
        if include_transcripts:
            entry["transcript"] = transcript
        clip_results.append(entry)

    del model
    gc.collect()
    post_unload = memory_reader()

    return {
        "model": model_name,
        "beam_size": beam_size,
        "cold_load_s": cold_load_s,
        "warm_latencies_s": latencies,
        "warm_p50_s": percentile(latencies, 50),
        "warm_p95_s": percentile(latencies, 95),
        "rtf_p50": percentile(rtfs, 50) if rtfs else None,
        "idle_ram_mb": _working_set(idle),
        "loaded_ram_mb": _working_set(loaded),
        "peak_ram_mb": peak,
        "post_unload_ram_mb": _working_set(post_unload),
        "wer": (total_edits / total_words) if total_words else None,
        "clips": clip_results,
    }


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
_COLUMNS = (
    ("Model", "model", "{}"),
    ("Beam", "beam_size", "{}"),
    ("Cold Load (s)", "cold_load_s", "{:.2f}"),
    ("Warm p50 (s)", "warm_p50_s", "{:.2f}"),
    ("Warm p95 (s)", "warm_p95_s", "{:.2f}"),
    ("RTF", "rtf_p50", "{:.3f}"),
    ("Idle MB", "idle_ram_mb", "{:.0f}"),
    ("Peak MB", "peak_ram_mb", "{:.0f}"),
    ("Post-Unload MB", "post_unload_ram_mb", "{:.0f}"),
    ("WER", "wer", "{:.1%}"),
)


def format_table(results):
    """An aligned plain-text table, one row per (model, beam size)."""
    header = [title for title, _, _ in _COLUMNS]
    rows = [[("n/a" if row.get(key) is None else fmt.format(row[key]))
             for _, key, fmt in _COLUMNS] for row in results]
    widths = [max(len(cell) for cell in column) for column in zip(header, *rows)]

    def line(cells):
        return " | ".join(cell.ljust(width) for cell, width in zip(cells, widths))

    separator = "-+-".join("-" * width for width in widths)
    return "\n".join([line(header), separator] + [line(r) for r in rows])


def system_info():
    info = {
        "platform": platform.platform(),
        "processor": platform.processor() or platform.machine(),
        "logical_cpus": os.cpu_count(),
        "python": platform.python_version(),
        "numpy": np.__version__,
    }
    try:
        import faster_whisper

        info["faster_whisper"] = getattr(faster_whisper, "__version__", "unknown")
    except ImportError:
        info["faster_whisper"] = None
    return info


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser():
    parser = argparse.ArgumentParser(
        description="Benchmark faster-whisper models and beam sizes on local WAV clips.",
    )
    parser.add_argument("--clips", nargs="+", required=True, metavar="PATH",
                        help=".wav files and/or directories scanned for *.wav")
    parser.add_argument("--models", nargs="+", default=["small", "base"], metavar="NAME",
                        help="model names from the app's manifest, or local "
                             "directories (default: small base)")
    parser.add_argument("--beam-sizes", nargs="+", type=int, default=[1, 5], metavar="N",
                        help="beam sizes to compare (default: 1 5)")
    parser.add_argument("--lang", default=None, metavar="CODE",
                        help="language code, e.g. en or es (default: auto-detect; "
                             "'auto' also means auto-detect)")
    parser.add_argument("--refs", default=None, metavar="PATH",
                        help="JSON object {clip name or stem: text} or a directory "
                             "of <stem>.txt reference transcripts")
    parser.add_argument("--runs", type=int, default=5, metavar="N",
                        help="timed runs per clip after one warm-up (default: 5)")
    parser.add_argument("--compute-type", default="int8",
                        help="CTranslate2 compute type (default: int8, as the app)")
    parser.add_argument("--cpu-threads", type=int, default=0, metavar="N",
                        help="CTranslate2 threads (default: 0 = library default)")
    parser.add_argument("--vad", action=argparse.BooleanOptionalAction, default=True,
                        help="Silero VAD filter, as the app uses (default: on)")
    parser.add_argument("--json-out", default=None, metavar="PATH",
                        help="also write the structured results as JSON "
                             "(metrics only; transcripts omitted unless "
                             "--include-transcripts is passed)")
    parser.add_argument("--include-transcripts", action="store_true", default=False,
                        help="include raw per-clip transcripts in --json-out "
                             "(off by default so reports are safe to share)")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.runs < 1:
        print("error: --runs must be 1 or more", file=sys.stderr)
        return 2
    if any(size < 1 for size in args.beam_sizes):
        print("error: --beam-sizes must all be 1 or more", file=sys.stderr)
        return 2
    language = None if (args.lang or "").strip().lower() in ("", "auto") else args.lang

    try:
        refs = load_references(args.refs) if args.refs else {}
        clip_paths = discover_clips(args.clips)
        clips = []
        for path in clip_paths:
            audio, duration = load_wav(path)
            clips.append(Clip(path.name, audio, duration, reference_for(refs, path)))
    except (OSError, wave.Error, ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not clips:
        print("error: no .wav clips found", file=sys.stderr)
        return 2

    info = system_info()
    print(f"System: {info['platform']} | CPU: {info['processor']} "
          f"({info['logical_cpus']} logical) | Python {info['python']} | "
          f"faster-whisper {info['faster_whisper']}")
    print(f"Clips: {len(clips)} ({sum(c.duration_s for c in clips):.1f}s audio, "
          f"{sum(c.reference is not None for c in clips)} with references) | "
          f"language: {language or 'auto'} | runs: {args.runs} | "
          f"compute: {args.compute_type} | threads: {args.cpu_threads or 'default'} | "
          f"vad: {'on' if args.vad else 'off'}")

    # Resolve/prepare all unique models before any cold-load clock starts so
    # first-run downloads and SHA-256 verification never bias comparisons.
    resolved_models = {}
    for model_name in dict.fromkeys(args.models):
        prep_start = time.perf_counter()
        resolved_models[model_name] = resolve_model(model_name)
        prep_s = time.perf_counter() - prep_start
        print(f"... prepared {model_name} in {prep_s:.2f}s", file=sys.stderr)

    factory = make_model_factory(args.compute_type, args.cpu_threads)
    results = []
    for model_name in args.models:
        for beam_size in args.beam_sizes:
            print(f"... {model_name} beam={beam_size}", file=sys.stderr)
            results.append(benchmark_config(
                model_name, beam_size, clips, runs=args.runs, language=language,
                vad=args.vad, model_factory=factory,
                model_resolver=resolved_models.__getitem__,
                include_transcripts=args.include_transcripts,
            ))

    print()
    print(format_table(results))

    if args.json_out:
        report = {
            "system": info,
            "config": {
                "language": language, "runs": args.runs,
                "compute_type": args.compute_type, "cpu_threads": args.cpu_threads,
                "vad": args.vad, "models": args.models, "beam_sizes": args.beam_sizes,
                "include_transcripts": args.include_transcripts,
            },
            "clips": [{"name": c.name, "duration_s": c.duration_s,
                       "has_reference": c.reference is not None} for c in clips],
            "results": results,
        }
        Path(args.json_out).write_text(json.dumps(report, indent=2, ensure_ascii=False),
                                       encoding="utf-8")
        print(f"\nJSON report written to {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
