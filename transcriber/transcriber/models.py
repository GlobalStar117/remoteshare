"""Speaker models (downloaded once into ./models). Whisper downloads itself into the Hugging Face cache."""
from __future__ import annotations

import io
import os
import tarfile
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODELS = os.path.join(ROOT, "models")

# pyannote segmentation-3.0 (MIT), converted to ONNX by sherpa-onnx: detects who speaks when, frame by frame
SEGMENTATION_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/"
                    "sherpa-onnx-pyannote-segmentation-3-0.tar.bz2")
SEGMENTATION = os.path.join(MODELS, "pyannote-segmentation-3.0.onnx")
# WeSpeaker ResNet34 trained on VoxCeleb (Apache-2.0): voice embeddings to tell speakers apart
EMBEDDING_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
                 "wespeaker_en_voxceleb_resnet34_LM.onnx")
EMBEDDING = os.path.join(MODELS, "wespeaker_en_voxceleb_resnet34_LM.onnx")


def _fetch(url: str) -> bytes:
    print(f"  downloading {url.rsplit('/', 1)[-1]} ...", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "transcriber"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def ensure() -> tuple[str, str]:
    os.makedirs(MODELS, exist_ok=True)
    if not os.path.isfile(SEGMENTATION) or os.path.getsize(SEGMENTATION) < 1_000_000:
        data = _fetch(SEGMENTATION_URL)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:bz2") as tar:
            member = next(m for m in tar.getmembers() if m.isfile() and m.name.endswith("/model.onnx"))
            with open(SEGMENTATION + ".part", "wb") as f:
                f.write(tar.extractfile(member).read())  # one known file, written to our own path
        os.replace(SEGMENTATION + ".part", SEGMENTATION)
    if not os.path.isfile(EMBEDDING) or os.path.getsize(EMBEDDING) < 10_000_000:
        data = _fetch(EMBEDDING_URL)
        with open(EMBEDDING + ".part", "wb") as f:
            f.write(data)
        os.replace(EMBEDDING + ".part", EMBEDDING)
    return SEGMENTATION, EMBEDDING
