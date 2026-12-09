"""Bounded artifact verification, path containment, and synthetic fixture separation."""

from __future__ import annotations

import hashlib
import hmac
import io
import os
import stat
import wave
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from PIL import Image, UnidentifiedImageError

from ergonaut.studio_bridge.config import BridgeError, is_valid_sha256

MAX_ARTIFACT_BYTES = 10 * 1024 * 1024  # 10 MiB hard ceiling
MAX_IMAGE_DIM = 8192
MAX_IMAGE_PIXELS = 16_000_000

ARTIFACT_KIND_VERIFIED_RENDER = "verified_render"
ARTIFACT_KIND_SYNTHETIC_FIXTURE = "synthetic_fixture"

ALLOWED_IMAGE_CONTENT_TYPES: dict[str, tuple[str, str]] = {
    "image/png": (".png", "PNG"),
    "image/jpeg": (".jpg", "JPEG"),
    "image/webp": (".webp", "WEBP"),
}
EXT_TO_CONTENT_TYPE: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".wav": "audio/wav",
}


@dataclass(frozen=True)
class VerifiedArtifactBytes:
    raw: bytes
    sha256: str
    size_bytes: int
    content_type: str
    width: int
    height: int


def infer_content_type(relpath: str) -> str:
    ext = PurePosixPath(relpath).suffix.lower()
    content_type = EXT_TO_CONTENT_TYPE.get(ext)
    if content_type is None:
        raise BridgeError(409, "artifact_verification_failed", f"Unsupported artifact file extension {ext!r}")
    return content_type


def resolve_contained_path(root: Path, relpath: str) -> tuple[str, Path]:
    """Resolve a relative artifact path strictly inside ``root`` without symlink escapes or URLs."""
    if not isinstance(relpath, str) or not relpath.strip():
        raise BridgeError(409, "artifact_verification_failed", "Artifact path is empty")
    if "\x00" in relpath or "\\" in relpath or "://" in relpath:
        raise BridgeError(409, "artifact_verification_failed", "Artifact path contains forbidden characters or scheme")
    posix = PurePosixPath(relpath)
    if posix.is_absolute() or ".." in posix.parts:
        raise BridgeError(
            409, "artifact_verification_failed", "Artifact path must be relative without parent traversal"
        )
    normalized = posix.as_posix().lstrip("./")
    if not normalized or normalized in (".", ".."):
        raise BridgeError(409, "artifact_verification_failed", "Artifact path is invalid")

    try:
        resolved_root = root.resolve(strict=True)
    except OSError as exc:
        raise BridgeError(409, "artifact_verification_failed", "Artifact storage root is unavailable") from exc

    candidate = resolved_root / normalized
    # Reject symlinks anywhere along the path before resolving.
    probe = resolved_root
    for part in PurePosixPath(normalized).parts:
        probe = probe / part
        if probe.is_symlink():
            raise BridgeError(409, "artifact_verification_failed", "Symlink artifact paths are forbidden")

    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise BridgeError(409, "artifact_verification_failed", "Artifact file is missing") from exc

    if not resolved.is_relative_to(resolved_root) or not resolved.is_file():
        raise BridgeError(409, "artifact_verification_failed", "Artifact path escapes allowed root or is not a file")
    return normalized, resolved


def validate_image_bytes(
    raw: bytes,
    *,
    expected_sha256: str,
    content_type: str,
    expected_size: int | None = None,
) -> VerifiedArtifactBytes:
    """Verify bounded bytes, SHA-256 digest, magic signature, and decoded image structure."""
    meta = ALLOWED_IMAGE_CONTENT_TYPES.get(content_type)
    if meta is None:
        raise BridgeError(409, "artifact_verification_failed", f"Unsupported artifact content type {content_type!r}")
    if not is_valid_sha256(expected_sha256):
        raise BridgeError(409, "artifact_verification_failed", "Expected artifact SHA-256 is invalid")

    size_bytes = len(raw)
    if not 1 <= size_bytes <= MAX_ARTIFACT_BYTES:
        raise BridgeError(409, "artifact_verification_failed", "Artifact size is outside allowed bounds")
    if expected_size is not None and size_bytes != expected_size:
        raise BridgeError(409, "artifact_verification_failed", "Artifact byte length does not match recorded size")

    digest = hashlib.sha256(raw).hexdigest()
    if not hmac.compare_digest(digest, expected_sha256):
        raise BridgeError(409, "artifact_verification_failed", "Artifact SHA-256 verification failed")

    _, expected_format = meta
    if content_type == "image/png" and not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise BridgeError(409, "artifact_verification_failed", "Artifact bytes do not match PNG signature")
    if content_type == "image/jpeg" and not raw.startswith(b"\xff\xd8\xff"):
        raise BridgeError(409, "artifact_verification_failed", "Artifact bytes do not match JPEG signature")
    if content_type == "image/webp" and not (len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"):
        raise BridgeError(409, "artifact_verification_failed", "Artifact bytes do not match WEBP signature")

    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.format != expected_format:
                raise BridgeError(409, "artifact_verification_failed", "Decoded image format does not match type")
            width, height = img.size
            if (
                width <= 0
                or height <= 0
                or width > MAX_IMAGE_DIM
                or height > MAX_IMAGE_DIM
                or width * height > MAX_IMAGE_PIXELS
            ):
                raise BridgeError(409, "artifact_verification_failed", "Artifact image dimensions are out of bounds")
            img.verify()
        with Image.open(io.BytesIO(raw)) as img2:
            img2.load()
    except BridgeError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise BridgeError(409, "artifact_verification_failed", "Artifact image payload is malformed") from exc

    return VerifiedArtifactBytes(
        raw=raw,
        sha256=digest,
        size_bytes=size_bytes,
        content_type=content_type,
        width=width,
        height=height,
    )


def read_and_verify_artifact_file(
    root: Path,
    relpath: str,
    *,
    expected_sha256: str,
    content_type: str,
    expected_size: int | None = None,
) -> VerifiedArtifactBytes:
    """Read bounded bytes from a strictly contained file and verify SHA-256 + image integrity."""
    normalized, _ = resolve_contained_path(root, relpath)
    # Walk with directory descriptors and O_NOFOLLOW so path components cannot
    # be swapped to symlinks between validation and open.
    descriptors = []
    try:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(directory)
        parts = PurePosixPath(normalized).parts
        for part in parts[:-1]:
            directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            descriptors.append(directory)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        descriptors.append(fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("artifact is not a regular file")
        limit = {"video/mp4": 100 * 1024 * 1024, "audio/wav": 20 * 1024 * 1024}.get(content_type, MAX_ARTIFACT_BYTES)
        digest = hashlib.sha256()
        chunks = []
        size = 0
        with os.fdopen(os.dup(fd), "rb") as fh:
            while chunk := fh.read(64 * 1024):
                size += len(chunk)
                if size > limit:
                    raise BridgeError(409, "artifact_verification_failed", "Artifact exceeds maximum byte limit")
                digest.update(chunk)
                chunks.append(chunk)
        raw = b"".join(chunks)
    except OSError as exc:
        raise BridgeError(409, "artifact_verification_failed", "Artifact file could not be read") from exc
    finally:
        for fd in reversed(descriptors):
            os.close(fd)
    if content_type in {"video/mp4", "audio/wav"}:
        if not is_valid_sha256(expected_sha256) or not hmac.compare_digest(digest.hexdigest(), expected_sha256):
            raise BridgeError(409, "artifact_verification_failed", "Artifact SHA-256 verification failed")
        if not size or (expected_size is not None and size != expected_size):
            raise BridgeError(409, "artifact_verification_failed", "Artifact byte length does not match recorded size")
        if content_type == "video/mp4":
            if len(raw) < 16 or raw[4:8] != b"ftyp" or not 16 <= int.from_bytes(raw[:4], "big") <= len(raw):
                raise BridgeError(409, "artifact_verification_failed", "Artifact lacks an MP4 ftyp box")
        else:
            try:
                with wave.open(io.BytesIO(raw), "rb") as wav:
                    if (
                        (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype())
                        != (1, 2, 24000, "NONE")
                        or not wav.getnframes()
                        or len(wav.readframes(wav.getnframes())) != wav.getnframes() * 2
                    ):
                        raise ValueError("unsupported or truncated WAV")
            except (wave.Error, EOFError, ValueError) as exc:
                raise BridgeError(409, "artifact_verification_failed", "Artifact is not PCM16 24kHz mono WAV") from exc
        return VerifiedArtifactBytes(raw, digest.hexdigest(), size, content_type, 0, 0)
    return validate_image_bytes(
        raw,
        expected_sha256=expected_sha256,
        content_type=content_type,
        expected_size=expected_size,
    )
