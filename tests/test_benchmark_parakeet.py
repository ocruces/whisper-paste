"""Tests for the dev-only Parakeet benchmark (scripts/benchmark_parakeet.py).

The script is a Stage 1 evaluation tool: it is never bundled or installed and
its onnx-asr / onnxruntime dependencies live in an isolated eval venv, so it is
loaded from its path and nothing here needs onnx-asr, onnxruntime or the
network. Model construction, Hugging Face access, package metadata, the clock
and the memory reader are all injectable for exactly that reason.
"""

import hashlib
import importlib.util
import json
import os
import sys
import types
import wave

import numpy as np
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "scripts", "benchmark_parakeet.py")
WHISPER_SCRIPT = os.path.join(REPO_ROOT, "scripts", "benchmark_whisper.py")
OPTIONAL_MODULES = ("onnx_asr", "onnxruntime", "huggingface_hub")


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def bench():
    return _load(SCRIPT, "benchmark_parakeet_under_test")


@pytest.fixture(scope="module")
def whisper_bench():
    return _load(WHISPER_SCRIPT, "benchmark_whisper_reference")


def _write_wav(path, samples, rate=16000, channels=1, width=2):
    data = np.asarray(samples)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(rate)
        handle.writeframes(data.tobytes())
    return path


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


def _mem(mb):
    return {"working_set_mb": mb, "peak_working_set_mb": mb, "private_mb": mb}


# --------------------------------------------------------------------------- #
# Module loading and helper reuse
# --------------------------------------------------------------------------- #
def test_module_loads_without_optional_dependencies(monkeypatch):
    # A None entry in sys.modules makes `import x` raise ImportError, so this
    # proves the module top level never imports the optional stack.
    for name in OPTIONAL_MODULES:
        monkeypatch.setitem(sys.modules, name, None)

    module = _load(SCRIPT, "benchmark_parakeet_no_optional_deps")

    assert callable(module.main)


def test_module_loads_from_any_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [p for p in sys.path
                                      if os.path.abspath(p or ".") != os.path.join(REPO_ROOT, "scripts")])

    module = _load(SCRIPT, "benchmark_parakeet_other_cwd")

    assert module.TARGET_RATE == 16000


def test_helpers_are_reused_from_the_whisper_benchmark_not_copied(bench):
    for name in ("Clip", "load_wav", "discover_clips", "load_references", "reference_for",
                 "normalize_text", "word_edits", "compute_wer", "percentile",
                 "get_process_memory_mb", "_working_set"):
        obj = getattr(bench, name)
        code = getattr(obj, "__code__", None)
        if code is not None:
            assert os.path.basename(code.co_filename) == "benchmark_whisper.py", name
        else:  # the Clip dataclass
            assert sys.modules[obj.__module__].__file__.endswith("benchmark_whisper.py")
    assert bench.TARGET_RATE == 16000


def test_reused_helpers_behave_like_the_whisper_benchmark(bench, whisper_bench, tmp_path):
    pcm = np.array([0, 16384, -16384, 32767, -32768], dtype="<i2")
    path = _write_wav(tmp_path / "a.wav", pcm)

    audio, duration = bench.load_wav(path)
    ref_audio, ref_duration = whisper_bench.load_wav(path)

    np.testing.assert_array_equal(audio, ref_audio)
    assert duration == ref_duration
    text = "¿Qué tal, Señor Müller? It's fine."
    assert bench.normalize_text(text) == whisper_bench.normalize_text(text)
    assert bench.word_edits("a b c d", "a x c") == whisper_bench.word_edits("a b c d", "a x c")
    assert bench.compute_wer("hello there world", "hello world") == pytest.approx(1 / 3)
    assert bench.percentile([3.0, 1.0, 2.0], 95) == whisper_bench.percentile([3.0, 1.0, 2.0], 95)


# --------------------------------------------------------------------------- #
# pad_audio
# --------------------------------------------------------------------------- #
def test_pad_audio_zero_returns_contiguous_float32_of_same_length(bench):
    audio = np.arange(10, dtype=np.float64)[::2]  # non-contiguous, wrong dtype

    padded = bench.pad_audio(audio, 0)

    assert padded.dtype == np.float32
    assert padded.flags["C_CONTIGUOUS"]
    np.testing.assert_array_equal(padded, audio.astype(np.float32))


def test_pad_audio_prepends_rounded_zero_samples(bench):
    audio = np.ones(100, dtype=np.float32)

    padded = bench.pad_audio(audio, 500)

    assert padded.dtype == np.float32
    assert padded.flags["C_CONTIGUOUS"]
    assert len(padded) == 8000 + 100
    assert not padded[:8000].any()
    np.testing.assert_array_equal(padded[8000:], audio)
    # 1 ms at 16 kHz is 16 samples; 250 ms at 8 kHz is 2000.
    assert len(bench.pad_audio(audio, 1)) == 116
    assert len(bench.pad_audio(np.ones(4, np.float32), 250, sample_rate=8000)) == 2004


def test_pad_audio_rejects_negative_padding(bench):
    with pytest.raises(ValueError):
        bench.pad_audio(np.zeros(4, np.float32), -1)


# --------------------------------------------------------------------------- #
# inspect_artifacts
# --------------------------------------------------------------------------- #
def test_inspect_artifacts_lists_sorted_files_with_sizes_and_sha256(bench, tmp_path):
    (tmp_path / "b.onnx").write_bytes(b"bbbb")
    (tmp_path / "a.txt").write_bytes(b"a")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "c.json").write_bytes(b"{}")
    (tmp_path / ".cache").mkdir()
    (tmp_path / ".cache" / "meta.lock").write_bytes(b"ignored")

    entries = bench.inspect_artifacts(str(tmp_path))

    assert [e["name"] for e in entries] == ["a.txt", "b.onnx", "sub/c.json"]
    assert [e["size_bytes"] for e in entries] == [1, 4, 2]
    assert entries[1]["sha256"] == hashlib.sha256(b"bbbb").hexdigest()
    assert all(len(e["sha256"]) == 64 for e in entries)


def test_inspect_artifacts_of_missing_or_none_dir_is_empty(bench, tmp_path):
    assert bench.inspect_artifacts(None) == []
    assert bench.inspect_artifacts(str(tmp_path / "nope")) == []


def test_inspect_artifacts_only_files_ignores_stale_mixed_precision_weights(bench, tmp_path):
    (tmp_path / "encoder-model.int8.onnx").write_bytes(b"int8")
    (tmp_path / "encoder-model.onnx").write_bytes(b"stale-fp32-bytes")
    (tmp_path / "encoder-model.onnx.data").write_bytes(b"huge-stale-data")
    (tmp_path / "vocab.txt").write_bytes(b"v")

    entries = bench.inspect_artifacts(
        str(tmp_path), only_files=["vocab.txt", "encoder-model.int8.onnx"]
    )

    assert [e["name"] for e in entries] == ["encoder-model.int8.onnx", "vocab.txt"]
    assert entries[0]["sha256"] == hashlib.sha256(b"int8").hexdigest()

    with pytest.raises(FileNotFoundError, match="missing.onnx"):
        bench.inspect_artifacts(str(tmp_path), only_files=["missing.onnx"])


# --------------------------------------------------------------------------- #
# collect_dependencies
# --------------------------------------------------------------------------- #
class _FakeMeta:
    def __init__(self, name, version, requires=(), license=None, expression=None,
                 classifiers=()):
        self.fields = {"Name": name, "Version": version}
        if license is not None:
            self.fields["License"] = license
        if expression is not None:
            self.fields["License-Expression"] = expression
        self.multi = {"Requires-Dist": list(requires), "Classifier": list(classifiers)}

    def get(self, key, default=None):
        return self.fields.get(key, default)

    def get_all(self, key, default=None):
        return self.multi.get(key) or default


def _metadata_fn(table):
    import importlib.metadata as md

    def lookup(name):
        key = name.lower().replace("_", "-")
        if key not in table:
            raise md.PackageNotFoundError(name)
        return table[key]
    return lookup


def test_collect_dependencies_walks_breadth_first_and_is_cycle_safe(bench):
    table = {
        "onnx-asr": _FakeMeta("onnx-asr", "0.7.0", requires=[
            "numpy",
            'onnxruntime>=1.18; extra == "cpu"',
            'huggingface-hub[cli]>=0.20; extra == "hub"',
            'gpu-only; extra == "gpu"',
        ], expression="MIT"),
        "numpy": _FakeMeta("numpy", "2.1.0", license="BSD-3-Clause"),
        "onnxruntime": _FakeMeta("onnxruntime", "1.20.0", requires=[
            "numpy>=1.21", "coloredlogs", 'pytest; extra == "test"',
        ], license="MIT License\n\nPermission is hereby granted..."),
        "coloredlogs": _FakeMeta("coloredlogs", "15.0", requires=["onnxruntime"],
                                 classifiers=["License :: OSI Approved :: MIT License"]),
        "huggingface-hub": _FakeMeta("huggingface_hub", "0.30.0", requires=[
            "filelock",
            'click; extra == "cli"',
            'tqdm>=4.42.1; python_version < "2"',
        ], expression="Apache-2.0"),
        "filelock": _FakeMeta("filelock", "3.16"),
        "click": _FakeMeta("click", "8.1", license="BSD-3-Clause"),
        "gpu-only": _FakeMeta("gpu-only", "1.0"),
        "pytest": _FakeMeta("pytest", "8.0"),
        "tqdm": _FakeMeta("tqdm", "4.66"),
    }

    deps = bench.collect_dependencies("onnx-asr", metadata_fn=_metadata_fn(table))

    names = [d["name"] for d in deps]
    assert names == sorted(names, key=str.lower)
    # Explicit root extras ("cpu", "hub") are followed; installed but unrequested
    # root extras ("gpu") and unrequested transitive extras ("test") are skipped;
    # requested transitive extras ("cli") are propagated; unmet markers are skipped.
    assert set(names) == {"onnx-asr", "numpy", "onnxruntime", "coloredlogs",
                          "huggingface_hub", "filelock", "click"}
    by_name = {d["name"]: d for d in deps}
    assert by_name["onnx-asr"] == {"name": "onnx-asr", "version": "0.7.0", "license": "MIT"}
    assert by_name["onnxruntime"]["license"] == "MIT License"
    assert by_name["coloredlogs"]["license"] == "MIT License"
    assert by_name["filelock"]["license"] is None


def test_collect_dependencies_of_missing_root_is_empty(bench):
    assert bench.collect_dependencies("onnx-asr", metadata_fn=_metadata_fn({})) == []


# --------------------------------------------------------------------------- #
# Model file selection, resolution and the factory
# --------------------------------------------------------------------------- #
PARAKEET_FILES = [
    ".gitattributes", "README.md", "config.json", "vocab.txt", "nemo128.onnx",
    "encoder-model.onnx", "encoder-model.onnx.data", "encoder-model.int8.onnx",
    "decoder_joint-model.onnx", "decoder_joint-model.int8.onnx",
]


def test_select_model_files_keeps_quantized_weights_and_shared_files(bench):
    selected = bench.select_model_files(PARAKEET_FILES, "int8")

    assert selected == sorted([
        "README.md", "config.json", "vocab.txt", "nemo128.onnx",
        "encoder-model.int8.onnx", "decoder_joint-model.int8.onnx",
    ])


def test_select_model_files_without_quantization_skips_quantized_variants(bench):
    selected = bench.select_model_files(PARAKEET_FILES, None)

    assert "encoder-model.onnx" in selected and "encoder-model.onnx.data" in selected
    assert not any(".int8." in name for name in selected)


def test_select_model_files_handles_tagged_only_and_rejects_missing_variant(bench):
    tagged_only = [
        "config.json", "encoder.int8.onnx", "encoder.fp16.onnx", "nemo128.onnx",
    ]
    assert bench.select_model_files(tagged_only, "int8") == [
        "config.json", "encoder.int8.onnx", "nemo128.onnx",
    ]
    with pytest.raises(ValueError, match="full-precision weights unavailable"):
        bench.select_model_files(tagged_only, None)
    with pytest.raises(ValueError, match="quantization 'q4' unavailable"):
        bench.select_model_files(PARAKEET_FILES, "q4")


def test_resolve_model_returns_local_directories_as_is(bench, tmp_path):
    class ExplodingHub:
        def __getattr__(self, name):
            raise AssertionError("a local directory must not touch the hub")

    resolved = bench.resolve_model(str(tmp_path), "int8", hub=ExplodingHub())

    assert resolved["model_ref"] == os.path.abspath(str(tmp_path))
    assert resolved["artifact_dir"] == os.path.abspath(str(tmp_path))
    assert resolved["repo_id"] is None and resolved["revision"] is None


def test_resolve_model_downloads_a_pinned_snapshot_without_loading(bench, tmp_path):
    calls = []

    class FakeHub:
        def model_info(self, repo_id):
            calls.append(("model_info", repo_id))
            return types.SimpleNamespace(
                sha="abc123",
                siblings=[types.SimpleNamespace(rfilename=f) for f in PARAKEET_FILES],
            )

        def snapshot_download(self, repo_id, **kwargs):
            calls.append(("snapshot_download", repo_id, kwargs))
            return str(tmp_path)

    resolved = bench.resolve_model("nemo-parakeet-tdt-0.6b-v3", "int8", hub=FakeHub())

    repo = "istupakov/parakeet-tdt-0.6b-v3-onnx"
    assert calls[0] == ("model_info", repo)
    assert calls[1][0:2] == ("snapshot_download", repo)
    assert calls[1][2]["revision"] == "abc123"
    assert "encoder-model.onnx.data" not in calls[1][2]["allow_patterns"]
    assert "encoder-model.int8.onnx" in calls[1][2]["allow_patterns"]
    assert resolved == {
        "model_ref": "nemo-parakeet-tdt-0.6b-v3",
        "model_type": "nemo-parakeet-tdt-0.6b-v3",
        "artifact_dir": str(tmp_path),
        "repo_id": repo,
        "revision": "abc123",
        "subfolder": None,
        "selected_files": sorted([
            "README.md", "config.json", "vocab.txt", "nemo128.onnx",
            "encoder-model.int8.onnx", "decoder_joint-model.int8.onnx",
        ]),
    }


def test_resolve_model_default_does_not_import_onnx_asr(bench, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "onnx_asr", None)

    class FakeHub:
        def model_info(self, repo_id):
            return types.SimpleNamespace(sha="abc", siblings=[])

        def snapshot_download(self, repo_id, **kwargs):
            return str(tmp_path)

    resolved = bench.resolve_model("nemo-parakeet-tdt-0.6b-v3", "int8", hub=FakeHub())

    assert resolved["repo_id"] == "istupakov/parakeet-tdt-0.6b-v3-onnx"


def test_resolve_model_uses_create_asr_resolver_and_supports_offline_cache(bench, tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "encoder.int8.onnx").write_bytes(b"i8")
    (tmp_path / "sub" / "encoder.onnx").write_bytes(b"fp32")
    (tmp_path / "sub" / "config.json").write_bytes(b"{}")

    def fake_resolver_factory(name):
        assert name == "custom-asr"
        return types.SimpleNamespace(repo_id="org/custom-onnx", revision="rev42", subfolder="sub")

    dl_calls = []

    class OfflineHub:
        def model_info(self, repo_id, revision=None):
            raise ConnectionError("offline")

        def snapshot_download(self, repo_id, **kwargs):
            dl_calls.append((repo_id, kwargs))
            return str(tmp_path)

    resolved = bench.resolve_model(
        "custom-asr", "int8", hub=OfflineHub(), resolver_factory=fake_resolver_factory
    )

    assert dl_calls == [("org/custom-onnx", {"local_files_only": True, "revision": "rev42"})]
    assert resolved["repo_id"] == "org/custom-onnx"
    assert resolved["revision"] == "rev42"
    assert resolved["subfolder"] == "sub"
    assert resolved["selected_files"] == ["sub/config.json", "sub/encoder.int8.onnx"]


def test_resolve_model_prefers_the_installed_library_registry(bench, tmp_path):
    class FakeHub:
        def model_info(self, repo_id):
            return types.SimpleNamespace(sha="r", siblings=[])

        def snapshot_download(self, repo_id, **kwargs):
            return str(tmp_path)

    resolved = bench.resolve_model("some-model", "int8", hub=FakeHub(),
                                   registry={"some-model": "org/some-model-onnx"})

    assert resolved["repo_id"] == "org/some-model-onnx"


def test_resolve_model_rejects_unknown_names(bench):
    with pytest.raises(ValueError, match="unknown model"):
        bench.resolve_model("no-such-model", "int8", hub=object(), registry={})


def _install_fake_onnx(monkeypatch):
    loads = []
    fake_asr = types.ModuleType("onnx_asr")
    fake_asr.load_model = lambda *args, **kwargs: loads.append((args, kwargs)) or "MODEL"

    class SessionOptions:
        intra_op_num_threads = 0
        inter_op_num_threads = 0

    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.SessionOptions = SessionOptions
    monkeypatch.setitem(sys.modules, "onnx_asr", fake_asr)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    return loads


def test_make_model_factory_loads_resolved_snapshot_on_cpu(bench, monkeypatch):
    loads = _install_fake_onnx(monkeypatch)
    factory = bench.make_model_factory("int8", 0)

    model = factory({"model_ref": "nemo-parakeet-tdt-0.6b-v3",
                     "model_type": "nemo-parakeet-tdt-0.6b-v3",
                     "artifact_dir": "/snap", "repo_id": "r", "revision": "x"})

    assert model == "MODEL"
    (args, kwargs), = loads
    assert args == ("nemo-parakeet-tdt-0.6b-v3",)
    assert kwargs["path"] == "/snap"
    assert kwargs["quantization"] == "int8"
    assert kwargs["providers"] == ["CPUExecutionProvider"]
    assert "sess_options" not in kwargs


def test_make_model_factory_configures_threads(bench, monkeypatch):
    loads = _install_fake_onnx(monkeypatch)

    bench.make_model_factory("int8", 4)("nemo-parakeet-tdt-0.6b-v3")

    (args, kwargs), = loads
    assert args == ("nemo-parakeet-tdt-0.6b-v3",)
    assert "path" not in kwargs
    assert kwargs["sess_options"].intra_op_num_threads == 4
    assert kwargs["sess_options"].inter_op_num_threads == 1


def test_make_model_factory_does_not_import_onnx_asr_until_called(bench, monkeypatch):
    monkeypatch.setitem(sys.modules, "onnx_asr", None)

    factory = bench.make_model_factory("int8", 2)  # must not raise

    with pytest.raises(ImportError):
        factory("nemo-parakeet-tdt-0.6b-v3")


# --------------------------------------------------------------------------- #
# benchmark_config
# --------------------------------------------------------------------------- #
def test_benchmark_config_reports_every_metric_and_pads_input(bench):
    seen = []

    class FakeModel:
        def recognize(self, audio, sample_rate=None):
            seen.append((len(audio), sample_rate, audio.dtype))
            return " hello world "

    created = []
    memory = iter([_mem(100.0), _mem(400.0), _mem(420.0), _mem(450.0), _mem(410.0),
                   _mem(120.0)])
    # Start/stop pairs: load (2.0s), then timed runs (1.0, 2.0, 3.0s).
    clock = FakeClock([2.0, 0.0, 1.0, 0.0, 2.0, 0.0, 3.0])
    clips = [bench.Clip(name="en1.wav", audio=np.ones(16000, np.float32), duration_s=2.0,
                        reference="hello there world")]

    result = bench.benchmark_config(
        "nemo-parakeet-tdt-0.6b-v3", "int8", clips, runs=3, pad_ms=500, cpu_threads=4,
        model_factory=lambda ref: created.append(ref) or FakeModel(),
        include_transcripts=True, clock=clock, memory_reader=lambda: next(memory),
    )

    assert created == ["nemo-parakeet-tdt-0.6b-v3"]
    # 1 warm-up + 3 timed calls, all on the padded 16 kHz float32 input.
    assert seen == [(16000 + 8000, 16000, np.float32)] * 4
    assert result["model"] == "nemo-parakeet-tdt-0.6b-v3"
    assert result["quantization"] == "int8"
    assert result["pad_ms"] == 500
    assert result["cpu_threads"] == 4
    assert result["cold_load_s"] == pytest.approx(2.0)
    assert result["warm_latencies_s"] == pytest.approx([1.0, 2.0, 3.0])
    assert result["warm_p50_s"] == pytest.approx(2.0)
    assert result["warm_p95_s"] == pytest.approx(2.9)
    # RTF uses the ORIGINAL 2.0s duration, not the padded 2.5s.
    assert result["rtf_p50"] == pytest.approx(1.0)
    assert result["idle_ram_mb"] == 100.0
    assert result["loaded_ram_mb"] == 400.0
    assert result["peak_ram_mb"] == 450.0
    assert result["post_unload_ram_mb"] == 120.0
    assert result["wer"] == pytest.approx(1 / 3)
    assert result["clips"][0]["transcript"] == "hello world"
    assert result["clips"][0]["duration_s"] == 2.0


def test_benchmark_config_resolves_before_idle_sample_and_cold_load(bench):
    events = []
    clock_now = [0.0]

    class FakeModel:
        def recognize(self, audio, sample_rate=None):
            return "hi"

    def resolver(name):
        events.append("resolve")
        clock_now[0] += 50.0
        return {"model_ref": name, "artifact_dir": "/snap"}

    def factory(ref):
        events.append(("load", ref["artifact_dir"]))
        clock_now[0] += 1.5
        return FakeModel()

    def memory():
        events.append("memory")
        return None

    clips = [bench.Clip(name="a.wav", audio=np.zeros(16000, np.float32), duration_s=1.0)]

    result = bench.benchmark_config(
        "m", "int8", clips, runs=1, pad_ms=0, cpu_threads=0, model_factory=factory,
        model_resolver=resolver, clock=lambda: clock_now[0], memory_reader=memory,
    )

    assert events[:3] == ["resolve", "memory", ("load", "/snap")]
    assert result["cold_load_s"] == pytest.approx(1.5)
    assert "transcript" not in result["clips"][0]


def test_benchmark_config_releases_model_before_post_unload_sample(bench):
    import weakref

    refs = []

    class FakeModel:
        def recognize(self, audio, sample_rate=None):
            return ""

    def factory(ref):
        model = FakeModel()
        refs.append(weakref.ref(model))
        return model

    samples = []

    def memory():
        # Record liveness only: keeping the object here would itself pin it.
        samples.append(bool(refs) and refs[0]() is not None)
        return None

    clips = [bench.Clip("a.wav", np.zeros(10, np.float32), 0.5)]
    bench.benchmark_config("m", "int8", clips, runs=1, pad_ms=0, cpu_threads=0,
                           model_factory=factory, memory_reader=memory)

    # idle (no model yet), loaded, one timed run (alive), post-unload (collected).
    assert samples == [False, True, True, False]


def test_benchmark_config_micro_averages_wer_and_tolerates_missing_data(bench):
    outputs = iter(["wrong", "wrong",
                    "one two three four five six seven eight nine",
                    "one two three four five six seven eight nine",
                    "anything", "anything"])

    class FakeModel:
        def recognize(self, audio, sample_rate=None):
            return next(outputs)

    clips = [
        bench.Clip("c1.wav", np.zeros(16000, np.float32), 1.0, reference="right"),
        bench.Clip("c2.wav", np.zeros(16000, np.float32), 1.0,
                   reference="one two three four five six seven eight nine"),
        bench.Clip("c3.wav", np.zeros(16000, np.float32), 1.0, reference=None),
    ]

    result = bench.benchmark_config(
        "m", "int8", clips, runs=1, pad_ms=0, cpu_threads=0,
        model_factory=lambda ref: FakeModel(), memory_reader=lambda: None,
    )

    assert result["wer"] == pytest.approx(0.10)  # 1 edit / 10 words, not 0.50
    assert result["clips"][2]["wer"] is None
    assert result["idle_ram_mb"] is None and result["peak_ram_mb"] is None
    assert result["post_unload_ram_mb"] is None


def test_transcribe_normalizes_result_shapes(bench):
    class TextResult:
        text = " with timestamps "

    for value, expected in ((" plain ", "plain"), (TextResult(), "with timestamps"),
                            (None, "")):
        model = types.SimpleNamespace(recognize=lambda audio, sample_rate=None, v=value: v)
        assert bench._transcribe(model, np.zeros(4, np.float32)) == expected


# --------------------------------------------------------------------------- #
# format_table
# --------------------------------------------------------------------------- #
def test_format_table_has_the_expected_columns(bench):
    rows = [{
        "model": "nemo-parakeet-tdt-0.6b-v3", "quantization": "int8", "pad_ms": 500,
        "cpu_threads": 4, "cold_load_s": 2.5, "warm_p50_s": 0.8, "warm_p95_s": 1.1,
        "rtf_p50": 0.125, "idle_ram_mb": 100.0, "peak_ram_mb": 600.0,
        "post_unload_ram_mb": 130.0, "wer": 0.125,
    }, {
        "model": "x", "quantization": None, "pad_ms": 0, "cpu_threads": 0,
        "cold_load_s": 1.0, "warm_p50_s": 0.5, "warm_p95_s": 0.6, "rtf_p50": None,
        "idle_ram_mb": None, "peak_ram_mb": None, "post_unload_ram_mb": None, "wer": None,
    }]

    lines = bench.format_table(rows).splitlines()

    for column in ("Model", "Quant", "Pad (ms)", "Threads", "Cold Load (s)",
                   "Warm p50 (s)", "Warm p95 (s)", "RTF", "Idle MB", "Peak MB",
                   "Post-Unload MB", "WER"):
        assert column in lines[0]
    table = "\n".join(lines)
    assert "12.5%" in table and "0.125" in table and "n/a" in table and "500" in table
    assert len({len(line) for line in lines if line}) == 1  # aligned columns
    empty = bench.format_table([]).splitlines()
    assert len(empty) == 2 and "Model" in empty[0]


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def test_parser_defaults(bench):
    args = bench.build_parser().parse_args(["--clips", "x.wav"])

    assert args.clips == ["x.wav"]
    assert args.models == ["nemo-parakeet-tdt-0.6b-v3"]
    assert args.quantization == "int8"
    assert args.pad_ms == [0]
    assert args.cpu_threads == 0
    assert args.runs == 3
    assert args.refs is None
    assert args.json_out is None
    assert args.include_transcripts is False


@pytest.mark.parametrize("extra, message", [
    (["--runs", "0"], "--runs"),
    (["--pad-ms", "0", "-5"], "--pad-ms"),
    (["--cpu-threads", "-1"], "--cpu-threads"),
])
def test_main_rejects_invalid_numbers(bench, tmp_path, capsys, extra, message):
    clip = _write_wav(tmp_path / "a.wav", np.zeros(160, dtype="<i2"))

    assert bench.main(["--clips", str(clip)] + extra) == 2
    assert message in capsys.readouterr().err


def test_main_reports_malformed_empty_and_missing_wavs_cleanly(bench, tmp_path, capsys):
    bad = tmp_path / "corrupt.wav"
    bad.write_bytes(b"not a wav file at all")
    assert bench.main(["--clips", str(bad)]) == 2
    assert "error:" in capsys.readouterr().err

    empty = _write_wav(tmp_path / "empty.wav", np.array([], dtype="<i2"))
    assert bench.main(["--clips", str(empty)]) == 2
    assert "no audio samples" in capsys.readouterr().err

    assert bench.main(["--clips", str(tmp_path / "missing.wav")]) == 2
    assert "error:" in capsys.readouterr().err


def test_main_resolves_once_and_writes_a_privacy_safe_report(bench, tmp_path, monkeypatch,
                                                            capsys):
    clip = _write_wav(tmp_path / "en1.wav", np.zeros(1600, dtype="<i2"))
    (tmp_path / "model").mkdir()
    (tmp_path / "model" / "w.onnx").write_bytes(b"w")
    refs = tmp_path / "refs.json"
    refs.write_text(json.dumps({"en1.wav": "secret dictation"}), encoding="utf-8")
    out = tmp_path / "report.json"
    out_tx = tmp_path / "report-tx.json"

    seen_lengths = []

    class FakeModel:
        def recognize(self, audio, sample_rate=None):
            seen_lengths.append(len(audio))
            return "secret dictation"

    resolved = []

    def fake_resolve(name, quantization="int8"):
        resolved.append((name, quantization))
        return {"model_ref": name, "model_type": name,
                "artifact_dir": str(tmp_path / "model"),
                "repo_id": "org/repo", "revision": "rev1"}

    monkeypatch.setattr(bench, "resolve_model", fake_resolve)
    monkeypatch.setattr(bench, "make_model_factory",
                        lambda quantization, cpu_threads: (lambda ref: FakeModel()))
    monkeypatch.setattr(bench, "collect_dependencies",
                        lambda root_package="onnx-asr", **kw: [
                            {"name": "onnx-asr", "version": "9.9", "license": "MIT"}])

    code = bench.main(["--clips", str(clip), "--refs", str(refs), "--pad-ms", "0", "500",
                       "--runs", "1", "--json-out", str(out)])

    assert code == 0
    assert resolved == [("nemo-parakeet-tdt-0.6b-v3", "int8")]  # once for both pads
    assert sorted(set(seen_lengths)) == [1600, 1600 + 8000]
    captured = capsys.readouterr()
    assert "prepared nemo-parakeet-tdt-0.6b-v3" in captured.err
    assert "secret dictation" not in captured.out
    assert "secret dictation" not in captured.err
    raw = out.read_text(encoding="utf-8")
    assert "secret dictation" not in raw
    assert str(tmp_path) not in raw
    report = json.loads(raw)
    assert set(report) >= {"system", "dependencies", "artifacts", "config", "clips", "results"}
    assert report["config"]["pad_ms"] == [0, 500]
    assert report["config"]["include_transcripts"] is False
    assert [r["pad_ms"] for r in report["results"]] == [0, 500]
    assert report["clips"] == [{"name": "en1.wav", "duration_s": 0.1, "has_reference": True}]
    artifact = report["artifacts"]["nemo-parakeet-tdt-0.6b-v3"]
    assert "artifact_dir" not in artifact
    assert artifact["repo_id"] == "org/repo" and artifact["revision"] == "rev1"
    assert [f["name"] for f in artifact["files"]] == ["w.onnx"]
    assert report["dependencies"][0]["name"] == "onnx-asr"
    assert all("transcript" not in c for r in report["results"] for c in r["clips"])

    code = bench.main(["--clips", str(clip), "--runs", "1", "--include-transcripts",
                       "--json-out", str(out_tx)])
    assert code == 0
    report_tx = json.loads(out_tx.read_text(encoding="utf-8"))
    assert report_tx["results"][0]["clips"][0]["transcript"] == "secret dictation"
