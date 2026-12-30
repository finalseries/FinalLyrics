"""MMS inference and CTC path decoding. All frame intervals are half-open."""

from __future__ import annotations

import math
from itertools import groupby
from statistics import fmean
from typing import NamedTuple

from .vocal_separator import SAMPLE_RATE, resolve_device

FRAME_MS = 20
STRIDE = SAMPLE_RATE * FRAME_MS // 1000


class Match(NamedTuple):
    begin_ms: int
    end_ms: int
    probability: float


def _decode_path(path, scores, targets, spellings, offset: int) -> list[Match | None]:
    """Collapse CTC repeats before removing blanks, then reunite each spelling."""
    letters = []
    frame = offset
    for label, run in groupby(zip(path, scores, strict=True), key=lambda pair: pair[0]):
        values = [score for _, score in run]
        if label:
            if len(letters) >= len(targets) or targets[len(letters)] != label:
                raise ValueError("CTC path does not reproduce the supplied text")
            letters.append(Match(frame * FRAME_MS, (frame + len(values)) * FRAME_MS,
                                 fmean(math.exp(value) for value in values)))
        frame += len(values)
    if len(letters) != len(targets):
        raise ValueError("Incomplete CTC path")
    result = []
    index = 0
    for spelling in spellings:
        part = letters[index:index + len(spelling)]
        index += len(spelling)
        result.append(Match(part[0].begin_ms, part[-1].end_ms,
                            fmean(p.probability for p in part)) if part else None)
    return result


def _forced_path(window, targets):
    import torch
    from torchaudio.functional import forced_align

    labels = torch.tensor([targets], device=window.device, dtype=torch.int32)
    path, scores = forced_align(window[None].contiguous(), labels, blank=0)
    return path[0].tolist(), scores[0].tolist()


def align_window(emissions, dictionary, spellings, start_ms, end_ms) -> list[Match | None]:
    targets = [dictionary[c] for token in spellings for c in token]
    if not targets or 0 in targets:
        raise ValueError("No valid nonblank MMS targets")
    # Repeated labels require a separating blank, including across word boundaries.
    required = len(targets) + sum(a == b for a, b in zip(targets, targets[1:]))
    start = max(0, start_ms // FRAME_MS)
    end = min(len(emissions), math.ceil(end_ms / FRAME_MS))
    if end - start < required:
        raise ValueError("Insufficient CTC frames")
    path, scores = _forced_path(emissions[start:end], targets)
    return _decode_path(path, scores, targets, spellings, start)


def _chunks(samples: int):
    """28 s cores with 1 s of context on each side, on the global 320-sample grid."""
    core = 28 * SAMPLE_RATE
    for start in range(0, samples, core):
        left = max(0, start - SAMPLE_RATE)
        right = min(samples, start + core + SAMPLE_RATE)
        skip = (start - left) // STRIDE
        yield left, right, slice(skip, skip + core // STRIDE)


class MMS:
    def __init__(self, device: str):
        from torchaudio.pipelines import MMS_FA

        self.device = resolve_device(device)
        self.dictionary = MMS_FA.get_dict(star=None)
        self.model = MMS_FA.get_model(with_star=False).to(self.device).eval()

    def emissions(self, audio):
        import torch

        waveform = torch.as_tensor(audio, dtype=torch.float32).reshape(-1)
        if waveform.numel() < 400:
            raise ValueError("Audio shorter than one MMS receptive field")
        pieces = []
        with torch.inference_mode():
            for left, right, keep in _chunks(waveform.numel()):
                # The bundle already returns log probabilities.
                output, _ = self.model(waveform[None, left:right].to(self.device))
                pieces.append(output[0, keep])
            return torch.cat(pieces)
