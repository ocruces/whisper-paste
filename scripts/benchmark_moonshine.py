"""Benchmark Moonshine (moonshine-voice, CPU) on local WAV clips (developer tool).

Measures, for every requested architecture on one language:

* cold load time - constructing ``moonshine_voice.transcriber.Transcriber``
  in this process. Model files are downloaded/resolved *before* the idle RAM
  sample and before the cold-load clock starts;
* warm latency - p50/p95 over ``--runs`` timed transcriptions per clip after
  one untimed warm-up per clip, plus the median real-time factor
  (latency / clip duration; below 1.0 is faster than real time);
* RAM - working set before the load, after it, peak sampled across timed runs,
  and after ``transcriber.close(); del transcriber; gc.collect()`` (Win32 only);
* WER - micro-averaged word error rate when reference transcripts are given
  (``--refs``), reusing ``scripts/benchmark_whisper.py`` normalization and math.

With ``--json-out``, the report records host/library versions, the installed
dependency tree of ``moonshine-voice``, model file sizes and SHA-256 digests
(without exposing absolute local cache paths or raw transcripts unless
``--include-transcripts`` is passed).

Dev-only: never imported by ``whisper_paste``, not installed with the package,
not bundled in the portable ZIP. ``moonshine-voice`` belongs in an isolated
eval venv (e.g. ``build\\moonshine-eval-venv``), never in ``.venv``.

Example (Windows, from the repository root)::

    build\\moonshine-eval-venv\\Scripts\\python.exe scripts\\benchmark_moonshine.py ^
        --lang es --arches tiny_streaming small_streaming ^
        --clips clips\\es --refs clips\\es\\refs.json --runs 3 --json-out bench.json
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
    """Import the sibling script by path so this works from any cwd uninstalled."""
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


# --------------------------------------------------------------------------- #
# Artifacts and dependencies
# --------------------------------------------------------------------------- #
def _sha256(path, chunk=1024 * 1024):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def inspect_artifacts(model_dir):
    """Sorted list of ``{name, size_bytes, sha256}`` for files under ``model_dir``."""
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


def _requirement_target(requirement):
    try:
        from packaging.requirements import InvalidRequirement, Requirement
    except ImportError:
        if ";" in requirement:
            return None
        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
        return match.group(1) if match else None
    try:
        parsed = Requirement(requirement)
    except InvalidRequirement:
        return None
    if parsed.marker is not None and not parsed.marker.evaluate({"extra": ""}):
        return None
    return parsed.name


def collect_dependencies(root_package="moonshine-voice", *, metadata_fn=None):
    """Installed distributions reachable from ``root_package`` (no extras)."""
    if metadata_fn is None:
        metadata_fn = importlib.metadata.metadata
    queue = collections.deque([root_package])
    seen, found = set(), []
    while queue:
        name = queue.popleft()
        key = _canonical(name)
        if key in seen:
            continue
        seen.add(key)
        try:
            meta = metadata_fn(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        found.append({
            "name": meta.get("Name") or name,
            "version": meta.get("Version"),
            "license": _license_summary(meta),
        })
        for requirement in meta.get_all("Requires-Dist") or []:
            dep = _requirement_target(requirement)
            if dep and _canonical(dep) not in seen:
                queue.append(dep)
    return sorted(found, key=lambda d: _canonical(d["name"]))


# --------------------------------------------------------------------------- #
# Model resolution and construction
# --------------------------------------------------------------------------- #
def _parse_arch_name(arch_name):
    return str(arch_name).strip().upper().replace("-", "_")


def resolve_model(language, arch_name, *, model_dir=None, mv=None):
    """Resolve/download a Moonshine model WITHOUT creating a Transcriber session."""
    if mv is None:
        import moonshine_voice as mv

    normalized = _parse_arch_name(arch_name)
    arch = getattr(mv.ModelArch, normalized)
    if model_dir is not None:
        abs_dir = os.path.abspath(model_dir)
        return {
            "language": language,
            "arch": normalized,
            "model_dir": abs_dir,
            "model_arch": arch,
            "download_url": None,
        }

    download_url = None
    try:
        from moonshine_voice import download as dl
        info = dl.find_model_info(language, arch)
        download_url = info.get("download_url")
    except Exception:
        pass

    model_path, resolved_arch = mv.get_model_for_language(language, arch)
    return {
        "language": language,
        "arch": resolved_arch.name if hasattr(resolved_arch, "name") else normalized,
        "model_dir": str(model_path),
        "model_arch": resolved_arch,
        "download_url": download_url,
    }


def make_model_factory():
    """Return ``factory(resolved) -> Transcriber`` importing lazily inside the timer."""
    def factory(resolved):
        from moonshine_voice.transcriber import Transcriber

        return Transcriber(
            model_path=resolved["model_dir"],
            model_arch=resolved["model_arch"],
        )
    return factory


def _transcribe(model, audio):
    result = model.transcribe_without_streaming(audio.tolist(), sample_rate=TARGET_RATE)
    if result is None:
        return ""
    if isinstance(result, str):
        return result.strip()
    lines = getattr(result, "lines", None)
    if lines is not None:
        return " ".join(str(getattr(line, "text", "")).strip() for line in lines).strip()
    return str(result).strip()


# --------------------------------------------------------------------------- #
# Benchmark
# --------------------------------------------------------------------------- #
def benchmark_config(language, arch_name, clips, *, runs, model_factory,
                     model_resolver=None, include_transcripts=False,
                     clock=time.perf_counter,
                     memory_reader=get_process_memory_mb):
    """Benchmark one (language, arch) combination and return its metrics."""
    resolved = model_resolver(language, arch_name) if model_resolver is not None else {
        "language": language, "arch": arch_name, "model_dir": None, "model_arch": arch_name,
    }

    gc.collect()
    idle = memory_reader()

    started = clock()
    model = model_factory(resolved)
    cold_load_s = clock() - started
    loaded = memory_reader()
    peak = _working_set(loaded)

    latencies, rtfs, clip_results = [], [], []
    total_edits = total_words = 0
    for clip in clips:
        _transcribe(model, clip.audio)  # warm-up
        transcript = None
        clip_latencies = []
        for _ in range(runs):
            started = clock()
            text = _transcribe(model, clip.audio)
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

    close = getattr(model, "close", None)
    if callable(close):
        close()
    del close
    del model
    gc.collect()
    post_unload = memory_reader()

    return {
        "language": language,
        "arch": _parse_arch_name(arch_name),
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
    ("Lang", "language", "{}"),
    ("Arch", "arch", "{}"),
    ("Cold Load (s)", "cold_load_s", "{:.2f}"),
    ("Warm p50 (s)", "warm_p50_s", "{:.2f}"),
    ("Warm p95 (s)", "warm_p95_s", "{:.2f}"),
    ("RTF", "rtf_p50", "{:.3f}"),
    ("Idle MB", "idle_ram_mb", "{:.0f}"),
    ("Loaded MB", "loaded_ram_mb", "{:.0f}"),
    ("Peak MB", "peak_ram_mb", "{:.0f}"),
    ("Post-Unload MB", "post_unload_ram_mb", "{:.0f}"),
    ("WER", "wer", "{:.1%}"),
)


def format_table(results):
    """An aligned plain-text table, one row per (language, arch)."""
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
        "moonshine_voice": _installed_version("moonshine-voice"),
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser():
    parser = argparse.ArgumentParser(
        description="Benchmark Moonshine (moonshine-voice, CPU) on local WAV clips.",
    )
    parser.add_argument("--clips", nargs="+", required=True, metavar="PATH",
                        help=".wav files and/or directories scanned for *.wav")
    parser.add_argument("--lang", required=True, metavar="CODE",
                        help="Moonshine language code, e.g. en, es, de, fr, ja")
    parser.add_argument("--arches", nargs="+", default=["tiny_streaming", "small_streaming"],
                        metavar="ARCH",
                        help="ModelArch names (default: tiny_streaming small_streaming)")
    parser.add_argument("--model-dir", default=None, metavar="PATH",
                        help="optional local model directory (single arch only)")
    parser.add_argument("--refs", default=None, metavar="PATH",
                        help="JSON object {clip name or stem: text} or a directory "
                             "of <stem>.txt reference transcripts")
    parser.add_argument("--runs", type=int, default=3, metavar="N",
                        help="timed runs per clip after one warm-up (default: 3)")
    parser.add_argument("--json-out", default=None, metavar="PATH",
                        help="also write structured results, artifact hashes and "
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
    arches = [_parse_arch_name(a) for a in dict.fromkeys(args.arches)]
    if args.model_dir and len(arches) != 1:
        print("error: --model-dir can only be used with a single --arches value",
              file=sys.stderr)
        return 2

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
          f"moonshine-voice {info['moonshine_voice']}")
    print(f"Clips: {len(clips)} ({sum(c.duration_s for c in clips):.1f}s audio, "
          f"{sum(c.reference is not None for c in clips)} with references) | "
          f"lang: {args.lang} | arches: {arches} | runs: {args.runs}")

    resolved = {}
    for arch in arches:
        prep_start = time.perf_counter()
        try:
            resolved[arch] = resolve_model(args.lang, arch, model_dir=args.model_dir)
        except Exception as exc:  # noqa: BLE001 - dev tool: report and stop
            print(f"error: could not prepare {args.lang}/{arch}: {exc}", file=sys.stderr)
            return 1
        prep_s = time.perf_counter() - prep_start
        print(f"... prepared {args.lang}/{arch} in {prep_s:.2f}s", file=sys.stderr)

    factory = make_model_factory()
    results = []
    for arch in arches:
        print(f"... {args.lang}/{arch}", file=sys.stderr)
        results.append(benchmark_config(
            args.lang, arch, clips, runs=args.runs, model_factory=factory,
            model_resolver=lambda lang, a: resolved[a],
            include_transcripts=args.include_transcripts,
        ))

    print()
    print(format_table(results))

    if args.json_out:
        print("... hashing model artifacts", file=sys.stderr)
        artifacts = {
            f"{args.lang}/{arch}": {
                "download_url": resolved[arch].get("download_url"),
                "files": inspect_artifacts(resolved[arch].get("model_dir")),
            }
            for arch in arches
        }
        report = {
            "system": info,
            "dependencies": collect_dependencies("moonshine-voice"),
            "artifacts": artifacts,
            "config": {
                "language": args.lang,
                "arches": arches,
                "runs": args.runs,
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
