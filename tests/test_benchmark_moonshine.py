"""Tests for the dev-only Moonshine benchmark (scripts/benchmark_moonshine.py)."""

import hashlib
import importlib.util
import json
import os
import sys
import types
import wave
import weakref

import numpy as np
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "scripts", "benchmark_moonshine.py")


@pytest.fixture(scope="module")
def bench():
    spec = importlib.util.spec_from_file_location("benchmark_moonshine_under_test", SCRIPT)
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


def _mem(mb):
    return {"working_set_mb": mb, "peak_working_set_mb": mb, "private_mb": mb}


def test_module_loads_without_moonshine_voice(monkeypatch):
    monkeypatch.setitem(sys.modules, "moonshine_voice", None)
    spec = importlib.util.spec_from_file_location("benchmark_moonshine_no_opt", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module.main)


def test_helpers_are_reused_from_benchmark_whisper(bench):
    for name in ("load_wav", "normalize_text", "word_edits", "compute_wer", "percentile",
                 "get_process_memory_mb"):
        assert os.path.basename(getattr(bench, name).__code__.co_filename) == "benchmark_whisper.py"


def test_inspect_artifacts_lists_sorted_hashes(bench, tmp_path):
    (tmp_path / "b.ort").write_bytes(b"bb")
    (tmp_path / "a.bin").write_bytes(b"a")
    (tmp_path / ".cache").mkdir()
    (tmp_path / ".cache" / "ignored").write_bytes(b"x")

    entries = bench.inspect_artifacts(str(tmp_path))

    assert [e["name"] for e in entries] == ["a.bin", "b.ort"]
    assert entries[1]["sha256"] == hashlib.sha256(b"bb").hexdigest()
    assert bench.inspect_artifacts(None) == []


def test_benchmark_config_metrics_close_and_privacy(bench):
    events = []
    refs = []

    class FakeTranscript:
        def __init__(self, text):
            self.lines = [types.SimpleNamespace(text=text)]

    class FakeModel:
        def transcribe_without_streaming(self, audio, sample_rate=None):
            assert isinstance(audio, list)
            assert sample_rate == 16000
            return FakeTranscript(" hola mundo ")

        def close(self):
            events.append("close")

    def factory(resolved):
        events.append("load")
        m = FakeModel()
        refs.append(weakref.ref(m))
        return m

    memory_vals = iter([_mem(30.0), _mem(110.0), _mem(200.0), _mem(220.0), _mem(80.0)])
    liveness = []

    def memory_reader():
        liveness.append(bool(refs) and refs[0]() is not None)
        return next(memory_vals)

    now = [0.0]

    def resolver(lang, arch):
        events.append("resolve")
        now[0] += 10.0
        return {"language": lang, "arch": arch, "model_dir": "/m", "model_arch": arch}

    clock_steps = iter([1.0, 0.0, 0.5, 0.0, 1.5])

    def clock():
        v = now[0]
        step = next(clock_steps, 0.0)
        now[0] += step
        return v

    clips = [bench.Clip("es1.wav", np.zeros(16000, np.float32), 2.0, reference="hola gran mundo")]
    result = bench.benchmark_config(
        "es", "TINY_STREAMING", clips, runs=2,
        model_factory=factory, model_resolver=resolver,
        include_transcripts=False, clock=clock, memory_reader=memory_reader,
    )

    assert events == ["resolve", "load", "close"]
    assert liveness == [False, True, True, True, False]
    assert result["cold_load_s"] == pytest.approx(1.0)
    assert result["warm_p50_s"] == pytest.approx(1.0)
    assert result["rtf_p50"] == pytest.approx(0.5)
    assert result["idle_ram_mb"] == 30.0
    assert result["loaded_ram_mb"] == 110.0
    assert result["peak_ram_mb"] == 220.0
    assert result["post_unload_ram_mb"] == 80.0
    assert result["wer"] == pytest.approx(1 / 3)
    assert "transcript" not in result["clips"][0]


def test_format_table_aligned_and_handles_empty(bench):
    rows = [{
        "language": "es", "arch": "TINY_STREAMING", "cold_load_s": 0.66,
        "warm_p50_s": 1.32, "warm_p95_s": 1.63, "rtf_p50": 0.074,
        "idle_ram_mb": 32.0, "loaded_ram_mb": 104.0, "peak_ram_mb": 230.0,
        "post_unload_ram_mb": 89.0, "wer": 0.06,
    }]
    lines = bench.format_table(rows).splitlines()
    assert len({len(line) for line in lines if line}) == 1
    assert "TINY_STREAMING" in lines[2] and "6.0%" in lines[2]
    assert len(bench.format_table([]).splitlines()) == 2


def test_main_privacy_safe_json_and_validation(bench, tmp_path, monkeypatch, capsys):
    clip = _write_wav(tmp_path / "es1.wav", np.zeros(1600, dtype="<i2"))
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "encoder.ort").write_bytes(b"enc")
    refs = tmp_path / "refs.json"
    refs.write_text(json.dumps({"es1.wav": "secreto privado"}), encoding="utf-8")
    out = tmp_path / "report.json"

    class FakeModel:
        def transcribe_without_streaming(self, audio, sample_rate=None):
            return types.SimpleNamespace(lines=[types.SimpleNamespace(text="secreto privado")])

        def close(self):
            pass

    monkeypatch.setattr(bench, "resolve_model", lambda lang, arch, model_dir=None: {
        "language": lang, "arch": arch, "model_dir": str(tmp_path / "model"),
        "model_arch": arch, "download_url": "https://download.moonshine.ai/model/x",
    })
    monkeypatch.setattr(bench, "make_model_factory", lambda: (lambda resolved: FakeModel()))
    monkeypatch.setattr(bench, "collect_dependencies", lambda root="moonshine-voice": [
        {"name": "moonshine-voice", "version": "0.1.6", "license": "MIT"}
    ])

    assert bench.main(["--clips", str(clip), "--lang", "es", "--runs", "0"]) == 2
    assert bench.main([
        "--clips", str(clip), "--lang", "es", "--arches", "tiny_streaming",
        "--refs", str(refs), "--runs", "1", "--json-out", str(out),
    ]) == 0

    captured = capsys.readouterr()
    raw = out.read_text(encoding="utf-8")
    assert "secreto privado" not in raw
    assert "secreto privado" not in captured.out
    assert "secreto privado" not in captured.err
    assert "model_dir" not in raw
    report = json.loads(raw)
    assert report["artifacts"]["es/TINY_STREAMING"]["files"][0]["name"] == "encoder.ort"
    assert report["config"]["include_transcripts"] is False
