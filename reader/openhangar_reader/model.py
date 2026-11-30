"""The handwriting model: TrOCR-small-handwritten, ONNX, full precision.

Downloaded once (pinned revision, SHA-256 checked) into a model directory;
run with onnxruntime on the CPU. Images are prepared exactly as the model
expects (pad to a white square, 384x384 with Lanczos, values in [-1, 1]):
a different resize filter costs a large share of its accuracy.
"""

import hashlib
import json
import tempfile
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image

from .tokenizer import Tokenizer

REPO = "Xenova/trocr-small-handwritten"
REVISION = "02bea33ca09a70e2e2d91140a7e6e1a729606a5b"
FILES = {
    "onnx/encoder_model.onnx": "f6a2c3ac23a426c85f8557f2763bf39cce7eeacf3004563762e023050ddc1fd9",
    "onnx/decoder_model.onnx": "4cf40055fbca767b2fd34f1de4f86be41d8dac670028bb6f65a3d35ebe0b0e5f",
    "tokenizer.json": None,  # small; checked by loading it
    "config.json": None,
}
SIZE = 384


def _url(name: str) -> str:
    return f"https://huggingface.co/{REPO}/resolve/{REVISION}/{name}"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_model(model_dir: Path, opener=urllib.request.urlopen) -> None:
    """Download the model files that are missing or don't match their
    checksum. Each file is written to a temporary name and only moved into
    place once verified, so a failed download never leaves a broken model."""
    model_dir.mkdir(parents=True, exist_ok=True)
    for name, digest in FILES.items():
        target = model_dir / name
        if target.exists() and (digest is None or _sha256(target) == digest):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            with opener(_url(name), timeout=60) as response:  # nosec B310 - fixed https URL
                for chunk in iter(lambda: response.read(1 << 20), b""):
                    tmp.write(chunk)
        if digest is not None and _sha256(tmp_path) != digest:
            tmp_path.unlink(missing_ok=True)
            raise ValueError(f"checksum mismatch for {name}")
        tmp_path.replace(target)


def model_ready(model_dir: Path) -> bool:
    return all((model_dir / name).exists() for name in FILES)


def pixels(image: Image.Image) -> np.ndarray:
    """The model's input for one cell image (any mode)."""
    rgb = image.convert("RGB")
    w, h = rgb.size
    side = max(w, h)
    square = Image.new("RGB", (side, side), "white")
    square.paste(rgb, ((side - w) // 2, (side - h) // 2))
    x = (
        np.asarray(square.resize((SIZE, SIZE), Image.Resampling.LANCZOS), np.float32)
        / 255.0
    )
    return ((x - 0.5) / 0.5).transpose(2, 0, 1)[None]


class Reader:
    """Reads one cell image, or scores candidate texts for it."""

    def __init__(self, model_dir: Path, threads: int = 4) -> None:
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        self.encoder = ort.InferenceSession(
            str(model_dir / "onnx/encoder_model.onnx"), options
        )
        self.decoder = ort.InferenceSession(
            str(model_dir / "onnx/decoder_model.onnx"), options
        )
        self.decoder_inputs = {i.name for i in self.decoder.get_inputs()}
        config = json.loads((model_dir / "config.json").read_text())
        decoder_config = config.get("decoder", {})
        self.start = config.get("decoder_start_token_id") or decoder_config.get(
            "decoder_start_token_id", 2
        )
        self.eos = config.get("eos_token_id") or decoder_config.get("eos_token_id", 2)
        self.tokenizer = Tokenizer(model_dir / "tokenizer.json")
        self._allowed: dict[str, np.ndarray] = {}

    def encode(self, image: Image.Image) -> np.ndarray:
        hidden: np.ndarray = self.encoder.run(None, {"pixel_values": pixels(image)})[0]
        return hidden

    def _logits(self, hidden: np.ndarray, ids: list[int]) -> np.ndarray:
        feed = {"input_ids": np.array([ids], np.int64), "encoder_hidden_states": hidden}
        if "encoder_attention_mask" in self.decoder_inputs:
            feed["encoder_attention_mask"] = np.ones(hidden.shape[:2], np.int64)
        logits: np.ndarray = self.decoder.run(
            None, {k: v for k, v in feed.items() if k in self.decoder_inputs}
        )[0][0]
        return logits

    def allowed_ids(self, chars: str) -> np.ndarray:
        """Pieces made only of `chars` (word-start markers allowed), plus end."""
        if chars not in self._allowed:
            ok = {self.eos}
            for i, piece in enumerate(self.tokenizer.pieces):
                text = piece.replace("▁", "")
                if text and all(c in chars for c in text):
                    ok.add(i)
            self._allowed[chars] = np.array(sorted(ok))
        return self._allowed[chars]

    def read(
        self, image: Image.Image, chars: str | None = None, max_len: int = 16
    ) -> str:
        """Greedy reading; with `chars`, only those characters can be produced."""
        hidden = self.encode(image)
        ids = [self.start]
        allowed = self.allowed_ids(chars) if chars else None
        for _ in range(max_len):
            logits = self._logits(hidden, ids)[-1]
            if allowed is not None:
                masked = np.full_like(logits, -1e9)
                masked[allowed] = logits[allowed]
                logits = masked
            nxt = int(np.argmax(logits))
            if nxt == self.eos:
                break
            ids.append(nxt)
        return self.tokenizer.decode(ids[1:]).replace(" ", "")

    def score(self, hidden: np.ndarray, text: str) -> float:
        """Log-probability that the encoded image reads exactly `text`."""
        ids = self.tokenizer.encode(text) + [self.eos]
        logits = self._logits(hidden, [self.start] + ids[:-1])
        logits = logits - logits.max(axis=-1, keepdims=True)
        logp = logits - np.log(np.exp(logits).sum(axis=-1, keepdims=True))
        return float(sum(logp[i, t] for i, t in enumerate(ids)))

    def best(
        self, image: Image.Image, candidates: list[str]
    ) -> list[tuple[float, str]]:
        """Candidates with their log-probability, likeliest first."""
        hidden = self.encode(image)
        return sorted(((self.score(hidden, c), c) for c in candidates), reverse=True)
