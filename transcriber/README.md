# Transcriber

Turns any audio or video file into a transcript with speaker labels and timestamps. Everything runs on this
PC: no upload, no API key.

```
[0:03:30] Speaker 2:
Yeah, I came to the US about 2013, got my bachelor's and master's here...

[0:04:09] Speaker 1:
Oh, is this the company you founded?
```

## Use it

Drag one or more files onto **`transcribe.bat`**. The transcript appears next to each file, as
`<name>.transcript.txt` and `<name>.transcript.srt`.

From a terminal:

```bat
transcribe.bat "C:\Users\me\Downloads\meeting.mp4"
transcribe.bat call.m4a --speakers 2 --names "Alex,Kato"
transcribe.bat lecture.mp3 --no-speakers --formats txt
transcribe.bat a.mp4 b.mp4 --formats all --out-dir D:\transcripts
```

| Option | What it does |
|---|---|
| `--speakers auto\|N` | Number of people. If you know it (2 for a call), pass it: that's more reliable than `auto`. |
| `--names "A,B"` | Names for the speakers, in the order they first talk. |
| `--language auto\|en\|ja\|...` | Skip language detection. |
| `--formats txt,srt,vtt,json` or `all` | Output files. The default is `txt,srt`. JSON includes every word with its time. |
| `--out-dir DIR` | Write the outputs somewhere other than next to the input. |
| `--fast` | Speaker detection about 2.4x faster, a little less precise around speaker changes. |
| `--model large-v3` | A different Whisper model (the default is `large-v3-turbo`). |
| `--no-speakers`, `--cpu` | Skip speaker detection; run Whisper on the CPU. |

The first run installs everything into `.venv`. It downloads two speaker models (32 MB) into `models\`, and
Whisper (about 1.6 GB) into the Hugging Face cache.

## Speed

On an RTX 4060, a 14.5-minute call takes about 30 s to transcribe and about 2 minutes to find the speakers,
or about 50 s with `--fast`.

## How it works

1. **Audio:** ffmpeg decodes the file to 16 kHz mono.
2. **Words:** Whisper `large-v3-turbo` (faster-whisper, on the GPU) produces every word with its start and end
   time.
3. **Who spoke when:** pyannote segmentation 3.0 finds speaker changes frame by frame, and WeSpeaker voice
   embeddings group the segments by voice (sherpa-onnx).
4. **Cleanup, added by this project:**
   - *Junk groups:* the clustering tends to make an extra small "speaker" out of half-second fragments
     (overlaps, half words). Asked for two speakers, it then merges the two real people. Instead,
     Transcriber clusters freely, keeps the large clusters, and gives every fragment of a small cluster to
     the real speaker whose voice it is closest to.
   - *Word alignment:* each word goes to the speaker who talks during it.
   - *Boundaries:* speaker changes are moved to the nearest natural break (the longest pause, preferring a
     sentence end), which fixes "...for this / Call."-style splits. Two- or three-word flickers in the
     middle of someone's sentence are merged back.

## Limits

- Speaker labels are automatic. Similar voices, crosstalk, and very short replies ("yeah", "okay") are where
  mistakes happen. Check the labels before quoting anyone.
- Whisper sometimes leaves long stretches without punctuation when people talk fast. The words are still
  correct, and speaker detection doesn't depend on punctuation.
- Names and jargon can be misspelled.

## Files

```
transcriber/   audio.py (ffmpeg) · asr.py (Whisper) · diarize.py (speakers + cleanup) · align.py (words <-> speakers)
               formats.py (txt/srt/vtt/json) · models.py (downloads) · __main__.py (command line)
tests/         offline tests:  .venv\Scripts\python.exe -m pytest -q tests
```

Licenses: faster-whisper (MIT), Whisper weights (MIT), sherpa-onnx (Apache-2.0), pyannote segmentation 3.0
(MIT), WeSpeaker ResNet34 (Apache-2.0).
