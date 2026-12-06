"""Member-photo normalization (issue #137).

Every stored photo is re-encoded to one uniform format (WebP) with a bounded
longest edge, so uploads of arbitrary size and format come out small and
consistent. Re-encoding also drops all metadata — including EXIF GPS
coordinates — after baking in the EXIF orientation so portraits don't come
out sideways.
"""

from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

# Longest edge after resize; avatars render at ~150px, so this keeps plenty
# of headroom for detail views without storing multi-megapixel originals.
MAX_EDGE = 1024
WEBP_QUALITY = 85
EXT = ".webp"
# Below this longest edge a photo looks blurry on the public People page
# (issue #205): uploads under it get a warning, and the list-low-res-photos
# command finds stored ones.
MIN_SHARP_EDGE = 600
# The public People page never renders a card photo wider than 800px (its
# card template downsizes every photo to that at build time), so the public
# photo endpoint serves a derivative capped at this edge instead of the full
# stored file.
# Derivatives live in a subdirectory of the photos volume under the same
# file name, made on first request and dropped with the original.
PUBLIC_EDGE = 800
PUBLIC_SUBDIR = "public"


class InvalidImageError(ValueError):
    """The bytes could not be decoded as an image."""


def optimize(content: bytes) -> bytes:
    """Re-encode an image as WebP, capped at MAX_EDGE on the longest side.

    Animated GIFs keep only their first frame. Raises InvalidImageError for
    undecodable input (including decompression bombs).
    """
    try:
        img = Image.open(BytesIO(content))
        img = ImageOps.exif_transpose(img)
        # Palette / grayscale-alpha / CMYK etc. → keep alpha only where the
        # source has it, so opaque JPEGs stay opaque.
        if img.mode not in ("RGB", "RGBA"):
            has_alpha = img.mode in ("LA", "PA") or "transparency" in img.info
            img = img.convert("RGBA" if has_alpha else "RGB")
        img.thumbnail((MAX_EDGE, MAX_EDGE))
        out = BytesIO()
        img.save(out, format="WEBP", quality=WEBP_QUALITY)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise InvalidImageError(str(exc)) from exc
    return out.getvalue()


def longest_edge(content: bytes) -> int:
    """Longest side of a stored (already optimized) photo, in pixels; 0 if
    the bytes can't be read."""
    try:
        with Image.open(BytesIO(content)) as img:
            return max(img.size)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        return 0


def public_variant(photos_dir: Path, photo_file: str) -> Path | None:
    """The file to serve on the public endpoint: a cached copy of the stored
    photo capped at PUBLIC_EDGE, made on first request. Originals already
    that small (or unreadable) are served as they are. None if the stored
    photo is missing."""
    original = photos_dir / photo_file
    if not original.is_file():
        return None
    variant = photos_dir / PUBLIC_SUBDIR / photo_file
    if variant.is_file() and variant.stat().st_mtime >= original.stat().st_mtime:
        return variant
    try:
        with Image.open(BytesIO(original.read_bytes())) as img:
            if max(img.size) <= PUBLIC_EDGE:
                return original
            img.thumbnail((PUBLIC_EDGE, PUBLIC_EDGE))
            out = BytesIO()
            img.save(out, format="WEBP", quality=WEBP_QUALITY)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        return original
    variant.parent.mkdir(parents=True, exist_ok=True)
    variant.write_bytes(out.getvalue())
    return variant


def remove(photos_dir: Path, photo_file: str) -> None:
    """Delete a stored photo and its public derivative, if present."""
    for path in (photos_dir / photo_file, photos_dir / PUBLIC_SUBDIR / photo_file):
        if path.is_file():
            path.unlink()
