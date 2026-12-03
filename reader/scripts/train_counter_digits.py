"""Train the counter-drum digit classifier (openhangar_reader/digits.py).

    cd reader && python scripts/train_counter_digits.py [--fonts-dir DIR]

Digits are rendered from the Liberation Sans and Noto Sans fonts (found
under --fonts-dir, default /usr/share/fonts; Debian: fonts-liberation and
fonts-noto-core), varied the way drums vary in a cockpit photo: condensed,
thinner or bolder, slightly turned, blurred, noisy, cut a little at the
window's top or bottom. No photo is used. A softmax is fitted to their
features (Adam, fixed seed) and saved as openhangar_reader/counter_digits.npz.
The run takes about a minute; another font version gives slightly
different weights.
"""

import argparse
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from openhangar_reader.digits import WEIGHTS, features

FONT_FILES = [
    "LiberationSans-Regular.ttf",
    "LiberationSans-Bold.ttf",
    "NotoSans-Regular.ttf",
    "NotoSans-Medium.ttf",
    "NotoSans-Bold.ttf",
    "NotoSans-Light.ttf",
]
PER_DIGIT = 2500
STEPS = 600


def find_fonts(root: Path) -> list[Path]:
    fonts = []
    for name in FONT_FILES:
        found = sorted(root.rglob(name))
        if not found:
            sys.exit(f"{name} not found under {root}")
        fonts.append(found[0])
    return fonts


def render(digit: int, fonts: list[Path], rng: np.random.Generator) -> np.ndarray:
    """One digit, dark on white, cropped to it."""
    while True:
        font = ImageFont.truetype(
            str(fonts[rng.integers(len(fonts))]), int(rng.integers(40, 72))
        )
        img = Image.new("L", (120, 120), 255)
        ImageDraw.Draw(img).text((30, 10), str(digit), fill=0, font=font)
        a = np.asarray(img)
        a = cv2.resize(a, (int(120 * rng.uniform(0.55, 1.0)), 120))  # condensed
        k = int(rng.integers(0, 3))
        if k:
            kernel = np.ones((k + 1, k + 1), np.uint8)
            a = cv2.erode(a, kernel) if rng.random() < 0.6 else cv2.dilate(a, kernel)
        turn = cv2.getRotationMatrix2D((a.shape[1] / 2, 60), rng.uniform(-5, 5), 1.0)
        a = cv2.warpAffine(a, turn, (a.shape[1], 120), borderValue=255)
        if rng.random() < 0.7:
            a = cv2.GaussianBlur(a, (0, 0), rng.uniform(0.5, 2.5))
        noise = rng.normal(0, rng.uniform(0, 18), a.shape)
        a = np.clip(a + noise, 0, 255).astype(np.uint8)
        ys, xs = np.nonzero(a < 128)
        if len(ys):
            break
    crop = a[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]
    if rng.random() < 0.25:  # the drum window cuts the digit a little
        cut = int(crop.shape[0] * rng.uniform(0, 0.12))
        crop = crop[cut:] if rng.random() < 0.5 else crop[: crop.shape[0] - cut or None]
    return crop


def train(fonts: list[Path]) -> None:
    rng = np.random.default_rng(0)
    x = np.stack(
        [features(render(d, fonts, rng)) for d in range(10) for _ in range(PER_DIGIT)]
    )
    y = np.repeat(np.arange(10), PER_DIGIT)
    mu, sd = x.mean(axis=0), x.std(axis=0) + 1e-6
    x = (x - mu) / sd
    w = np.zeros((x.shape[1], 10), np.float32)
    b = np.zeros(10, np.float32)
    moments = [
        (np.zeros_like(w), np.zeros_like(w)),
        (np.zeros_like(b), np.zeros_like(b)),
    ]
    onehot = np.eye(10, dtype=np.float32)[y]
    for t in range(1, STEPS + 1):
        z = x @ w + b
        z -= z.max(axis=1, keepdims=True)
        p = np.exp(z)
        p /= p.sum(axis=1, keepdims=True)
        g = (p - onehot) / len(x)
        for param, grad, (m, v) in zip(
            (w, b), (x.T @ g + 1e-4 * w, g.sum(axis=0)), moments, strict=True
        ):
            m *= 0.9
            m += 0.1 * grad
            v *= 0.999
            v += 0.001 * grad * grad
            param -= 0.05 * (m / (1 - 0.9**t)) / (np.sqrt(v / (1 - 0.999**t)) + 1e-8)
        if t % 100 == 0:
            print(f"step {t}: {float((p.argmax(axis=1) == y).mean()):.3f} right")
    np.savez_compressed(
        WEIGHTS, w=w, b=b, mu=mu.astype(np.float32), sd=sd.astype(np.float32)
    )
    print(f"saved {WEIGHTS}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fonts-dir", type=Path, default=Path("/usr/share/fonts"))
    train(find_fonts(parser.parse_args().fonts_dir))
