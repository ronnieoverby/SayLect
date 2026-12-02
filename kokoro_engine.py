"""Load the optional Kokoro model into a local CPU speech engine."""

import hashlib
import os
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen

MODEL_NAME = "kokoro-multi-lang-v1_0"
MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/"
    f"{MODEL_NAME}.tar.bz2"
)
MODEL_SHA256 = "60703707bc05ccd48d60e1eb723f38b07d6e474795a0b6a588d7220400e0f7a4"


def model_path():
    cache = Path(os.environ["LOCALAPPDATA"]) / "SayLect" / "models"
    target = cache / MODEL_NAME
    if target.is_dir():
        return target
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as directory:
        staging = Path(directory)
        archive = staging / "model.tar.bz2"
        digest = hashlib.sha256()
        with urlopen(MODEL_URL, timeout=30) as response, archive.open("wb") as output:
            while block := response.read(1024 * 1024):
                digest.update(block)
                output.write(block)
        if digest.hexdigest() != MODEL_SHA256:
            raise RuntimeError("Kokoro model download did not match its checksum.")
        with tarfile.open(archive) as bundle:
            bundle.extractall(staging, filter="data")
        unpacked = staging / MODEL_NAME
        try:
            unpacked.rename(target)
        except OSError:
            if not target.is_dir():
                raise
    return target


def load_model(language):
    import sherpa_onnx as sherpa

    path = model_path()
    kokoro = sherpa.OfflineTtsKokoroModelConfig(
        model=str(path / "model.onnx"),
        voices=str(path / "voices.bin"),
        tokens=str(path / "tokens.txt"),
        data_dir=str(path / "espeak-ng-data"),
        lang=language,
    )
    model = sherpa.OfflineTtsModelConfig(kokoro=kokoro, num_threads=4, provider="cpu")
    config = sherpa.OfflineTtsConfig(model=model, max_num_sentences=1)
    if not config.validate():
        raise RuntimeError(f"Kokoro model files are incomplete: {path}")
    return sherpa.OfflineTts(config)
