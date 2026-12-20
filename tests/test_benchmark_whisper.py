"""Tests for the dev-only benchmark script (scripts/benchmark_whisper.py).

The script is not part of the `whisper_paste` package (it is never bundled or
installed), so it is loaded from its path. Nothing here loads real Whisper
weights: `benchmark_config` takes an injectable model factory, clock and
memory reader precisely so its bookkeeping can be checked deterministically.
"""

import importlib.util
import json
import os
import sys
import wave

import numpy as np
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "scripts", "benchmark_whisper.py")


@pytest.fixture(scope="module")
def bench():
    spec = importlib.util.spec_from_file_location("benchmark_whisper", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_wav(path, samples, rate=16000, channels=1, width=2):
    data = np.asarray(samples)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(rate)
        handle.writeframes(data.tobytes())
    return path


# --------------------------------------------------------------------------- #
# load_wav
# --------------------------------------------------------------------------- #
def test_load_wav_reads_16k_mono_int16_exactly(bench, tmp_path):
    pcm = np.array([0, 16384, -16384, 32767, -32768], dtype="<i2")
    path = _write_wav(tmp_path / "a.wav", pcm)

    audio, duration = bench.load_wav(path)

    assert audio.dtype == np.float32
    np.testing.assert_array_equal(audio, pcm.astype(np.float32) / 32768.0)
    assert duration == pytest.approx(5 / 16000)


def test_load_wav_downmixes_stereo_by_channel_mean(bench, tmp_path):
    # Interleaved L/R frames.
    pcm = np.array([16384, 0, -16384, -16384, 8192, 24576], dtype="<i2")
    path = _write_wav(tmp_path / "s.wav", pcm, channels=2)

    audio, duration = bench.load_wav(path)

    np.testing.assert_allclose(audio, [0.25, -0.5, 0.5])
    assert duration == pytest.approx(3 / 16000)


def test_load_wav_resamples_to_16k(bench, tmp_path):
    rate = 48000
    t = np.arange(rate) / rate  # one second
    pcm = (np.sin(2 * np.pi * 440 * t) * 10000).astype("<i2")
    path = _write_wav(tmp_path / "r.wav", pcm, rate=rate)

    audio, duration = bench.load_wav(path)

    assert len(audio) == 16000
    assert audio.dtype == np.float32
    assert duration == pytest.approx(1.0)
    assert np.max(np.abs(audio)) == pytest.approx(10000 / 32768, rel=0.02)


def test_load_wav_handles_8_and_32_bit_pcm(bench, tmp_path):
    eight = _write_wav(tmp_path / "8.wav", np.array([128, 192, 64], dtype=np.uint8), width=1)
    thirty_two = _write_wav(
        tmp_path / "32.wav", np.array([0, 2**30, -(2**31)], dtype="<i4"), width=4
    )

    np.testing.assert_allclose(bench.load_wav(eight)[0], [0.0, 0.5, -0.5])
    np.testing.assert_allclose(bench.load_wav(thirty_two)[0], [0.0, 0.5, -1.0])


def test_load_wav_rejects_24_bit(bench, tmp_path):
    path = tmp_path / "24.wav"
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(3)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00\x00" * 4)

    with pytest.raises(ValueError, match="sample width"):
        bench.load_wav(path)


def test_load_wav_rejects_empty_wav(bench, tmp_path):
    path = _write_wav(tmp_path / "empty.wav", np.array([], dtype="<i2"))

    with pytest.raises(ValueError, match="no audio samples"):
        bench.load_wav(path)


def test_load_wav_very_short_high_rate_clip_stays_non_empty(bench, tmp_path):
    """L1 regression: resampling 1 sample from 96 kHz must not round down to 0."""
    path = _write_wav(tmp_path / "tiny.wav", np.array([16384], dtype="<i2"), rate=96000)

    audio, duration = bench.load_wav(path)

    assert len(audio) >= 1
    assert duration > 0


# --------------------------------------------------------------------------- #
# normalize_text / compute_wer
# --------------------------------------------------------------------------- #
def test_normalize_text_keeps_spanish_letters(bench):
    assert bench.normalize_text("¿Cómo estás, niño?") == ["cómo", "estás", "niño"]


def test_normalize_text_lowercases_strips_punctuation_and_nfkc(bench):
    assert bench.normalize_text("Hello,   WORLD!  It's ﬁne.") == ["hello", "world", "its", "fine"]
    assert bench.normalize_text("Pingüino — ¡vale!") == ["pingüino", "vale"]
    assert bench.normalize_text("") == []


def test_normalize_text_treats_decomposed_accents_like_composed(bench):
    decomposed = "nin\u0303o"  # n + combining tilde
    assert bench.normalize_text(decomposed) == ["niño"]


def test_compute_wer_exact_match_is_zero(bench):
    assert bench.compute_wer("the cat sat down", "The cat sat down.") == 0.0


def test_compute_wer_one_substitution_in_four_words(bench):
    assert bench.compute_wer("the cat sat down", "the dog sat down") == 0.25


def test_compute_wer_counts_insertions_and_deletions(bench):
    assert bench.compute_wer("the cat sat", "the cat sat down") == pytest.approx(1 / 3)
    assert bench.compute_wer("the cat sat down", "the cat") == 0.5


def test_compute_wer_empty_reference(bench):
    assert bench.compute_wer("", "") == 0.0
    assert bench.compute_wer("", "something here") == 1.0


def test_word_edits_returns_edits_and_reference_length(bench):
    assert bench.word_edits("a b c d", "a x c") == (2, 4)


# --------------------------------------------------------------------------- #
# percentile
# --------------------------------------------------------------------------- #
def test_percentile_single_value(bench):
    assert bench.percentile([3.0], 50) == 3.0
    assert bench.percentile([3.0], 95) == 3.0


def test_percentile_interpolates_on_unsorted_input(bench):
    values = [4.0, 1.0, 3.0, 2.0]

    assert bench.percentile(values, 50) == pytest.approx(2.5)
    assert bench.percentile(values, 95) == pytest.approx(3.85)
    assert bench.percentile(values, 0) == 1.0
    assert bench.percentile(values, 100) == 4.0


def test_percentile_of_nothing_is_an_error(bench):
    with pytest.raises(ValueError):
        bench.percentile([], 50)


# --------------------------------------------------------------------------- #
# references and clip discovery
# --------------------------------------------------------------------------- #
def test_load_references_from_json_by_filename_or_stem(bench, tmp_path):
    refs_file = tmp_path / "refs.json"
    refs_file.write_text(
        json.dumps({"en1.wav": "hello world", "es1": "hola mundo"}), encoding="utf-8"
    )

    refs = bench.load_references(refs_file)

    assert bench.reference_for(refs, tmp_path / "en1.wav") == "hello world"
    assert bench.reference_for(refs, tmp_path / "es1.wav") == "hola mundo"
    assert bench.reference_for(refs, tmp_path / "other.wav") is None


def test_load_references_from_a_directory_of_txt_files(bench, tmp_path):
    ref_dir = tmp_path / "refs"
    ref_dir.mkdir()
    (ref_dir / "es1.txt").write_text("¿Cómo estás?\n", encoding="utf-8")
    (ref_dir / "ignored.md").write_text("nope", encoding="utf-8")

    refs = bench.load_references(ref_dir)

    assert bench.reference_for(refs, tmp_path / "es1.wav") == "¿Cómo estás?"
    assert bench.reference_for(refs, tmp_path / "ignored.wav") is None


def test_load_references_rejects_a_non_object_json(bench, tmp_path):
    refs_file = tmp_path / "refs.json"
    refs_file.write_text("[1, 2]", encoding="utf-8")

    with pytest.raises(ValueError):
        bench.load_references(refs_file)


def test_discover_clips_is_sorted_and_deduplicated(bench, tmp_path):
    clip_dir = tmp_path / "clips"
    clip_dir.mkdir()
    for name in ("b.wav", "a.WAV", "notes.txt"):
        (clip_dir / name).write_bytes(b"")
    single = tmp_path / "z.wav"
    single.write_bytes(b"")

    clips = bench.discover_clips([str(single), str(clip_dir), str(clip_dir / "b.wav")])

    assert [p.name for p in clips] == ["a.WAV", "b.wav", "z.wav"]


def test_discover_clips_rejects_missing_and_non_wav_paths(bench, tmp_path):
    with pytest.raises(FileNotFoundError):
        bench.discover_clips([str(tmp_path / "missing.wav")])
    other = tmp_path / "x.mp3"
    other.write_bytes(b"")
    with pytest.raises(ValueError):
        bench.discover_clips([str(other)])


# --------------------------------------------------------------------------- #
# benchmark_config
# --------------------------------------------------------------------------- #
class _Seg:
    def __init__(self, text):
        self.text = text


class FakeClock:
    """Each call advances by the next step; a deterministic perf_counter."""

    def __init__(self, steps):
        self.now = 0.0
        self.steps = list(steps)

    def __call__(self):
        value = self.now
        if self.steps:
            self.now += self.steps.pop(0)
        return value


def test_benchmark_config_reports_every_metric(bench):
    calls = []

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            calls.append(kwargs)
            return iter([_Seg(" hello "), _Seg("world ")]), object()

    created = []

    def factory(name):
        created.append(name)
        return FakeModel()

    memory = iter([
        {"working_set_mb": 100.0, "peak_working_set_mb": 100.0, "private_mb": 90.0},  # idle
        {"working_set_mb": 400.0, "peak_working_set_mb": 400.0, "private_mb": 380.0},  # loaded
        {"working_set_mb": 420.0, "peak_working_set_mb": 420.0, "private_mb": 390.0},  # run
        {"working_set_mb": 450.0, "peak_working_set_mb": 450.0, "private_mb": 400.0},  # run
        {"working_set_mb": 410.0, "peak_working_set_mb": 450.0, "private_mb": 395.0},  # run
        {"working_set_mb": 120.0, "peak_working_set_mb": 450.0, "private_mb": 100.0},  # unload
    ])
    # The clock is read in start/stop pairs: the load (2.0s), then each timed
    # run (1.0s, 2.0s, 3.0s). The warmup run is never timed.
    clock = FakeClock([2.0, 0.0, 1.0, 0.0, 2.0, 0.0, 3.0])
    clips = [bench.Clip(name="en1.wav", audio=np.zeros(16000, np.float32), duration_s=2.0,
                        reference="hello there world")]

    result = bench.benchmark_config(
        "small", 1, clips, runs=3, language="en", vad=True,
        model_factory=factory, include_transcripts=True,
        clock=clock, memory_reader=lambda: next(memory),
    )

    assert created == ["small"]
    # 1 warmup + 3 timed runs, all with the configured decoding options.
    assert len(calls) == 4
    assert all(c == {"language": "en", "beam_size": 1, "vad_filter": True} for c in calls)
    assert result["model"] == "small"
    assert result["beam_size"] == 1
    assert result["cold_load_s"] == pytest.approx(2.0)
    assert result["warm_latencies_s"] == pytest.approx([1.0, 2.0, 3.0])
    assert result["warm_p50_s"] == pytest.approx(2.0)
    assert result["warm_p95_s"] == pytest.approx(2.9)
    assert result["rtf_p50"] == pytest.approx(1.0)
    assert result["idle_ram_mb"] == 100.0
    assert result["loaded_ram_mb"] == 400.0
    assert result["peak_ram_mb"] == 450.0
    assert result["post_unload_ram_mb"] == 120.0
    # "hello world" vs "hello there world": one deletion out of three words.
    assert result["wer"] == pytest.approx(1 / 3)
    assert result["clips"][0]["transcript"] == "hello world"


def test_benchmark_config_excludes_resolver_time_from_cold_load(bench):
    """M3 regression: download/verification in model_resolver is outside cold_load_s."""
    class FakeModel:
        def transcribe(self, audio, **kwargs):
            return [_Seg("hi")], object()

    resolved_refs = []
    # 50.0s spent in resolver (must NOT be timed), then 1.5s for model load,
    # then 0.25s for 1 timed run.
    clock_now = [0.0]

    def clock():
        return clock_now[0]

    def slow_resolver(name):
        clock_now[0] += 50.0
        return f"/cached/{name}"

    def factory(model_ref):
        resolved_refs.append(model_ref)
        clock_now[0] += 1.5
        return FakeModel()

    clips = [bench.Clip(name="a.wav", audio=np.zeros(16000, np.float32), duration_s=1.0)]

    result = bench.benchmark_config(
        "small", 1, clips, runs=1, language="en", vad=True,
        model_factory=factory, model_resolver=slow_resolver,
        clock=clock, memory_reader=lambda: None,
    )

    assert resolved_refs == ["/cached/small"]
    assert result["cold_load_s"] == pytest.approx(1.5)
    assert "transcript" not in result["clips"][0]


def test_benchmark_config_micro_averages_wer_across_unequal_clips(bench):
    """Micro-WER weights by reference word count, not unweighted clip mean."""
    outputs = iter([
        "wrong",                                       # warmup clip 1
        "wrong",                                       # timed clip 1: 1/1 edit (100%)
        "one two three four five six seven eight nine",  # warmup clip 2
        "one two three four five six seven eight nine",  # timed clip 2: 0/9 edits (0%)
    ])

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            return [_Seg(next(outputs))], object()

    clips = [
        bench.Clip("c1.wav", np.zeros(16000, np.float32), 1.0, reference="right"),
        bench.Clip("c2.wav", np.zeros(16000, np.float32), 1.0,
                   reference="one two three four five six seven eight nine"),
    ]

    result = bench.benchmark_config(
        "small", 1, clips, runs=1, language="en", vad=True,
        model_factory=lambda name: FakeModel(), memory_reader=lambda: None,
    )

    # 1 edit out of 10 total reference words = 0.10 (NOT macro-average 0.50).
    assert result["wer"] == pytest.approx(0.10)


def test_benchmark_config_without_memory_or_references(bench):
    class FakeModel:
        def transcribe(self, audio, **kwargs):
            return [], object()

    clips = [bench.Clip(name="a.wav", audio=np.zeros(10, np.float32), duration_s=0.5,
                        reference=None)]

    result = bench.benchmark_config(
        "base", 5, clips, runs=1, language=None, vad=False,
        model_factory=lambda name: FakeModel(), memory_reader=lambda: None,
    )

    assert result["wer"] is None
    assert result["idle_ram_mb"] is None
    assert result["peak_ram_mb"] is None
    assert result["post_unload_ram_mb"] is None
    assert len(result["warm_latencies_s"]) == 1


def test_format_table_has_the_expected_columns(bench):
    rows = [{
        "model": "small", "beam_size": 1, "cold_load_s": 2.5, "warm_p50_s": 0.8,
        "warm_p95_s": 1.1, "rtf_p50": 0.25, "idle_ram_mb": 100.0, "peak_ram_mb": 600.0,
        "post_unload_ram_mb": 130.0, "wer": 0.125,
    }, {
        "model": "base", "beam_size": 5, "cold_load_s": 1.0, "warm_p50_s": 0.5,
        "warm_p95_s": 0.6, "rtf_p50": 0.1, "idle_ram_mb": None, "peak_ram_mb": None,
        "post_unload_ram_mb": None, "wer": None,
    }]

    table = bench.format_table(rows)
    lines = table.splitlines()

    for column in ("Model", "Beam", "Cold Load (s)", "Warm p50 (s)", "Warm p95 (s)",
                   "RTF", "Idle MB", "Peak MB", "Post-Unload MB", "WER"):
        assert column in lines[0]
    assert "small" in table and "12.5%" in table and "n/a" in table
    assert len({len(line) for line in lines if line}) == 1  # aligned columns


# --------------------------------------------------------------------------- #
# memory sampling, CLI
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 K32GetProcessMemoryInfo")
def test_process_memory_is_readable_on_windows(bench):
    sample = bench.get_process_memory_mb()

    assert sample["working_set_mb"] > 0
    assert sample["peak_working_set_mb"] >= sample["working_set_mb"]
    assert sample["private_mb"] > 0


def test_parser_defaults_match_the_documented_matrix(bench):
    args = bench.build_parser().parse_args(["--clips", "x.wav"])

    assert args.models == ["small", "base"]
    assert args.beam_sizes == [1, 5]
    assert args.runs == 5
    assert args.compute_type == "int8"
    assert args.cpu_threads == 0
    assert args.vad is True
    assert args.lang is None
    assert args.json_out is None


def test_main_writes_a_json_report_and_omits_transcripts_by_default(bench, tmp_path, monkeypatch):
    clip = _write_wav(tmp_path / "en1.wav", np.zeros(1600, dtype="<i2"))
    out = tmp_path / "report.json"
    out_with_tx = tmp_path / "report-tx.json"

    class FakeModel:
        def transcribe(self, audio, **kwargs):
            return [_Seg("secret dictation")], object()

    resolved = []
    monkeypatch.setattr(bench, "resolve_model", lambda name: resolved.append(name) or f"/dir/{name}")
    monkeypatch.setattr(bench, "make_model_factory", lambda compute_type, cpu_threads: (lambda ref: FakeModel()))

    code = bench.main(["--clips", str(clip), "--models", "tiny", "--beam-sizes", "1", "5",
                       "--runs", "1", "--lang", "auto", "--json-out", str(out)])

    assert code == 0
    # Resolved once upfront for both beam sizes.
    assert resolved == ["tiny"]
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["config"]["language"] is None
    assert report["config"]["include_transcripts"] is False
    assert [r["model"] for r in report["results"]] == ["tiny", "tiny"]
    assert report["clips"][0]["name"] == "en1.wav"
    assert "transcript" not in report["results"][0]["clips"][0]

    code = bench.main(["--clips", str(clip), "--models", "tiny", "--beam-sizes", "1",
                       "--runs", "1", "--include-transcripts", "--json-out", str(out_with_tx)])
    assert code == 0
    report_tx = json.loads(out_with_tx.read_text(encoding="utf-8"))
    assert report_tx["results"][0]["clips"][0]["transcript"] == "secret dictation"


def test_main_reports_malformed_and_empty_wavs_cleanly(bench, tmp_path, capsys):
    """L1 regression: malformed or empty WAV exits 2 with a concise error."""
    bad = tmp_path / "corrupt.wav"
    bad.write_bytes(b"not a wav file at all")

    assert bench.main(["--clips", str(bad)]) == 2
    assert "error:" in capsys.readouterr().err

    empty = _write_wav(tmp_path / "empty.wav", np.array([], dtype="<i2"))
    assert bench.main(["--clips", str(empty)]) == 2
    assert "no audio samples" in capsys.readouterr().err
