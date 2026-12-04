# LiveVoice

Real-time voice conversion for Windows. You speak into your microphone and LiveVoice outputs the same words in a
different voice, about **0.3 s** later. The converted voice can be sent to any app (Zoom, Teams, Discord, OBS, a
DAW) through a virtual microphone.

- **Model:** [MeanVC2](https://github.com/ASLP-lab/MeanVC2) (Apache-2.0). It's zero-shot, so a new voice needs
  only a 15–60 s sample and no training.
- **Runs locally** on an NVIDIA GPU, or on the CPU (slower). No audio leaves the machine.
- **Consent records:** every voice stores who owns it, what it may be used for, and how consent was given. With
  the recommended method, the owner's spoken consent statement is part of the voice sample itself.
- English speech.

## Install

Requirements: Windows 10/11, Python 3.11 or 3.12 ([python.org](https://www.python.org/downloads/)), about 6 GB
of free disk space, an NVIDIA GPU with 4 GB or more (recommended), and
[VB-CABLE](https://vb-audio.com/Cable/) if you want to use the converted voice as a microphone in other apps.

```bat
cd livevoice
setup.bat          :: NVIDIA GPU
setup.bat --cpu    :: no NVIDIA GPU
```

Setup creates `.venv`, installs PyTorch 2.5.1 (CUDA 12.1) and the dependencies, and downloads the model files
(about 2 GB, one time) into `models/`. Every file is pinned to an exact upstream revision and checked against
its SHA-256:

| File | Source | Purpose |
|---|---|---|
| `fastu2pp_80ms.pt`, `fastu2pp_160ms.pt` | Hugging Face `ASLP-lab/MeanVC2` | streaming speech-content encoder |
| `meanvc2_40ms_40ms.safetensors`, `meanvc2_120ms_40ms.safetensors` | same | voice-conversion model (low-latency / quality) |
| `vocos.pt` | same | vocoder |
| `wavlm_large_finetune.pth` | Microsoft UniSpeech checkpoint, via a Hugging Face copy | speaker encoder, used only when adding a voice |

The speaker checkpoint officially lives on Google Drive, which often refuses downloads because of quota. Setup
uses a Hugging Face copy instead. Three independent copies of the file have the same SHA-256, and Google Drive is
the fallback. If both fail, `download_models.py` prints a link you can open in a browser. Save the file as
`models\wavlm_large_finetune.pth`.

## Run

```bat
run.bat                    :: opens the LiveVoice window
run.bat --device cpu       :: run the model on the CPU
run.bat --list-devices     :: print audio devices
run.bat --port 8771        :: if 8770 is taken
run.bat --open browser     :: open in a normal browser tab instead of an app window
```

The UI is served on `http://127.0.0.1:8770` and only accepts requests from this machine.

## Using it

1. **Add a voice** (left panel → *+ Add*). Enter the voice name, the owner and the purpose, then choose how consent
   was given:
   - **Owner records consent now** (recommended): the owner reads a short consent statement and a passage on
     screen (about 45 s). That recording becomes both the voice sample and the consent evidence.
   - **Owner gave permission:** upload their sample and confirm that you hold their written or recorded permission.
     There's a field to note where it is kept.
   - **My own voice**, or **Synthetic / licensed voice**.

   LiveVoice checks the sample (speech length, background noise, clipping) and warns you when it's poor. Clean
   speech in a quiet room, 15–60 s long, gives the best match.
2. **Routing** (right panel): set *Input* to your microphone and *Output* to **CABLE Input (VB-Audio Virtual
   Cable)**. In Zoom, Teams or similar, select **CABLE Output** as the microphone. To hear yourself, set *Monitor* to
   your headphones.
3. Press **Start**. Use **Bypass** to send your real voice (instant A/B comparison) and **Mute** to send silence.
   **Record output** saves the converted audio to `recordings/`.
4. **Convert a file** (left panel) turns a recording into the selected voice offline. It's useful for checking a
   voice before going live.

### Settings

| Setting | What it does |
|---|---|
| Model: Low latency / Quality | 40 ms or 120 ms model chunks. Use Low latency for live calls. Quality matches the voice more closely (see below) but adds about 0.2 s of delay; on a CPU-only machine it's the only mode that runs in real time. |
| Refinement steps 1–3 | Flow-matching steps per chunk. 1 is the default: 2 and 3 measured the same quality and cost more compute. |
| Noise gate | Mic levels below the threshold count as silence, so fans or typing aren't converted. |
| Safety buffer | Output jitter buffer. Raise it if the *dropouts* counter climbs; lower it for less delay. |
| Input / output / monitor gain | Level trims. Output is hard-limited at 0 dBFS. |

### Reading the live panel

- **Latency** = audio devices + model look-ahead + safety buffer. The model part is measured sample by sample,
  and the device part is what Windows reports for the streams.
- **Compute load** is the conversion time as a share of real time. Above about 85% you'll get dropouts: set
  Refinement steps to 1, switch to Quality mode (on a CPU), or close other GPU apps.
- **Dropouts:** the safety buffer adapts. Each dropout adds 10 ms of cushion (up to +120 ms), and it shrinks
  back after 15 s without one. A few at the very start are normal.
- **Drift trimmed:** input and output devices run on slightly different clocks. LiveVoice drops the excess
  during pauses so latency doesn't build up.
- **Lower latency on NVIDIA:** between the short bursts of work, the GPU drops to its idle clock. In *NVIDIA
  Control Panel → Manage 3D settings → Program settings*, add the `python.exe` from `livevoice\.venv\Scripts`
  and set *Power management mode* to *Prefer maximum performance*.

## Measured performance

Measured on an RTX 4060 and Core i7-10700 (Windows 11, WASAPI), with live audio through VB-CABLE. Accuracy and
similarity are scored by tools independent of LiveVoice: Whisper large-v3 for word error rate, and the WeSpeaker
ResNet34 speaker model for similarity.

| | Low latency (GPU) | Quality (GPU) | Quality (CPU only) |
|---|---|---|---|
| End-to-end latency | ~0.3–0.35 s | ~0.5 s | ~0.5 s |
| Compute load | ~30–45% | ~20–35% | ~35–40% |
| Word error rate after conversion | 0% | 0% | 0% |
| Similarity to target voice (same speaker ≈ 0.98, other speaker ≈ 0.5) | 0.81–0.84 | 0.85–0.93 | 0.93 |

Low latency mode on a CPU needs about 90% of an 8-core CPU, so it isn't recommended there.

The latency breaks down like this, for Low latency mode: about 0.2 s is the model itself (an 80 ms
speech-recognition chunk, 45 ms of recognition look-ahead, 40 ms of conversion look-ahead and the vocoder overlap),
plus compute time, the safety buffer (about 40–60 ms) and Windows audio (about 45 ms).

## How it works

```
mic (48 kHz) ─► resample 16 kHz ─► noise gate ─► fbank 25/10 ms ─► Fast-U2++ streaming ASR (content, 40 ms)
   ─► ×4 to 10 ms ─► DiT flow matching (chunk + 40 ms look-ahead, KV cache, target-voice timbre memory)
   ─► mel ─► Vocos ─► 16 kHz ─► resample ─► jitter buffer ─► CABLE Input / headphones
```

The target voice enters only as a 256-dimensional embedding computed once from the sample (WavLM-Large +
ECAPA-TDNN). `voices/<id>/` holds `profile.json` (owner and consent record), `reference.wav` and `embedding.npy`.

Changes relative to the upstream MeanVC2 runtime (`meanvc.py`):

- Audio is processed in whatever size the ASR can consume (80 ms or 160 ms quanta). Upstream always waited for
  160 ms, which made the 40 ms model as slow as the 120 ms one.
- The rotary position offset is constant. The attention is identical, because RoPE is relative and the cache
  stores un-rotated keys. This removes upstream's cache reset every 40 s, which caused an audible glitch, and it
  makes all tensor shapes static.
- With static shapes, the DiT step and the vocoder run as **CUDA graphs**. The vocoder's iSTFT is re-expressed
  without its GPU→CPU sync check, and the result matches the original to within 2×10⁻⁷. One DiT step went from
  about 30 ms to 2.4 ms.
- Model weights and per-stream state are separate objects, so live conversion and file conversion can run at the
  same time. A file conversion briefly shares the GPU, so the live stream may drop out while one runs.
- Output is sample-aligned with input, which is what the latency meter relies on. It is also **bit-identical
  however the input is chunked**, because the filterbank is computed in fixed groups that match the ASR's
  window. Audio-device block sizes therefore can't change the result, and live and file conversion agree
  exactly.

## Files

```
app.py              web server + CLI
engine.py           live engine: devices, conversion thread, stats, voice enrollment
meanvc.py           streaming MeanVC2 (Models / Stream / SpeakerEncoder)
audio.py            devices, jitter buffer, noise gate, audio decoding
voices.py           voice library + consent records + sample checks
meanvc2/            vendored MeanVC2 model code (Apache-2.0) - see meanvc2/NOTICE.md
static/index.html   UI
download_models.py  model download (pinned Hugging Face revision, size-checked)
tests/selftest.py   correctness + speed test
```

Self-test (any speech file plus a voice sample):

```bat
.venv\Scripts\python.exe tests\selftest.py --source speech.wav --target sample.wav --out test_out
```

## Responsible use

LiveVoice copies a real person's voice, so:

- **Use only voices whose owner agreed** to this specific use, and keep the record. LiveVoice stores one with every
  voice. Several US states (for example Tennessee's ELVIS Act) already restrict unauthorised voice replicas, and
  the federal NO FAKES Act is in Congress.
- **Tell listeners** when they're hearing a converted voice. In the EU, the AI Act's transparency duties (Article
  50) have applied since 2 August 2026, and machine-readable marking of synthetic audio is due by 2 December 2026.
  A product sold in the EU should add an audio watermark (for example Meta's AudioSeal) to the output path in
  `engine.py`.
- **Don't use it to deceive** anyone about who is speaking, including in calls, interviews, identity checks or
  account sign-ups. That's fraud in most places, and the MeanVC2 authors prohibit it.

## Licenses

LiveVoice code: as agreed with the client. MeanVC2 code and weights: Apache-2.0. WavLM and the UniSpeech
speaker-verification weights: MIT. See `meanvc2/NOTICE.md`.
