"""Download the model files LiveVoice needs into ./models (one time, ~2 GB).

    python download_models.py            # everything that is missing
    python download_models.py --check    # only report what is missing
    python download_models.py --verify   # also re-hash files that are present (slow)

Every file is pinned to an exact upstream revision and checked against its SHA-256.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

HERE = os.path.dirname(os.path.abspath(__file__))
MODELS = os.path.join(HERE, "models")

# name -> (Hugging Face repo, revision, size, sha256)
MEANVC2 = ("ASLP-lab/MeanVC2", "39cdd19522fe896c227da691314d9a0e3b995486")
FILES = {
    # streaming ASR encoders (speech content), Apache-2.0
    "fastu2pp_80ms.pt": (*MEANVC2, 246292087, "4338739bd13e0f7718276373e9547ce1f9aa02ec0867452860df9e837f90e4d2"),
    "fastu2pp_160ms.pt": (*MEANVC2, 246275643, "9a372c1b7178f564a15da1cd36901d7d0c9081a2fabf53cb6cc0d971deca4928"),
    # voice-conversion DiT: low-latency and quality, Apache-2.0
    "meanvc2_40ms_40ms.safetensors": (*MEANVC2, 70839448, "01caafec9a3991a5514df9412952d24ae3370406358a01e20e03df41f2f5d515"),
    "meanvc2_120ms_40ms.safetensors": (*MEANVC2, 70839448, "04ea21a4fb55400469e6004ae842c3e7f059f759e92946fb95123418cad5d818"),
    # vocoder, Apache-2.0
    "vocos.pt": (*MEANVC2, 33223674, "df1f2ba9f7ac35c96832579421ee1ed913a68c3a1d2f8a6536739f902f194a93"),
    # speaker encoder: Microsoft UniSpeech WavLM-Large + ECAPA-TDNN speaker verification (MIT).
    # Upstream hosts it on Google Drive, which often refuses downloads (quota); this Hugging Face copy
    # is byte-identical to the copies in other independent repos (same SHA-256).
    "wavlm_large_finetune.pth": ("Dongchao/UniAudio", "835f07dcf1bdf586b0f427be59e4d48d0320f00e", 1301926579,
                                 "51f07e3b94d9e0262a6a675ef5a087be3dd09e8c62e9d886827f44f82fe7f94b"),
}
GDRIVE_FALLBACK = {"wavlm_large_finetune.pth": "1-aE1NfzpRCLxA4GUxX9ITI3F9LlbtEGP"}


def path(name: str) -> str:
    return os.path.join(MODELS, name)


def sha256(p: str) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            h.update(b)
    return h.hexdigest()


def present(name: str, verify: bool = False) -> bool:
    p = path(name)
    size, digest = FILES[name][2], FILES[name][3]
    if not os.path.isfile(p) or os.path.getsize(p) != size:
        return False
    return sha256(p) == digest if verify else True


def missing(verify: bool = False) -> list[str]:
    return [n for n in FILES if not present(n, verify)]


def _fetch_hf(name: str):
    from huggingface_hub import hf_hub_download

    repo, rev = FILES[name][0], FILES[name][1]
    got = hf_hub_download(repo, name, revision=rev, local_dir=MODELS)  # straight into models/, no 2nd copy
    if os.path.abspath(got) != os.path.abspath(path(name)):
        shutil.move(got, path(name))


def _fetch_gdrive(name: str):
    import gdown

    tmp = path(name) + ".part"
    if not gdown.download(id=GDRIVE_FALLBACK[name], output=tmp, quiet=False):
        raise RuntimeError("Google Drive refused the download")
    os.replace(tmp, path(name))


def fetch(name: str):
    size_mb = FILES[name][2] / 1e6
    print(f"  downloading {name} ({size_mb:,.0f} MB) ...", flush=True)
    errors = []
    for how in (_fetch_hf, _fetch_gdrive) if name in GDRIVE_FALLBACK else (_fetch_hf,):
        try:
            how(name)
            if present(name, verify=True):
                print(f"  ok {name} (sha256 verified)")
                return
            errors.append(f"{how.__name__}: checksum mismatch")
            os.remove(path(name))
        except Exception as e:  # network, quota, ...
            errors.append(f"{how.__name__}: {e}")
    hint = ""
    if name in GDRIVE_FALLBACK:
        hint = (f"\nDownload it in a browser from https://drive.google.com/file/d/{GDRIVE_FALLBACK[name]}/view"
                f"\nand save it as {path(name)}")
    raise SystemExit(f"ERROR: could not download {name}:\n  " + "\n  ".join(errors) + hint)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="only list missing files")
    ap.add_argument("--verify", action="store_true", help="re-hash present files too")
    a = ap.parse_args()
    os.makedirs(MODELS, exist_ok=True)
    todo = missing(verify=a.verify)
    if a.check or not todo:
        print("All model files present." if not todo else "Missing or damaged: " + ", ".join(todo))
        return 0 if not todo else 1
    print(f"Downloading {len(todo)} model file(s) into {MODELS}")
    for name in todo:
        fetch(name)
    print("All model files present.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
