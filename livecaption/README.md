# LiveCaption

Fast, accurate **live captions with speaker recognition**, running 100% locally on your GPU.

- **Whisper large-v3-turbo** (faster-whisper / CTranslate2, CUDA float16). Words appear while people are still talking, and the polished line lands about 0.3 s after they pause.
- **Who said what.** Every line is labelled *Speaker 1, Speaker 2…* automatically. Click a name to rename it (e.g. "Priya"); that voice is then **recognised by name in future sessions**.
- **Captions anything.** Use your microphone, or **what the PC is playing** (Zoom/Teams/Meet, YouTube, games, a RemoteShare session) via WASAPI loopback.
- **Always-on-top caption window** (Chrome/Edge), an OBS overlay URL, and export to TXT / SRT / JSON.
- **99 languages**, auto-detected, plus vocabulary hints for names and jargon.

Measured on an RTX 4060: ~280 ms to decode a 5 s sentence (≈15× faster than real time), ~2.2 GB VRAM.

## Install & run (Windows)

```bat
cd livecaption
run.bat
```

The first run creates `.venv`, installs dependencies, and downloads the models: Whisper (~1.6 GB, one time) and the speaker model (26 MB). The UI then opens in a clean app window.

```bat
run.bat --source mic              :: caption your default microphone
run.bat --source "headset"        :: any device by (part of) its name
run.bat --language en             :: skip auto-detect
run.bat --hints "Priya, Kubernetes, OKRs"
run.bat --list-sources            :: show every capturable device
run.bat --console                 :: captions in the terminal, no UI
```

The default source is **system audio** (what your speakers are playing). Switch sources live from the dropdown in the UI.

## Using it

| | |
|---|---|
| **Rename a speaker** | Click their name in the sidebar and type. Their voiceprint is saved, so next time they show up by name. |
| **Same person split in two** | Speaker `⋯` → *Merge into…*, or give both the same name. |
| **Wrong speaker on one line** | Click the line → pick who actually said it. |
| **Too many / too few speakers** | Settings → *Speaker separation*. Raise it if different people get merged; lower it if one person gets split. |
| **Names spelled wrong** | Settings → *Vocabulary hints*. |
| **Captions over other apps** | **Pop out** opens an always-on-top caption strip (Chrome/Edge). |
| **OBS / streaming** | Browser source `http://127.0.0.1:8765/?view=captions&bg=transparent` (optional `&size=40`). |

## How it works

```
audio (mic / loopback / file) ─► resample 16 kHz ─► Silero VAD (32 ms frames)
        │                                          │ open utterance          │ pause ≥ 450 ms
        ▼                                          ▼                         ▼
   level meter                       partial: greedy Whisper,       final: beam-5 Whisper + context
                                     refreshed ~3×/s                + WeSpeaker voice embedding (CPU,
                                                                      overlapped with the GPU decode)
                                                                              │
                                     online clustering: cosine vs speaker centroids
                                     ├─ match ≥ threshold → that speaker (centroid adapts)
                                     ├─ new voice (≥ 1 s)  → Speaker N
                                     ├─ short "yeah" → best guess, re-checked on the next lines
                                     └─ two speakers whose centroids converge → auto-merged
```

Speed and quality details:
- Language is detected until the app is confident, then reused. Detection costs a second encoder pass, so it's re-checked only every ~8 lines or when confidence drops.
- Partials pause the moment the speaker pauses, so the final never queues behind one.
- Recent captions are fed back as context, which keeps punctuation, casing and names consistent.
- Known Whisper hallucinations on silence/noise ("Thanks for watching!") are filtered out.
- Very long monologues are split at the quietest moment, keeping latency bounded.

## Privacy

Audio never leaves your machine. The web UI listens on `127.0.0.1` only and rejects requests from other websites. Named voiceprints are stored in `voices.json` (gitignored). Delete one from the UI (`⋯` → *Forget saved voice*), or delete the file.

## Options

| Flag | Default | |
|---|---|---|
| `--model` | `large-v3-turbo` | `large-v3` (slower, slightly better on rare languages), `distil-large-v3` (English), `small` (CPU) |
| `--device` | `auto` | `cuda` / `cpu`. Falls back to CPU automatically if the GPU fails. |
| `--threshold` | `0.5` | speaker match threshold (also adjustable live) |
| `--silence-ms` | `450` | pause that closes a caption line |
| `--no-context` | | don't feed previous captions to Whisper |
| `--host 0.0.0.0` | | view captions from a phone/tablet on your LAN |
| `--port` | `8765` | |
| `--open` | `app` | `browser` or `none` |

## Limits

- Diarization is per sentence. If two people talk over each other with no pause, the overlapping sentence goes to one of them.
- Voices that are very similar (or the same TTS engine) can need a higher *Speaker separation*.
- Mic + system audio mixed into one stream isn't supported yet. Pick one source, or route both through a virtual cable.
