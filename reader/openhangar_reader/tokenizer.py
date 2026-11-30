"""TrOCR's SentencePiece-Unigram tokenizer without the `tokenizers` library.

Reads the model's tokenizer.json. Encoding picks the segmentation with the
highest total piece score (Viterbi); decoding joins the pieces. The model's
normaliser leaves plain ASCII unchanged, which covers what the reader
encodes (dates, times, counters, airfield codes, names); other characters
fall back to the unknown piece.
"""

import json
from pathlib import Path

SPACE = "▁"  # SentencePiece word-start marker


class Tokenizer:
    def __init__(self, path: Path) -> None:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        model = data["model"]
        if model.get("type") != "Unigram":
            raise ValueError(f"expected a Unigram tokenizer, got {model.get('type')!r}")
        self.pieces: list[str] = [p for p, _s in model["vocab"]]
        self.scores: list[float] = [float(s) for _p, s in model["vocab"]]
        self.ids = {p: i for i, p in enumerate(self.pieces)}
        self.unk_id = int(model["unk_id"])
        self.special = {
            a["id"] for a in data.get("added_tokens", []) if a.get("special")
        }
        self.max_len = max(len(p) for p in self.pieces)

    def encode(self, text: str) -> list[int]:
        """Token ids for `text` (no special tokens)."""
        # The normaliser collapses runs of whitespace and trims the ends.
        s = SPACE + " ".join(text.split()).replace(" ", SPACE)
        n = len(s)
        best: list[tuple[float, int, int]] = [(0.0, -1, -1)] + [
            (float("-inf"), -1, -1)
        ] * n
        for end in range(1, n + 1):
            for start in range(max(0, end - self.max_len), end):
                if best[start][0] == float("-inf"):
                    continue
                piece_id = self.ids.get(s[start:end])
                if piece_id is None:
                    if end - start != 1:
                        continue
                    piece_id, score = self.unk_id, -100.0  # an unknown single character
                else:
                    score = self.scores[piece_id]
                total = best[start][0] + score
                if total > best[end][0]:
                    best[end] = (total, start, piece_id)
        ids: list[int] = []
        end = n
        while end > 0:
            _score, start, piece_id = best[end]
            ids.append(piece_id)
            end = start
        ids.reverse()
        # Like SentencePiece, merge consecutive unknown pieces into one.
        merged: list[int] = []
        for i in ids:
            if not (i == self.unk_id and merged and merged[-1] == self.unk_id):
                merged.append(i)
        return merged

    def decode(self, ids: list[int]) -> str:
        """Text for token ids, special tokens skipped."""
        text = "".join(
            self.pieces[i]
            for i in ids
            if i not in self.special and 0 <= i < len(self.pieces)
        )
        return text.replace(SPACE, " ").strip()
