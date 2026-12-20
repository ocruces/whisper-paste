# Stage 2 Research: Moonshine v2 (`moonshine-voice==0.1.6`) Evaluation

**Date:** 2026-12-20
**Branch:** `research/moonshine-v2-eval` (off `origin/main` at `0b51586`, intentionally unmerged)
**Hardware:** Intel Core i7-8550U (4c/8t, 15W, AVX2 / no VNNI), Windows 11, Python 3.11.9
**Package:** `moonshine-voice==0.1.6` (16.6 MB self-contained Windows wheel, MIT; no `onnxruntime`, `torch`, `av`, or `huggingface-hub` Python deps)
**Supported languages in `moonshine-voice 0.1.6`:** `ar`, `es`, `de`, `en`, `ja`, `ko`, `vi`, `uk`, `zh`, `tl`

## Decision: Preserve on Branch (Do Not Integrate Yet)

- The project maintainer primarily uses English (where `faster-whisper base` already wins decisively at `1.3%` WER / `0.121` RTF / `257 MB` peak, MIT) and Windows built-in dictation works well for occasional Spanish.
- Keeping `main` on `faster-whisper` alone avoids adding a second STT backend, extra manifest/verification code, and licensing complexity for a rarely used path.
- Because `whisper-paste` also targets other languages (see `README.md`), this branch preserves the full benchmark script, tests, privacy-safe JSON reports, exact artifact hashes, and integration sketch in case a lightweight non-English streaming backend is wanted later.

## Benchmark Results (i7-8550U, `--runs 3`, 1 warm-up per clip, fresh process per model)

### Spanish (`es\`, 5 clips, 90.0s)
| Engine | Disk | Cold Load | Warm p50 / p95 | RTF | Idle -> Loaded -> Peak -> Post-Unload | WER |
| --- | ---: | ---: | ---: | ---: | --- | ---: |
| `faster-whisper small beam=5 --lang es` (Step 0) | `461 MB` | `2.66s` | `5.19s / 7.07s` | `0.280` | `106 -> - -> 416 -> 113 MB` | `5.0%` |
| `faster-whisper base beam=5 --lang es` (Step 0) | `~145 MB` | `0.83s` | `1.77s / 1.93s` | `0.098` | `127 -> - -> 256 -> 139 MB` | `11.1%` |
| `faster-whisper turbo beam=5 --lang es` | `~1.5 GB` | `7.62s` | `15.61s / -` | `0.885` | `- -> - -> 1032 -> 128 MB` | `2.0%` |
| **Moonshine v2 `tiny-streaming-es`** (saved JSON) | `30.8 MB` | `0.39s` | `0.98s / 1.18s` | **`0.053`** | `43 -> 109 -> 235 -> 94 MB` | `6.0%` |
| **Moonshine v2 `small-streaming-es`** (saved JSON) | `116.2 MB` | `1.10s` | `2.83s / 3.47s` | **`0.159`** | `43 -> 214 -> 415 -> 94 MB` | **`5.0%`** |
| Moonshine `base-es` (legacy non-stream) | `61.8 MB` | - | `TIMEOUT >120s` | - | - | - |

### English (`en\`, 5 clips, 57.1s)
| Engine | Disk | Cold Load | Warm p50 / p95 | RTF | Idle -> Loaded -> Peak -> Post-Unload | WER |
| --- | ---: | ---: | ---: | ---: | --- | ---: |
| `faster-whisper small beam=5 --lang en` (Step 0) | `461 MB` | `2.14s` | `4.14s / 6.07s` | `0.374` | `105 -> - -> 415 -> 110 MB` | `1.3%` |
| **`faster-whisper base beam=5 --lang en`** (Step 0) | `~145 MB` | `0.69s` | `1.34s / 1.76s` | `0.121` | `127 -> - -> 257 -> 139 MB` | **`1.3%`** |
| Moonshine v2 `tiny-streaming-en` (saved JSON) | `43.3 MB` | `0.29s` | `0.93s / 1.52s` | `0.072` | `42 -> 120 -> 249 -> 83 MB` | `6.4%` |
| Moonshine v2 `small-streaming-en` (saved JSON) | `135.9 MB` | `0.65s` | `1.81s / 3.99s` | `0.166` | `41 -> 231 -> 464 -> 84 MB` | `7.6%` |
| Moonshine `base-en` (legacy non-stream) | `134.5 MB` | `1.30s` | `1.22s / 2.67s` | `0.110` | `31 -> 215 -> 280 -> 86 MB` | `6.4%` |

### Short Dictation Clips (`short\`, `<4s`: `en_01.wav` + 6 local SAPI TTS clips)
| Engine | Cold Load | Warm p50 / p95 | RTF | Idle -> Loaded -> Peak -> Post-Unload | WER |
| --- | ---: | ---: | ---: | --- | ---: |
| Moonshine v2 `tiny-streaming-en` (4 EN clips) | `0.51s` | `0.14s / 0.28s` | `0.066` | `28 -> 114 -> 153 -> 68 MB` | `0.0%` |
| Moonshine v2 `tiny-streaming-es` (3 ES clips) | `0.53s` | `0.14s / 0.16s` | `0.063` | `28 -> 100 -> 124 -> 68 MB` | `0.0%` |
| Moonshine v2 `small-streaming-es` (3 ES clips) | `1.10s` | `0.27s / 0.32s` | `0.127` | `28 -> 205 -> 248 -> 68 MB` | `0.0%` |

*(Initial standalone probe measured `es TINY_STREAMING` RTF `0.074` / `6.0%` WER and `es SMALL_STREAMING` RTF `0.149` / `5.0%` WER; the saved JSON reports come from `scripts/benchmark_moonshine.py`. Peak MB is sampled working set via Win32 `K32GetProcessMemoryInfo`. Note: 6 of 7 short clips are synthetic SAPI TTS.)*

## Licensing Notes

- `whisper-paste` itself stays **MIT** regardless: neither MIT nor the Moonshine Community License is copyleft/viral.
- `moonshine-voice==0.1.6` Python package metadata declares **`License: MIT`**.
- **Important discrepancy to verify before bundling any non-English weights:** `moonshine_voice/download.py:560` unconditionally prints:
  > `Using a model released under the non-commercial Moonshine Community License. See https://www.moonshine.ai/license for details.`
  for **every** `wanted_language != "en"` (including `tiny-streaming-es` and `small-streaming-es`).
- Conversely, the `moonshine-ai/moonshine` GitHub documentation states that the Community License (free for researchers, devs, and businesses under $1M annual revenue; commercial registration required) applies only to legacy **non-streaming** non-English models (`base-es`, etc.), while streaming models are MIT. Verify the exact checkpoint license before redistributing weights in a public MIT release.

## Opt-In Integration Sketch (If Revisited Later)

1. Keep `backend = faster-whisper` as the default (100% MIT, auto-detect EN+ES).
2. Add explicit opt-in `--backend moonshine` / `backend = moonshine` in `whisper-paste.ini`, with **no silent fallback**.
3. **Fail closed** if `--lang` is omitted/auto when `--backend moonshine` is selected (Moonshine models are per-language).
4. Expose as optional extra `pip install -e ".[moonshine]"` so default installs and the portable ZIP stay unaffected.
5. Add SHA-256 verification for downloaded `.ort`/`.bin`/`.json` files (matching `whisper_paste/model_cache.py`), because `moonshine_voice.get_model_for_language()` does not verify hashes against a local manifest.

## Reproducing These Benchmarks

```powershell
# 1. Create isolated eval venv (leaves .venv untouched)
py -3.11 -m venv build\moonshine-eval-venv
build\moonshine-eval-venv\Scripts\python.exe -m pip install --upgrade pip moonshine-voice

# 2. Run one arch per invocation for clean fresh-process RAM baselines
build\moonshine-eval-venv\Scripts\python.exe scripts\benchmark_moonshine.py `
  --lang es --arches tiny_streaming `
  --clips "$env:TEMP\whisper-paste-bench\es" `
  --refs "$env:TEMP\whisper-paste-bench\es\refs.json" --runs 3 `
  --json-out "$env:TEMP\whisper-paste-bench\moonshine-es-tiny-streaming.json"

# 3. Run unit tests in .venv (does NOT require moonshine-voice)
.venv\Scripts\python.exe -m pytest tests\test_benchmark_moonshine.py tests\test_packaging.py -q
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

Privacy-safe JSON reports (no transcripts, no usernames, no `model_dir` paths):
- `docs/research/moonshine-v2-reports/moonshine-es-tiny-streaming.json` (includes dependency tree)
- `docs/research/moonshine-v2-reports/moonshine-es-small-streaming.json`
- `docs/research/moonshine-v2-reports/moonshine-en-tiny-streaming.json`
- `docs/research/moonshine-v2-reports/moonshine-en-small-streaming.json`

## Artifact SHA-256 Inventory (Captured 2026-12-20)


### `tiny-streaming-en/quantized_26_11_02` (43.3 MB)
URL: `https://download.moonshine.ai/model/tiny-streaming-en/quantized_26_11_02`

| File | Bytes | SHA-256 |
| --- | ---: | --- |
| `adapter.ort` | `1,319,616` | `c5f9f7cc98c27a965d8e200816f7e5c07b892712bb30cf07444bbde4ffd38199` |
| `cross_kv.ort` | `1,287,504` | `5f68900da4ea20f40fbe67bbec36399f0d47faedbd7198b29abd9dc5f472ef9f` |
| `decoder_kv.ort` | `32,748,720` | `6564f2c9a19de44195a53e336e07d05108f14babab57105d623bb68b79572d75` |
| `encoder.ort` | `7,675,392` | `617e403b2aae48f2474e0b148bf835deb9510bc8692efeabfe27203959a3256e` |
| `frontend.model.ort` | `23,392` | `5662679f0e5758646d8eade3bc4b5d9ebda875feb6e696c0cc5f1a08fea2219e` |
| `frontend.weights.ort` | `2,093,416` | `55c91d7efab9f7506d7d753131cba72145ff016be3447319fe414a31e13f25b4` |
| `streaming_config.json` | `509` | `74fe5ddebd63b17caf59e8a3b18c17547ff7bce1642050edbb1c3962674f8950` |
| `tokenizer.bin` | `249,974` | `6884b35fd6377d4c4d32336a0bc152f36b64d1e45b6503683cdc238250a8472d` |

### `small-streaming-en/quantized_26_11_02` (135.9 MB)
URL: `https://download.moonshine.ai/model/small-streaming-en/quantized_26_11_02`

| File | Bytes | SHA-256 |
| --- | ---: | --- |
| `adapter.ort` | `2,870,320` | `100d4806a3ba19b739fa9ae5c952e4d5267983090eea4a085e08d3e0bfd6875b` |
| `cross_kv.ort` | `5,356,496` | `aa0ed033b7065ef744c36dce00228c708b43f2f2410e8ec782a960105c8595f7` |
| `decoder_kv.ort` | `82,043,616` | `e4fae3869851b861177b5e1619c77ec9262365b2747ec322298d11753e88b38d` |
| `encoder.ort` | `44,148,536` | `f61486dc7b017cee99196366dcc977a173f45f2f387b0b7977695d0f0565d234` |
| `frontend.model.ort` | `26,992` | `4a8d5ef7e99a5e3011dbf09ffac4176056587f2aec20f885d606b9f55fbed408` |
| `frontend.weights.ort` | `7,769,416` | `5379f3dfebe849c6cbacf84f0aa7441956f9572efe1720d44aa267e7dff93056` |
| `streaming_config.json` | `512` | `26f02b6afb22d60871a5efd85c3d38e569cc0ddb6c5eb6e93d3260152ae8a47a` |
| `tokenizer.bin` | `249,974` | `6884b35fd6377d4c4d32336a0bc152f36b64d1e45b6503683cdc238250a8472d` |

### `base-en/quantized/base-en` (134.5 MB)
URL: `https://download.moonshine.ai/model/base-en/quantized/base-en`

| File | Bytes | SHA-256 |
| --- | ---: | --- |
| `decoder_model_merged.ort` | `109,424,400` | `d9d7b333af34bc552580576ddcf248a1c6c839e0d3b43b09afb9376ed009899d` |
| `encoder_model.ort` | `31,326,816` | `7c66495948d0d08ec1af454cd4b5514862ae6511e94712a60e6d83eaec8dc8cf` |
| `tokenizer.bin` | `249,974` | `6884b35fd6377d4c4d32336a0bc152f36b64d1e45b6503683cdc238250a8472d` |

### `tiny-streaming-es/quantized_26_08_24` (30.8 MB)
URL: `https://download.moonshine.ai/model/tiny-streaming-es/quantized_26_08_24`

| File | Bytes | SHA-256 |
| --- | ---: | --- |
| `adapter.ort` | `1,318,472` | `2efd97cd2ee7d89578dd1d429a849be9fe37ac81dd9c4e1d31c8a2e7f85d43e6` |
| `cross_kv.ort` | `1,288,120` | `9e268b1b3bb0f9ff79bca6e76055d41298de0a5ba52505ee04907a2642efa3ae` |
| `decoder_kv.ort` | `19,717,336` | `7adf56b982df98e385d71823b9a40cf9296ae3a746efcf03f3d7bb4604032db0` |
| `encoder.ort` | `7,772,792` | `ec9eb43a01fbfe242a2c6a86050cffe4a31050e1c9f084e98560d6c100004505` |
| `frontend.model.ort` | `23,176` | `9d19434b861de0c1d2aff52556911ae565cf3212ebe6d7f797c76c5c5066c2fc` |
| `frontend.weights.ort` | `2,093,280` | `5e4d5471cd5d984d4b94a603d861539ebf1dc72de11b0cf13f38316725d5ce48` |
| `streaming_config.json` | `509` | `d31afd7c2dd5ee9ae3fa232312c5b42cb3e4fe1c6e9c53d885f2bea63023790a` |
| `tokenizer.bin` | `102,888` | `5fbb7d4314dcb18e03c5f975609e4a4cd572b22b01d2b2accb1b3e6830696f36` |

### `small-streaming-es/quantized_26_08_24` (116.2 MB)
URL: `https://download.moonshine.ai/model/small-streaming-es/quantized_26_08_24`

| File | Bytes | SHA-256 |
| --- | ---: | --- |
| `adapter.ort` | `2,869,296` | `04b54114c8aab534222922640f7ca0882948ff9f6ed76777f6e184e55a8e8b15` |
| `cross_kv.ort` | `5,358,752` | `4bfd0a641d72ccdae22751f86bbb2e25ff70c1fba4f81213f2415a1accff9618` |
| `decoder_kv.ort` | `61,314,512` | `5b77c3d6baf801ef925a5bc54d7eb3db0c35ebbb86f8eaf5390d7f5bb42fef37` |
| `encoder.ort` | `44,358,376` | `a9b8d6d5d9348d0e319cceffdb0196ef622df8e4e9f3fb4797dcd8dfafd50857` |
| `frontend.model.ort` | `26,776` | `69c76287f49db365aa278d4908ec450e69ca1b4bfb7e836159d963d623ee0c13` |
| `frontend.weights.ort` | `7,769,280` | `2f5a0eb5f3004c9447810d74274a352746319a32144e31d95ef410f425b84dda` |
| `streaming_config.json` | `512` | `12d16c7f5ea6734d197b79baf47914ea7e996d6fca8d303a19aca10d0617cecc` |
| `tokenizer.bin` | `102,888` | `5fbb7d4314dcb18e03c5f975609e4a4cd572b22b01d2b2accb1b3e6830696f36` |

### `base-es/quantized/base-es` (61.8 MB)
URL: `https://download.moonshine.ai/model/base-es/quantized/base-es`

| File | Bytes | SHA-256 |
| --- | ---: | --- |
| `decoder_model_merged.ort` | `43,612,200` | `8e6513ad66a3a71ca86824746a09051eeb60468940eaf8201ce758e8919e2b5d` |
| `encoder_model.ort` | `20,964,320` | `331aafa2fc7f7e55ba28376eef08eaf919ae105bb719cd64ba6875505dca72b3` |
| `tokenizer.bin` | `241,639` | `04670d78994d030185c3dd843c60591788fed0a56cc6750747bd326825f13ca9` |
