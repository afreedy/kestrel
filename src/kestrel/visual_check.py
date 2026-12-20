"""Local visual evidence only. A match never grants input authority."""

import numpy as np
from PIL import Image, ImageOps


def sample(screen, box):
    crop = screen.image.crop(tuple(box)).convert("RGB")
    return np.asarray(crop.resize((32, 32), Image.Resampling.LANCZOS), dtype=np.float32)


def reference(screen, box, destination):
    """Simulate a center-filled thumbnail when source and destination differ."""
    crop = screen.image.crop(tuple(box)).convert("RGB")
    x, y, right, bottom = destination
    fitted = ImageOps.fit(
        crop, (right - x, bottom - y), method=Image.Resampling.LANCZOS
    )
    pixels = np.asarray(
        fitted.resize((32, 32), Image.Resampling.LANCZOS), dtype=np.float32
    )
    if pixels.std(axis=(0, 1)).mean() < 16:
        return None
    return pixels


def compare(pixels, screen, box):
    # Thumbnail views can include more of the original than a full-size preview.
    x, y, right, bottom = box
    best = None
    for scale in (1, 0.95, 0.90, 0.85, 0.80):
        dx = round((right - x) * (1 - scale) / 2)
        dy = round((bottom - y) * (1 - scale) / 2)
        crop = (x + dx, y + dy, right - dx, bottom - dy)
        score = dict(score_pair(pixels, sample(screen, crop)), scale=scale)
        if score["matched"]:
            return score
        if best is None or score["correlation"] > best["correlation"]:
            best = score
    return best


def score_pair(pixels, candidate):
    delta = np.abs(candidate - pixels)
    # Check local detail too. A large uniform background can dominate the mean.
    worst = delta.reshape(4, 8, 4, 8, 3).mean(axis=(1, 3, 4)).max()
    a = pixels - pixels.mean(axis=(0, 1))
    b = candidate - candidate.mean(axis=(0, 1))
    corr = float((a * b).sum() / max(1, np.linalg.norm(a) * np.linalg.norm(b)))
    return dict(
        matched=bool(corr >= 0.94 and delta.mean() <= 14 and worst <= 36),
        correlation=round(corr, 3),
        mean_error=round(float(delta.mean()), 2),
        worst_tile=round(float(worst), 2),
    )
