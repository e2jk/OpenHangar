"""The real handwriting model on rendered text. Needs the downloaded model:
set OPENHANGAR_READER_MODEL_DIR (CI caches it); skipped otherwise."""

import os
from pathlib import Path

import cv2
import numpy as np
import pytest
from openhangar_reader.model import Reader, model_ready
from PIL import Image

MODEL_DIR = Path(os.environ.get("OPENHANGAR_READER_MODEL_DIR", "/nonexistent"))
pytestmark = pytest.mark.skipif(
    not model_ready(MODEL_DIR), reason="model not downloaded"
)


def _text(text: str) -> Image.Image:
    img = np.full((70, 40 + 34 * len(text)), 255, np.uint8)
    cv2.putText(img, text, (15, 50), cv2.FONT_HERSHEY_SCRIPT_SIMPLEX, 1.4, 0, 2)
    return Image.fromarray(img)


@pytest.fixture(scope="module")
def reader():
    return Reader(MODEL_DIR, threads=2)


def test_scores_pick_the_written_text(reader):
    ranked = reader.best(_text("EBAW"), ["EBNM", "EBAW", "LFAT"])
    assert ranked[0][1] == "EBAW"


def test_reading_restricted_to_digits(reader):
    text = reader.read(_text("1560"), "0123456789")
    assert text.isdigit() and len(text) >= 3
