"""Local FFmpeg decoding, with a reusable Demucs model for batch jobs."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

SAMPLE_RATE = 16_000


def resolve_device(device: str) -> str:
    if device.startswith("cuda"):
        import torch

        if not torch.cuda.is_available():
            return "cpu"
    return device


def _decode(path: Path, separation: bool):
    import numpy as np

    options = ["-ac", "2", "-ar", "44100"] if separation else [
        "-af", "highpass=f=120,lowpass=f=7500", "-ac", "1", "-ar", str(SAMPLE_RATE)
    ]
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
         *options, "-f", "f32le", "pipe:1"],
        capture_output=True,
    )
    if result.returncode or not result.stdout:
        raise RuntimeError(result.stderr.decode(errors="replace").strip() or "Empty audio stream")
    return np.frombuffer(result.stdout, dtype="<f4").copy()


class VocalSeparator:
    def __init__(
        self, device: str = "cuda", model_name: str = "htdemucs", cache_dir: Path | None = None,
    ):
        self.device = device
        self.model_name = model_name
        self.cache_dir = cache_dir
        self._model = None

    def separate(self, audio_path: str | Path, *, enable_separation: bool = True):
        """Return a contiguous float32 mono array at 16 kHz."""
        path = Path(audio_path)
        if str(path).startswith(("\\\\", "//")):
            if self.cache_dir:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=self.cache_dir) as folder:
                local = Path(folder) / ("audio" + path.suffix)
                shutil.copyfile(path, local)
                audio = _decode(local, enable_separation)
        else:
            audio = _decode(path, enable_separation)
        if not enable_separation:
            return audio

        import torch
        from demucs.apply import apply_model
        from demucs.pretrained import get_model
        from torchaudio.functional import resample

        device = resolve_device(self.device)
        if self._model is None:
            self._model = get_model(self.model_name).to(device).eval()
        model = self._model
        mix = torch.from_numpy(audio).reshape(-1, 2).T
        with torch.inference_mode():
            ref = mix.mean(0)
            scale = ref.std(unbiased=False).clamp_min(1e-8)
            offset = ref.mean()
            # Keep the long input and accumulated output on CPU. Demucs sends
            # its split segments to the resident model on the selected device.
            stems = apply_model(
                model, ((mix - offset) / scale)[None], device=device, split=True, shifts=0,
            )
            vocals = stems[0, model.sources.index("vocals")].mean(0) * scale + offset
            return resample(vocals, 44_100, SAMPLE_RATE).contiguous().cpu().numpy()
