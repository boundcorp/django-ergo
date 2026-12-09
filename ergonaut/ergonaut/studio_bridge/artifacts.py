"""Bounded artifact verification, path containment, and synthetic fixture separation."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import os
import stat
import struct
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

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


MEDIA_LIMITS: dict[str, int] = {"video/mp4": 100 * 1024 * 1024, "audio/wav": 20 * 1024 * 1024}
STREAM_CHUNK = 64 * 1024
WAV_RATE = 24000
WAV_MAX_CHUNKS = 64


@dataclass(frozen=True)
class VerifiedArtifactBytes:
    """A verified artifact. Images keep their bounded ``raw`` bytes (decoded for validation).

    MP4/WAV are copied, while being hashed, into a private anonymous spool file (unlinked, never
    reachable by path), verified from that copy, and served from it. The bytes a client receives
    are therefore exactly the verified snapshot: a later change to the source file cannot reach
    the response. ``iter_chunks`` reads the spool by offset, so it never disturbs verification.
    """

    raw: bytes | None
    sha256: str
    size_bytes: int
    content_type: str
    width: int
    height: int
    duration_ms: int | None = None
    spool: Any = None

    @property
    def is_streaming(self) -> bool:
        return self.raw is None

    def iter_chunks(self, *, close: bool = False) -> Iterator[bytes]:
        if self.raw is not None:
            for off in range(0, len(self.raw), STREAM_CHUNK):
                yield self.raw[off : off + STREAM_CHUNK]
            return
        assert self.spool is not None
        try:
            fd = self.spool.fileno()
            off = 0
            while off < self.size_bytes:
                chunk = os.pread(fd, min(STREAM_CHUNK, self.size_bytes - off), off)
                if not chunk:
                    raise BridgeError(409, "artifact_verification_failed", "Verified snapshot is truncated")
                off += len(chunk)
                yield chunk
        finally:
            if close:
                self.close()

    def close(self) -> None:
        if self.spool is not None:
            self.spool.close()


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


@contextlib.contextmanager
def _open_contained(root: Path, normalized: str) -> Iterator[Any]:
    """Open a regular file below ``root`` with O_NOFOLLOW directory walking; yield a binary file."""
    descriptors: list[int] = []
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
        fh = os.fdopen(os.dup(fd), "rb")
    except OSError as exc:
        for d in reversed(descriptors):
            os.close(d)
        raise BridgeError(409, "artifact_verification_failed", "Artifact file could not be read") from exc
    try:
        yield fh
    except OSError as exc:
        raise BridgeError(409, "artifact_verification_failed", "Artifact file could not be read") from exc
    finally:
        fh.close()
        for d in reversed(descriptors):
            os.close(d)


def _fail(msg: str) -> BridgeError:
    return BridgeError(409, "artifact_verification_failed", msg)


def _verify_mp4_header(fh: Any, size: int) -> None:
    fh.seek(0)
    head = fh.read(16)
    if len(head) < 16 or head[4:8] != b"ftyp":
        raise _fail("Artifact lacks an MP4 ftyp box")
    box = int.from_bytes(head[:4], "big")
    if not 16 <= box <= size:
        raise _fail("Artifact lacks an MP4 ftyp box")


def _verify_wav_header(fh: Any, size: int) -> int:
    """RIFF/WAVE, PCM16, 24 kHz mono. The RIFF declared extent must equal the file, every chunk must
    sit inside it, and there must be exactly one fmt chunk before exactly one data chunk."""
    fh.seek(0)
    head = fh.read(12)
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        raise _fail("Artifact is not PCM16 24kHz mono WAV")
    riff_end = struct.unpack("<I", head[4:8])[0] + 8
    if riff_end != size:
        raise _fail("Artifact RIFF declared size does not match the file")
    pos = 12
    fmt_ok = False
    data_len: int | None = None
    for _ in range(WAV_MAX_CHUNKS):
        if pos == riff_end:
            break
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            raise _fail("Artifact is not PCM16 24kHz mono WAV")
        cid, clen = hdr[:4], struct.unpack("<I", hdr[4:])[0]
        body = pos + 8
        if body + clen > riff_end:
            raise _fail("Artifact WAV chunk extends beyond the RIFF container")
        if cid == b"fmt ":
            raw = fh.read(16)
            if fmt_ok or clen < 16 or len(raw) < 16:
                raise _fail("Artifact is not PCM16 24kHz mono WAV")
            tag, ch, rate, byte_rate, align, bits = struct.unpack("<HHIIHH", raw)
            if (tag, ch, rate, byte_rate, align, bits) != (1, 1, WAV_RATE, WAV_RATE * 2, 2, 16):
                raise _fail("Artifact is not PCM16 24kHz mono WAV")
            fmt_ok = True
        elif cid == b"data":
            if not fmt_ok or data_len is not None or clen == 0 or clen % 2:
                raise _fail("Artifact is not PCM16 24kHz mono WAV")
            data_len = clen
        pos = min(body + clen + (clen & 1), riff_end)
    if pos != riff_end or data_len is None:
        raise _fail("Artifact is not PCM16 24kHz mono WAV")
    return data_len * 1000 // (WAV_RATE * 2)


def verify_artifact_file(
    root: Path,
    relpath: str,
    *,
    expected_sha256: str,
    content_type: str,
    expected_size: int | None = None,
) -> VerifiedArtifactBytes:
    """Verify a strictly contained file. MP4/WAV are hashed in 64 KiB chunks (never materialized)."""
    normalized, _ = resolve_contained_path(root, relpath)
    limit = MEDIA_LIMITS.get(content_type, MAX_ARTIFACT_BYTES)
    if not is_valid_sha256(expected_sha256):
        raise _fail("Expected artifact SHA-256 is invalid")
    media = content_type in MEDIA_LIMITS
    digest = hashlib.sha256()
    chunks: list[bytes] = []
    spool = tempfile.TemporaryFile() if media else None  # noqa: SIM115 - owned by the result
    size = 0
    try:
        with _open_contained(root, normalized) as fh:
            while chunk := fh.read(STREAM_CHUNK):
                size += len(chunk)
                if size > limit:
                    raise _fail("Artifact exceeds maximum byte limit")
                digest.update(chunk)
                if spool is not None:
                    spool.write(chunk)
                else:
                    chunks.append(chunk)
        if spool is not None:
            if not size or (expected_size is not None and size != expected_size):
                raise _fail("Artifact byte length does not match recorded size")
            if not hmac.compare_digest(digest.hexdigest(), expected_sha256):
                raise _fail("Artifact SHA-256 verification failed")
            spool.flush()
            duration = None
            if content_type == "video/mp4":
                _verify_mp4_header(spool, size)
            else:
                duration = _verify_wav_header(spool, size)
            return VerifiedArtifactBytes(None, digest.hexdigest(), size, content_type, 0, 0, duration, spool)
    except BaseException:
        if spool is not None:
            spool.close()
        raise
    return validate_image_bytes(
        b"".join(chunks), expected_sha256=expected_sha256, content_type=content_type, expected_size=expected_size
    )


# Backwards-compatible name used by image callers.
read_and_verify_artifact_file = verify_artifact_file
