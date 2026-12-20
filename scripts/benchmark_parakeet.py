"""Benchmark NVIDIA Parakeet TDT (onnx-asr, CPU) on local WAV clips (developer tool).

Stage 1 / Phase 1A evaluation: the numbers are directly comparable with
``scripts/benchmark_whisper.py`` because audio loading/resampling, text
normalisation, micro-averaged WER, percentiles and Win32 memory sampling are
imported from that script, not copied. For every (model, pad) combination it
measures:

* cold load time - ``onnx_asr.load_model`` in this process. Model files are
  resolved (and downloaded on first use) *before* the idle memory sample and
  before the clock starts, without constructing an ONNX Runtime session, so
  neither the download nor the network counts as load time;
* warm latency - p50/p95 over ``--runs`` timed recognitions per clip after one
  untimed warm-up per clip, plus the median real-time factor. The RTF
  denominator is always the ORIGINAL clip duration, also when ``--pad-ms``
  prepends silence, so padding shows up as a cost rather than being hidden;
* RAM - working set before the load, after it, the peak sampled across the
  timed runs, and after ``del model; gc.collect()`` (Win32 only), to check
  that ONNX Runtime memory is actually reclaimed;
* WER - micro-averaged, when reference transcripts are given (``--refs``).

With ``--json-out`` the report also records the resolved Hugging Face repo,
revision and every model file's size and SHA-256, plus the installed
dependency tree of ``onnx-asr`` with versions and licences - the inputs a
pinned manifest and third-party notices would need.

Dev-only: never imported by ``whisper_paste``, not installed with the package,
not bundled in the portable ZIP. ``onnx-asr`` (and with it ``onnxruntime`` and
``huggingface_hub``) belongs in an isolated eval venv, never in ``.venv``; it is
imported lazily so the unit tests run without it.

Example (Windows, from the repository root)::

    build\\parakeet-eval-venv\\Scripts\\python.exe scripts\\benchmark_parakeet.py ^
        --clips clips\\ --refs clips\\refs.json --pad-ms 0 500 --json-out bench.json
"""

import argparse
import collections
import gc
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import sys
import time
import wave
from pathlib import Path

import numpy as np


# --------------------------------------------------------------------------- #
# Shared helpers from scripts/benchmark_whisper.py
# --------------------------------------------------------------------------- #
def _load_whisper_benchmark():
    """Import the sibling script by path, so this works from any cwd uninstalled.

    Registered in ``sys.modules`` under a private name so repeated loads reuse
    one module object and its dataclass resolves its own module.
    """
    name = "_whisper_paste_benchmark_whisper_shared"
    module = sys.modules.get(name)
    if module is not None:
        return module
    path = Path(__file__).resolve().with_name("benchmark_whisper.py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


_shared = _load_whisper_benchmark()
TARGET_RATE = _shared.TARGET_RATE
Clip = _shared.Clip
load_wav = _shared.load_wav
discover_clips = _shared.discover_clips
load_references = _shared.load_references
reference_for = _shared.reference_for
normalize_text = _shared.normalize_text
word_edits = _shared.word_edits
compute_wer = _shared.compute_wer
percentile = _shared.percentile
get_process_memory_mb = _shared.get_process_memory_mb
_working_set = _shared._working_set

DEFAULT_MODEL = "nemo-parakeet-tdt-0.6b-v3"

# Fallback name -> Hugging Face repo table, used only when the installed
# onnx-asr does not expose a recognisable mapping of its own.
KNOWN_REPOS = {
    "nemo-parakeet-tdt-0.6b-v3": "istupakov/parakeet-tdt-0.6b-v3-onnx",
    "nemo-parakeet-tdt-0.6b-v2": "istupakov/parakeet-tdt-0.6b-v2-onnx",
}

_REPO_ID = re.compile(r"^[A-Za-z0-9][\w.-]*/[\w.-]+$")
_ONNX_SUFFIXES = (".onnx.data", ".onnx_data", ".onnx")


# --------------------------------------------------------------------------- #
# Audio
# --------------------------------------------------------------------------- #
def pad_audio(audio, pad_ms, sample_rate=TARGET_RATE):
    """Prepend ``round(sample_rate * pad_ms / 1000)`` zero samples.

    Always returns a C-contiguous float32 array; ``pad_ms == 0`` only
    normalises dtype/layout.
    """
    if pad_ms < 0:
        raise ValueError(f"pad_ms must be 0 or more, got {pad_ms}")
    audio = np.ascontiguousarray(audio, dtype=np.float32)
    count = int(round(sample_rate * pad_ms / 1000.0))
    if count == 0:
        return audio
    return np.ascontiguousarray(
        np.concatenate([np.zeros(count, dtype=np.float32), audio]), dtype=np.float32)


# --------------------------------------------------------------------------- #
# Artifacts and dependencies
# --------------------------------------------------------------------------- #
def _sha256(path, chunk=1024 * 1024):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def inspect_artifacts(model_dir, *, only_files=None):
    """Model files under ``model_dir``: ``name`` (relative, POSIX), size, SHA-256.

    When ``only_files`` is supplied, only those relative POSIX paths are hashed
    and every one must exist (preventing stale FP32/FP16 files in a shared HF
    snapshot from contaminating an INT8 inventory). Otherwise every file under
    ``model_dir`` is scanned, skipping ``.cache`` directories and symlinked
    directories. File symlinks - how a Hugging Face snapshot points at its blobs
    - are followed so the hash is of the real content. ``None`` or a missing
    directory gives ``[]`` (when ``only_files`` is ``None``).
    """
    if only_files is not None:
        if not model_dir or not os.path.isdir(model_dir):
            raise FileNotFoundError(f"model directory does not exist: {model_dir!r}")
        entries = []
        for rel in sorted(dict.fromkeys(only_files)):
            path = os.path.join(model_dir, *Path(rel).parts)
            if not os.path.isfile(path):
                raise FileNotFoundError(f"expected model file missing: {rel}")
            entries.append({
                "name": Path(rel).as_posix(),
                "size_bytes": os.path.getsize(path),
                "sha256": _sha256(path),
            })
        return entries

    if not model_dir or not os.path.isdir(model_dir):
        return []
    entries = []
    for root, dirs, files in os.walk(model_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != ".cache")
        for filename in files:
            path = os.path.join(root, filename)
            if not os.path.isfile(path):
                continue
            entries.append({
                "name": Path(os.path.relpath(path, model_dir)).as_posix(),
                "size_bytes": os.path.getsize(path),
                "sha256": _sha256(path),
            })
    return sorted(entries, key=lambda e: e["name"])


def _canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_target(requirement, active_extras):
    """``(dist_name, extras)`` for a ``Requires-Dist`` line, or ``None`` to skip.

    Evaluates environment markers against ``active_extras`` (plus ``""`` for
    unconditional lines) when ``packaging`` is importable. Without ``packaging``
    it skips non-empty markers unless they are simple ``extra == '...'`` gates
    matching ``active_extras``.
    """
    extra_gates = re.findall(r"""extra\s*==\s*["']([^"']+)["']""", requirement)
    try:
        from packaging.requirements import InvalidRequirement, Requirement
    except ImportError:
        match = re.match(
            r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([^\]]*)\])?", requirement
        )
        if not match:
            return None
        req_name = match.group(1)
        req_extras = frozenset(
            e.strip().lower() for e in (match.group(2) or "").split(",") if e.strip()
        )
        if ";" in requirement:
            if extra_gates and any(e.lower() in active_extras for e in extra_gates):
                return req_name, req_extras
            return None
        return req_name, req_extras

    try:
        parsed = Requirement(requirement)
    except InvalidRequirement:
        return None
    req_extras = frozenset(e.lower() for e in parsed.extras)
    if parsed.marker is None:
        return parsed.name, req_extras
    candidates = [""] + sorted(active_extras)
    if any(parsed.marker.evaluate({"extra": extra}) for extra in candidates):
        return parsed.name, req_extras
    return None


def _license_summary(meta):
    expression = meta.get("License-Expression")
    if expression and expression.strip():
        return expression.strip()
    text = meta.get("License")
    if text:
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        if first and first.upper() != "UNKNOWN":
            return first[:200]
    classifiers = [c.split("::")[-1].strip() for c in (meta.get_all("Classifier") or [])
                   if c.startswith("License ::")]
    return "; ".join(classifiers) or None


def collect_dependencies(root_package="onnx-asr", *, extras=("cpu", "hub"),
                         metadata_fn=None):
    """Installed distributions reachable from ``root_package[extras]``.

    Breadth-first over ``Requires-Dist``, cycle-safe, activating only the
    explicit root ``extras`` (default ``("cpu", "hub")``) and propagating
    ``Requirement.extras`` transitively. Tracks visited extras per package so a
    later transitive edge requesting a new extra is still expanded. Returns
    ``[]`` when the root itself is not installed.
    """
    if metadata_fn is None:
        metadata_fn = importlib.metadata.metadata
    root_extras = frozenset(e.lower() for e in (extras or ()))
    queue = collections.deque([(root_package, root_extras)])
    expanded_extras = {}
    found = {}
    while queue:
        name, active = queue.popleft()
        key = _canonical(name)
        seen_for_pkg = expanded_extras.get(key)
        if seen_for_pkg is not None and active.issubset(seen_for_pkg):
            continue
        new_active = active if seen_for_pkg is None else (seen_for_pkg | active)
        expanded_extras[key] = new_active
        try:
            meta = metadata_fn(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        found[key] = {
            "name": meta.get("Name") or name,
            "version": meta.get("Version"),
            "license": _license_summary(meta),
        }
        for requirement in meta.get_all("Requires-Dist") or []:
            target = _requirement_target(requirement, new_active)
            if target is None:
                continue
            dep_name, dep_extras = target
            dep_key = _canonical(dep_name)
            prev = expanded_extras.get(dep_key)
            if prev is None or not dep_extras.issubset(prev):
                queue.append((dep_name, dep_extras))
    return sorted(found.values(), key=lambda d: _canonical(d["name"]))


# --------------------------------------------------------------------------- #
# Model resolution and construction
# --------------------------------------------------------------------------- #
def _normalize_quantization(quantization):
    if quantization is None:
        return None
    value = str(quantization).strip()
    return None if value.lower() in ("", "none", "fp32", "float32") else value


def _split_onnx(filename):
    for suffix in _ONNX_SUFFIXES:
        if filename.endswith(suffix):
            return filename[:-len(suffix)]
    return None


def select_model_files(files, quantization):
    """The repo files one quantization needs, so other weights are never fetched.

    Detects both mixed (untagged + tagged) and tagged-only variant groups such
    as ``encoder.int8.onnx`` / ``encoder.fp16.onnx``. Non-ONNX files (config,
    vocab, README) and single-variant ONNX files (e.g. ``nemo128.onnx``) are
    always kept; hidden files such as ``.gitattributes`` never are. Raises
    ``ValueError`` if a variant group lacks the requested quantization.
    """
    q = _normalize_quantization(quantization)
    files = [f for f in files if not os.path.basename(f).startswith(".")]
    bases = {base for base in map(_split_onnx, files) if base is not None}

    # Map each candidate stem -> {"untagged": bool, "tags": set[str]}.
    groups = collections.defaultdict(lambda: {"untagged": False, "tags": set()})
    for base in bases:
        groups[base]["untagged"] = True
        stem, dot, tag = base.rpartition(".")
        if dot and tag:
            groups[stem]["tags"].add(tag)

    # A stem is a variant group when it has >=2 tags, or untagged + >=1 tag.
    variant_stems = {
        stem: info for stem, info in groups.items()
        if len(info["tags"]) >= 2 or (info["untagged"] and info["tags"])
    }
    for stem, info in sorted(variant_stems.items()):
        available = sorted(info["tags"] | ({"fp32"} if info["untagged"] else set()))
        if q is None and not info["untagged"]:
            raise ValueError(
                f"full-precision weights unavailable for {stem!r}; "
                f"available variants: {', '.join(available)}"
            )
        if q is not None and q not in info["tags"]:
            raise ValueError(
                f"quantization {q!r} unavailable for {stem!r}; "
                f"available variants: {', '.join(available)}"
            )

    selected = []
    for filename in files:
        base = _split_onnx(filename)
        if base is None:
            selected.append(filename)
            continue
        stem, dot, tag = base.rpartition(".")
        if dot and stem in variant_stems:
            if q is None or tag != q:
                continue
        elif base in variant_stems:
            if q is not None:
                continue
        selected.append(filename)
    return sorted(selected)


def _resolver_lookup(name, resolver_factory=None):
    """Look up ``(repo_id, revision, subfolder)`` via ``onnx_asr.loader.create_asr_resolver``."""
    if resolver_factory is None:
        try:
            from onnx_asr.loader import create_asr_resolver
        except ImportError:
            return None
        resolver_factory = create_asr_resolver
    try:
        resolver = resolver_factory(name)
    except Exception:
        return None
    repo_id = getattr(resolver, "repo_id", None)
    if not isinstance(repo_id, str) or not _REPO_ID.match(repo_id):
        return None
    revision = getattr(resolver, "revision", None)
    subfolder = getattr(resolver, "subfolder", None)
    if subfolder in (None, "", "."):
        subfolder = None
    return repo_id, revision, subfolder


def _cached_relative_files(artifact_dir):
    entries = []
    for root, dirs, files in os.walk(artifact_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != ".cache")
        for filename in files:
            path = os.path.join(root, filename)
            if os.path.isfile(path):
                entries.append(Path(os.path.relpath(path, artifact_dir)).as_posix())
    return sorted(entries)


def resolve_model(name, quantization="int8", *, hub=None, registry=None,
                  resolver_factory=None):
    """Make a model's files available on disk WITHOUT creating an inference session.

    Checks ``KNOWN_REPOS`` before importing ``onnx_asr`` so default benchmark
    runs keep the exact same cold-load / idle-RAM import boundary as local
    directories and Step 0 (``faster_whisper``). Falls back to
    ``onnx_asr.loader.create_asr_resolver(name)`` for other registered names.
    When ``hub.model_info`` fails (e.g. offline), falls back to a local-only
    cached snapshot. Returns ``model_ref``, ``model_type``, ``artifact_dir``,
    ``repo_id``, ``revision``, ``subfolder`` and ``selected_files``.
    """
    if os.path.isdir(name):
        path = os.path.abspath(name)
        return {"model_ref": path, "model_type": DEFAULT_MODEL, "artifact_dir": path,
                "repo_id": None, "revision": None, "subfolder": None,
                "selected_files": None}

    repo_id = None
    revision = None
    subfolder = None
    if registry is not None and name in registry:
        repo_id = registry[name]
    elif resolver_factory is not None:
        meta = _resolver_lookup(name, resolver_factory=resolver_factory)
        if meta is not None:
            repo_id, revision, subfolder = meta
    elif name in KNOWN_REPOS:
        repo_id = KNOWN_REPOS[name]
    else:
        meta = _resolver_lookup(name)
        if meta is not None:
            repo_id, revision, subfolder = meta

    if repo_id is None:
        raise ValueError(f"unknown model {name!r}: not a directory and not a known "
                         f"onnx-asr model name ({', '.join(sorted(KNOWN_REPOS))})")
    if hub is None:
        import huggingface_hub as hub

    try:
        info = hub.model_info(repo_id, revision=revision) if revision else hub.model_info(repo_id)
    except Exception:
        # Offline fallback: use already-cached snapshot without network access.
        dl_kwargs = {"local_files_only": True}
        if revision:
            dl_kwargs["revision"] = revision
        artifact_dir = str(hub.snapshot_download(repo_id, **dl_kwargs))
        cached_files = _cached_relative_files(artifact_dir)
        if subfolder:
            prefix = subfolder.rstrip("/") + "/"
            cached_files = [f for f in cached_files if f.startswith(prefix)]
        selected_files = select_model_files(cached_files, quantization) if cached_files else None
        return {"model_ref": name, "model_type": name, "artifact_dir": artifact_dir,
                "repo_id": repo_id, "revision": revision, "subfolder": subfolder,
                "selected_files": selected_files}

    resolved_revision = getattr(info, "sha", None) or revision
    siblings = [s.rfilename for s in (getattr(info, "siblings", None) or [])]
    if subfolder:
        prefix = subfolder.rstrip("/") + "/"
        siblings = [f for f in siblings if f.startswith(prefix)]
    kwargs = {"revision": resolved_revision}
    selected_files = None
    if siblings:
        selected_files = select_model_files(siblings, quantization)
        kwargs["allow_patterns"] = selected_files
    artifact_dir = str(hub.snapshot_download(repo_id, **kwargs))
    return {"model_ref": name, "model_type": name, "artifact_dir": artifact_dir,
            "repo_id": repo_id, "revision": resolved_revision, "subfolder": subfolder,
            "selected_files": selected_files}


def make_model_factory(quantization, cpu_threads):
    """Return ``factory(model_ref) -> onnx-asr model`` on the CPU execution provider.

    ``model_ref`` is a ``resolve_model`` result (loaded from its
    ``artifact_dir``, so no network access happens inside the cold-load
    timer), a local directory, or a bare model name. ``cpu_threads > 0`` sets
    ONNX Runtime's intra-op threads and pins inter-op threads to 1.
    """
    quantization = _normalize_quantization(quantization)

    def factory(model_ref):
        import onnx_asr

        kwargs = {"providers": ["CPUExecutionProvider"]}
        if quantization is not None:
            kwargs["quantization"] = quantization
        if cpu_threads > 0:
            import onnxruntime

            options = onnxruntime.SessionOptions()
            options.intra_op_num_threads = cpu_threads
            options.inter_op_num_threads = 1
            kwargs["sess_options"] = options

        if isinstance(model_ref, dict):
            name = model_ref.get("model_type") or model_ref["model_ref"]
            path = model_ref.get("artifact_dir")
        elif os.path.isdir(model_ref):
            name, path = DEFAULT_MODEL, os.path.abspath(model_ref)
        else:
            name, path = model_ref, None
        if path is not None:
            kwargs["path"] = path
        return onnx_asr.load_model(name, **kwargs)
    return factory


def _transcribe(model, audio):
    """``model.recognize`` on 16 kHz audio, normalised to a stripped ``str``."""
    result = model.recognize(audio, sample_rate=TARGET_RATE)
    if result is None:
        return ""
    if isinstance(result, str):
        return result.strip()
    text = getattr(result, "text", None)
    if isinstance(text, str):
        return text.strip()
    if isinstance(result, (list, tuple)):
        return " ".join(_transcribe_part(part) for part in result).strip()
    return str(result).strip()


def _transcribe_part(part):
    text = part if isinstance(part, str) else getattr(part, "text", "")
    return (text or "").strip()


# --------------------------------------------------------------------------- #
# Benchmark
# --------------------------------------------------------------------------- #
def benchmark_config(model_name, quantization, clips, *, runs, pad_ms, cpu_threads,
                     model_factory, model_resolver=None, include_transcripts=False,
                     clock=time.perf_counter, memory_reader=get_process_memory_mb):
    """Benchmark one (model, quantization, pad) combination and return its metrics.

    ``model_resolver`` runs before ``gc.collect()``, the idle memory sample and
    the cold-load clock, so downloads never skew load time or idle RAM.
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
        audio = pad_audio(clip.audio, pad_ms)
        _transcribe(model, audio)  # warm-up
        transcript = None
        clip_latencies = []
        for _ in range(runs):
            started = clock()
            text = _transcribe(model, audio)
            elapsed = clock() - started
            if transcript is None:
                transcript = text
            clip_latencies.append(elapsed)
            if clip.duration_s > 0:
                # Original, unpadded duration: padding is overhead, not audio.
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

    audio = None
    del model
    gc.collect()
    post_unload = memory_reader()

    return {
        "model": model_name,
        "quantization": quantization,
        "pad_ms": pad_ms,
        "cpu_threads": cpu_threads,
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
    ("Quant", "quantization", "{}"),
    ("Pad (ms)", "pad_ms", "{}"),
    ("Threads", "cpu_threads", "{}"),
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
    """An aligned plain-text table, one row per (model, quantization, pad)."""
    header = [title for title, _, _ in _COLUMNS]
    rows = [[("n/a" if row.get(key) is None else fmt.format(row[key]))
             for _, key, fmt in _COLUMNS] for row in results]
    widths = [max(len(cell) for cell in column) for column in zip(header, *rows)]

    def line(cells):
        return " | ".join(cell.ljust(width) for cell, width in zip(cells, widths))

    separator = "-+-".join("-" * width for width in widths)
    return "\n".join([line(header), separator] + [line(r) for r in rows])


def _installed_version(distribution):
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None


def system_info():
    """Host and library versions, read from metadata (nothing optional is imported)."""
    return {
        "platform": platform.platform(),
        "processor": platform.processor() or platform.machine(),
        "logical_cpus": os.cpu_count(),
        "python": platform.python_version(),
        "numpy": np.__version__,
        "onnx_asr": _installed_version("onnx-asr"),
        "onnxruntime": _installed_version("onnxruntime"),
        "huggingface_hub": _installed_version("huggingface-hub"),
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser():
    parser = argparse.ArgumentParser(
        description="Benchmark Parakeet (onnx-asr, CPU) on local WAV clips.",
    )
    parser.add_argument("--clips", nargs="+", required=True, metavar="PATH",
                        help=".wav files and/or directories scanned for *.wav")
    parser.add_argument("--models", nargs="+", default=[DEFAULT_MODEL], metavar="NAME",
                        help="onnx-asr model names or local model directories "
                             f"(default: {DEFAULT_MODEL})")
    parser.add_argument("--quantization", default="int8",
                        help="onnx-asr quantization (default: int8; 'none' = full precision)")
    parser.add_argument("--pad-ms", nargs="+", type=int, default=[0], metavar="MS",
                        help="leading silence to prepend, one config per value; RTF "
                             "still uses the unpadded duration (default: 0)")
    parser.add_argument("--cpu-threads", type=int, default=0, metavar="N",
                        help="ONNX Runtime intra-op threads (default: 0 = library default)")
    parser.add_argument("--refs", default=None, metavar="PATH",
                        help="JSON object {clip name or stem: text} or a directory "
                             "of <stem>.txt reference transcripts")
    parser.add_argument("--runs", type=int, default=3, metavar="N",
                        help="timed runs per clip after one warm-up (default: 3)")
    parser.add_argument("--json-out", default=None, metavar="PATH",
                        help="also write the structured results, model artifacts and "
                             "dependency tree as JSON (transcripts omitted unless "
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
    if any(pad < 0 for pad in args.pad_ms):
        print("error: --pad-ms values must all be 0 or more", file=sys.stderr)
        return 2
    if args.cpu_threads < 0:
        print("error: --cpu-threads must be 0 or more", file=sys.stderr)
        return 2
    quantization = _normalize_quantization(args.quantization)

    try:
        refs = load_references(args.refs) if args.refs else {}
        clips = []
        for path in discover_clips(args.clips):
            audio, duration = load_wav(path)
            clips.append(Clip(path.name, audio, duration, reference_for(refs, path)))
    except (OSError, EOFError, wave.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not clips:
        print("error: no .wav clips found", file=sys.stderr)
        return 2

    info = system_info()
    print(f"System: {info['platform']} | CPU: {info['processor']} "
          f"({info['logical_cpus']} logical) | Python {info['python']} | "
          f"onnx-asr {info['onnx_asr']} | onnxruntime {info['onnxruntime']}")
    print(f"Clips: {len(clips)} ({sum(c.duration_s for c in clips):.1f}s audio, "
          f"{sum(c.reference is not None for c in clips)} with references) | "
          f"runs: {args.runs} | quantization: {quantization or 'none'} | "
          f"threads: {args.cpu_threads or 'default'} | pad ms: {args.pad_ms}")

    # Resolve every unique model once, before any idle sample or cold-load
    # clock, so first-run downloads never bias the comparison.
    models = list(dict.fromkeys(args.models))
    resolved = {}
    for model_name in models:
        prep_start = time.perf_counter()
        try:
            resolved[model_name] = resolve_model(model_name, quantization)
        except Exception as exc:  # noqa: BLE001 - dev tool: report and stop
            print(f"error: could not prepare {model_name}: {exc}", file=sys.stderr)
            return 1
        prep_s = time.perf_counter() - prep_start
        print(f"... prepared {model_name} in {prep_s:.2f}s", file=sys.stderr)

    factory = make_model_factory(quantization, args.cpu_threads)
    results = []
    for model_name in models:
        for pad_ms in args.pad_ms:
            print(f"... {model_name} pad={pad_ms}ms", file=sys.stderr)
            results.append(benchmark_config(
                model_name, quantization, clips, runs=args.runs, pad_ms=pad_ms,
                cpu_threads=args.cpu_threads, model_factory=factory,
                model_resolver=resolved.__getitem__,
                include_transcripts=args.include_transcripts,
            ))

    print()
    print(format_table(results))

    if args.json_out:
        # Hashing and the metadata walk run after every timed section.
        print("... hashing model artifacts", file=sys.stderr)
        artifacts = {}
        for name, resolution in resolved.items():
            key = os.path.basename(name) if os.path.isdir(name) else name
            selected_files = resolution.get("selected_files")
            artifacts[key] = {
                "repo_id": resolution.get("repo_id"),
                "revision": resolution.get("revision"),
                "subfolder": resolution.get("subfolder"),
                "selected_files": selected_files,
                "files": inspect_artifacts(
                    resolution.get("artifact_dir"), only_files=selected_files
                ),
            }
        safe_models = [os.path.basename(m) if os.path.isdir(m) else m for m in models]
        report = {
            "system": info,
            "dependencies": collect_dependencies("onnx-asr"),
            "artifacts": artifacts,
            "config": {
                "models": safe_models, "quantization": quantization, "pad_ms": args.pad_ms,
                "cpu_threads": args.cpu_threads, "runs": args.runs,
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
