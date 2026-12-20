# Stage 1 — Phase 1A Results: Parakeet TDT 0.6B v3 INT8 (`onnx-asr`)

**Date:** 2026-12-20
**Branch:** `feat/stage1-parakeet-eval` (off `origin/main` at `0b51586`, intentionally unmerged)
**Hardware:** Intel Core i7-8550U (4c/8t, 15W, AVX2, **no AVX-512 VNNI / AVX-VNNI**), Windows 11, Python 3.11.9
**Stack:** `onnx-asr==0.13.0`, `onnxruntime==1.32.0` (plus cross-check on `onnxruntime==1.28.0`), `huggingface-hub==2.8.0`, `numpy==2.4.6`

## Verdict: **NO-GO**

Do **not** integrate `istupakov/parakeet-tdt-0.6b-v3-onnx` INT8 on this hardware class:
1. **Catastrophic accuracy collapse:** `83.4%` EN WER and `100.0%` ES WER (`92.7%` combined), failing both gates (`<= 1.3%` EN, `<= 5.0%` ES).
2. **Excessive RAM footprint:** `1165-1270 MB` peak sampled working set (`2.8x-3.0x` `faster-whisper small`). Even with `enable_cpu_mem_arena=False` and `enable_mem_pattern=False`, merely loading the 0.6B encoder consumes **`770 MB` RAM** (`loaded=770 MB`, `os_peak=961 MB`, `post=84 MB`).
3. **Speed & unload reclaim passed:** RTF `0.125` combined (`0.117` EN, `0.106` ES) and working set drops cleanly back to `96-100 MB` after `del model; gc.collect()`.

## Side-by-Side Comparison (`--runs 3`, 1 warm-up per clip)

### Combined EN+ES (10 clips, 147.2s, auto-detect / no `--lang`)
| Engine | Cold Load | Warm p50 / p95 | RTF | Idle -> Peak -> Post-Unload | WER |
| --- | ---: | ---: | ---: | --- | ---: |
| `faster-whisper small beam=5` (Step 0) | `2.14s` | `7.74s / 8.79s` | `0.462` | `108 -> 420 -> 113 MB` | `3.4%` |
| `faster-whisper base beam=5` (Step 0) | `0.81s` | `2.72s / 2.95s` | `0.162` | `128 -> 261 -> 144 MB` | `6.7%` |
| Parakeet TDT 0.6B v3 INT8 (`pad=0ms`) | `2.57s` | `2.06s / 2.92s` | `0.125` | `64 -> 1270 -> 100 MB` | `92.7%` |

### EN Only (5 clips, 57.1s)
| Engine | Cold Load | Warm p50 / p95 | RTF | Idle -> Peak -> Post-Unload | WER |
| --- | ---: | ---: | ---: | --- | ---: |
| `faster-whisper small beam=5 --lang en` | `2.14s` | `4.14s / 6.07s` | `0.374` | `105 -> 415 -> 110 MB` | `1.3%` |
| `faster-whisper base beam=5 --lang en` | `0.69s` | `1.34s / 1.76s` | `0.121` | `127 -> 257 -> 139 MB` | `1.3%` |
| Parakeet TDT 0.6B v3 INT8 (`pad=0ms`) | `2.62s` | `1.33s / 2.78s` | `0.117` | `58 -> 1246 -> 96 MB` | `83.4%` |

### ES Only (5 clips, 90.0s)
| Engine | Cold Load | Warm p50 / p95 | RTF | Idle -> Peak -> Post-Unload | WER |
| --- | ---: | ---: | ---: | --- | ---: |
| `faster-whisper small beam=5 --lang es` | `2.66s` | `5.19s / 7.07s` | `0.280` | `106 -> 416 -> 113 MB` | `5.0%` |
| `faster-whisper base beam=5 --lang es` | `0.83s` | `1.77s / 1.93s` | `0.098` | `127 -> 256 -> 139 MB` | `11.1%` |
| `faster-whisper turbo beam=5 --lang es` | `7.62s` | `15.61s / -` | `0.885` | `- -> 1032 -> 128 MB` | `2.0%` |
| Parakeet TDT 0.6B v3 INT8 (`pad=0ms`) | `2.83s` | `1.90s / 2.04s` | `0.106` | `60 -> 1165 -> 97 MB` | `100.0%` |

### Short `<4s` EN+ES (7 clips: `en_01.wav` + 6 local SAPI TTS clips, 16.1s)
| Config | Cold Load | Warm p50 / p95 | RTF | Idle -> Peak -> Post-Unload | WER |
| --- | ---: | ---: | ---: | --- | ---: |
| Parakeet INT8 `pad=0ms` | `2.51s` | `0.29s / 0.44s` | `0.134` | `55 -> 863 -> 90 MB` | `100.0%` |
| Parakeet INT8 `pad=500ms` (same-process reload) | `1.99s` | `0.32s / 0.45s` | `0.149` | `90 -> 877 -> 91 MB` | `100.0%` |

### Memory Arena Check (`es_05.wav`, single clip)
- `enable_cpu_mem_arena=True, enable_mem_pattern=True`: `idle=51 MB`, `loaded=763 MB`, `after_es05=960 MB`, `os_peak=961 MB`, `post=84 MB`
- `enable_cpu_mem_arena=False, enable_mem_pattern=False`: `idle=84 MB`, `loaded=770 MB`, `after_es05=770 MB`, `os_peak=961 MB`, `post=84 MB`

*(Peak MB is sampled working set via Win32 `K32GetProcessMemoryInfo`, matching Step 0.)*

## Root-Cause Diagnosis

Ruled out directly on hardware:
- **Download corruption:** SHA-256 digests match Hugging Face LFS byte-for-byte.
- **Audio/adapter mismatch:** `recognize(audio, sample_rate=16000)` and `recognize(wav_path)` give identical output; `nemo128.onnx` features are clean (`mean=-3.6e-8, std=0.997, nan=False`).
- **Graph optimization / thread contention:** `ORT_DISABLE_ALL`, `threads=1`, `threads=4`, and default threads all produce the exact same broken output.
- **`onnxruntime 1.32.0` regression:** `onnxruntime==1.28.0` (the version pinned in `requirements-build.txt`) produces the same collapse (`en_01.wav` -> garbled, `es_01.wav` -> `""`, SAPI TTS -> garbled).
- **Short-clip audio quality:** clean SAPI TTS phrases fail identically at `pad=0ms` and `pad=500ms`.

CPU & ONNX evidence:
- `lscpu` confirms `Intel(R) Core(TM) i7-8550U` has `avx2` and **no `avx512_vnni` / `avx_vnni`**.
- `encoder-model.int8.onnx` metadata is `{'onnx.infer': 'onnxruntime.quant'}` with ~146 `DynamicQuantizeLinear`, ~217 `MatMulInteger`, ~292 `QuantizeLinear`, ~48 `DequantizeLinear`, and 0 `ConvInteger`/`QLinearMatMul` ops.
- Likely cause (supported by `zelenye/parakeet-tdt-0.6b-v3-cpu-int8`'s README, which notes per-tensor vs per-channel MatMul quantization; FP32 export was not downloaded to isolate): dynamic U8S8 `MatMulInteger` saturation under AVX2 `VPMADDUBSW` on non-VNNI CPUs.

Why community AVX2-safe Parakeet exports were not downloaded:
- `zelenye/parakeet-tdt-0.6b-v3-cpu-int8`: `encoder-model.q8pc.onnx` is `840.7 MB` alone.
- `gvij/parakeet-tdt-0.6b-v3-onnx-static-qdq-pc`: `624.8 MB` encoder + `17.4 MB` decoder = `642.2 MB`.
- Both remain 0.6B FastConformers and would still exceed the `faster-whisper small` (`420 MB`) RAM budget.

## Pinned Model Artifacts & Dependency Tree

- **Repo:** `istupakov/parakeet-tdt-0.6b-v3-onnx`
- **Commit SHA:** `2b137ccbd5ba5421c1e1391a227af0ab94a9beb5`
- **License (model card README):** `cc-by-4.0` (base model `nvidia/parakeet-tdt-0.6b-v3`)
- **Total size:** `660,165,693 bytes` (`629.58 MB`)

| File | Bytes | SHA-256 |
| --- | ---: | --- |
| `README.md` | `2,582` | `590aa6bb6b47008675f87aaf4a465228a88915cb77ba23c990f526404a2b7730` |
| `config.json` | `221` | `eaab520009b972fb278a2ecdadb80661031aac7d14cda8b23b6a89eefe1ddd1c` |
| `decoder_joint-model.int8.onnx` | `23,543,873` | `d72f8bc415771d70a03ce0bc5cb4d585ea1affb38d6c8177b44552915e5863b6` |
| `encoder-model.int8.onnx` | `636,386,400` | `e8d4ad9e39f32d3fa75d7b688bd125fb9e4e471f84ef633254d8407982c80642` |
| `nemo128.onnx` | `138,778` | `52a876971ab68a567d3654ae5790234601146ca2808381204e00fdc5b99a3c07` |
| `vocab.txt` | `93,939` | `d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d` |

Privacy-safe JSON reports (no transcripts, no usernames, no absolute paths):
- `docs/research/parakeet-phase1a-reports/parakeet-auto.json` (also contains the full 21-package dependency tree with licenses)
- `docs/research/parakeet-phase1a-reports/parakeet-en.json`
- `docs/research/parakeet-phase1a-reports/parakeet-es.json`

## Reproducing These Benchmarks

```powershell
# 1. Create isolated eval venv (leaves .venv untouched)
py -3.11 -m venv build\parakeet-eval-venv
build\parakeet-eval-venv\Scripts\python.exe -m pip install --upgrade pip "onnx-asr[cpu,hub]"

# 2. Run combined EN+ES, EN, and ES (clips under %TEMP%\whisper-paste-bench\)
build\parakeet-eval-venv\Scripts\python.exe scripts\benchmark_parakeet.py `
  --clips "$env:TEMP\whisper-paste-bench\en" "$env:TEMP\whisper-paste-bench\es" `
  --refs "$env:TEMP\whisper-paste-bench\refs.json" --runs 3 `
  --json-out "$env:TEMP\whisper-paste-bench\parakeet-auto.json"

build\parakeet-eval-venv\Scripts\python.exe scripts\benchmark_parakeet.py `
  --clips "$env:TEMP\whisper-paste-bench\en" `
  --refs "$env:TEMP\whisper-paste-bench\en\refs.json" --runs 3 `
  --json-out "$env:TEMP\whisper-paste-bench\parakeet-en.json"

build\parakeet-eval-venv\Scripts\python.exe scripts\benchmark_parakeet.py `
  --clips "$env:TEMP\whisper-paste-bench\es" `
  --refs "$env:TEMP\whisper-paste-bench\es\refs.json" --runs 3 `
  --json-out "$env:TEMP\whisper-paste-bench\parakeet-es.json"

# 3. Run unit tests in .venv (does NOT require onnx-asr)
.venv\Scripts\python.exe -m pytest -q
```

### Regenerating Synthetic `<4s` Short Clips (Windows PowerShell)

```powershell
Add-Type -AssemblyName System.Speech
$outDir = "$env:TEMP\whisper-paste-bench\short"
New-Item -ItemType Directory -Force -Path $outDir | Out-Null
Copy-Item "$env:TEMP\whisper-paste-bench\en\en_01.wav" (Join-Path $outDir "short_en_real_01.wav") -Force
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$items = @(
  @{ file = "short_en_tts_01.wav"; voice = "Microsoft Zira Desktop"; text = "Open settings." },
  @{ file = "short_en_tts_02.wav"; voice = "Microsoft Zira Desktop"; text = "Send that message now." },
  @{ file = "short_en_tts_03.wav"; voice = "Microsoft Zira Desktop"; text = "Check the build log please." },
  @{ file = "short_es_tts_01.wav"; voice = "Microsoft Helena Desktop"; text = "Abre la configuración." },
  @{ file = "short_es_tts_02.wav"; voice = "Microsoft Helena Desktop"; text = "Manda ese mensaje ahora." },
  @{ file = "short_es_tts_03.wav"; voice = "Microsoft Helena Desktop"; text = "Revisa el registro por favor." }
)
$refs = [ordered]@{ "short_en_real_01.wav" = "CONCORD RETURNED TO ITS PLACE AMIDST THE TENTS" }
foreach ($it in $items) {
  $synth.SelectVoice($it.voice)
  $path = Join-Path $outDir $it.file
  $synth.SetOutputToWaveFile($path, $fmt)
  $synth.Speak($it.text)
  $synth.SetOutputToNull()
  $refs[$it.file] = $it.text
}
$synth.Dispose()
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText((Join-Path $outDir "refs.json"), ($refs | ConvertTo-Json), $utf8NoBom)
```
