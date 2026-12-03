"""A printed-digit classifier for counter drums (#641).

A softmax over each digit's shape (its pixels at a small size and the
directions of its edges), trained only on digits rendered from fonts by
scripts/train_counter_digits.py: no photo goes into it. On counter photos
it reads the drums' printed digits better and far faster than the
handwriting model.

The weights (counter_digits.npz, beside this file) are numpy arrays: w, b,
and the features' mean and spread, mu and sd.
"""

from functools import cache
from pathlib import Path

import cv2
import numpy as np

W, H = 20, 32  # px: the box a digit is scaled into
WEIGHTS = Path(__file__).with_name("counter_digits.npz")


def features(digit: np.ndarray) -> np.ndarray:
    """A digit (dark ink on white, cropped to it) as a feature vector: its
    ink at half the box's size, a histogram of edge directions in each of
    4×4 cells, and its width over its height."""
    ink = 255 - digit.astype(np.float32)
    h, w = ink.shape
    scale = min(W / w, H / h)
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    small = cv2.resize(ink, (nw, nh), interpolation=cv2.INTER_AREA)
    box = np.zeros((H, W), np.float32)
    y0, x0 = (H - nh) // 2, (W - nw) // 2
    box[y0 : y0 + nh, x0 : x0 + nw] = small
    box /= max(1.0, float(box.max()))
    pixels = box.reshape(H // 2, 2, W // 2, 2).mean(axis=(1, 3)).ravel()
    gx = cv2.Sobel(box, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(box, cv2.CV_32F, 0, 1, ksize=3)
    strength = np.hypot(gx, gy)
    direction = np.minimum(((np.arctan2(gy, gx) % np.pi) / np.pi * 8).astype(int), 7)
    hist = np.zeros((4, 4, 8), np.float32)
    ch, cw = H // 4, W // 4
    for i in range(4):
        for j in range(4):
            cell = np.s_[i * ch : (i + 1) * ch, j * cw : (j + 1) * cw]
            hist[i, j] = np.bincount(
                direction[cell].ravel(), weights=strength[cell].ravel(), minlength=8
            )
    edges = hist.ravel()
    edges /= np.linalg.norm(edges) + 1e-6
    return np.concatenate([pixels, edges, [w / h]]).astype(np.float32)


@cache
def weights() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    with np.load(WEIGHTS) as m:
        return m["w"], m["b"], m["mu"], m["sd"]


def log_probs(digits: list[np.ndarray]) -> np.ndarray:
    """Per digit (rows), the log-probability of each of 0–9 (columns)."""
    w, b, mu, sd = weights()
    z = ((np.stack([features(d) for d in digits]) - mu) / sd) @ w + b
    z -= z.max(axis=1, keepdims=True)
    out: np.ndarray = z - np.log(np.exp(z).sum(axis=1, keepdims=True))
    return out
