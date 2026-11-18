"""Image attachments: the Gateway loads image bytes through an injected `FileResolver` and checks them
before any request.

Only CXR as PNG or JPEG is supported. The bytes must match the FileRef's sha256 (the file's identity
for caching and replay), start with the right magic bytes and fit under `max_image_bytes`.
CT / MRI volumes are refused as unsupported for now.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from medx_contracts.common import FileRef, ImageFormat
from medx_contracts.data import CTVolume, CXRImage, MRIVolume

from .errors import FileUnavailableError, InputRefusedError, UnsupportedError

CONTENT_TYPES = {ImageFormat.PNG: "image/png", ImageFormat.JPEG: "image/jpeg"}
_MAGIC = {ImageFormat.PNG: b"\x89PNG\r\n\x1a\n", ImageFormat.JPEG: b"\xff\xd8\xff"}
_JPEG_ALIASES = {"image/jpeg", "image/jpg", "image/pjpeg"}


class FileStorageUnavailable(Exception):
    """Raised by a FileResolver when the store can't be reached (timeout, 5xx, connection). Transient:
    the Gateway raises FileUnavailableError and the Executor may try again."""


class FileRefused(Exception):
    """Raised by a FileResolver that refuses the read: the file is not that patient's, is missing, or fails an
    integrity check. Terminal. Any other exception from a resolver is treated the same way (fail closed)."""


@runtime_checkable
class FileResolver(Protocol):
    """Reads a file's bytes for one patient. The backend implements it on S3.

    It must refuse a FileRef that does not belong to `patient_id`, and should stop reading after
    `max_bytes` + 1 bytes. The Gateway re-checks size, hash and format either way. Raise
    `FileStorageUnavailable` when the store is down (transient) and `FileRefused` for ownership or
    integrity refusals (terminal).
    """

    async def read(self, patient_id: str, file: FileRef, *, max_bytes: int) -> bytes: ...


@dataclass(frozen=True)
class Attachment:
    """A checked image, ready to attach to a request."""

    item_id: str
    content_type: str
    sha256: str
    data: bytes

    def base64(self) -> str:
        return base64.b64encode(self.data).decode("ascii")

    def data_uri(self) -> str:
        return f"data:{self.content_type};base64,{self.base64()}"


def image_inputs(inputs: list) -> list:
    """Image items among a node's inputs."""
    return [x for x in inputs if isinstance(x, CXRImage | CTVolume | MRIVolume)]


def _refuse(code: str, message: str, detail: str | None = None) -> InputRefusedError:
    return InputRefusedError(message, detail=detail, code=code)


async def load_images(inputs: list, resolver: FileResolver | None, *, max_bytes: int) -> list[Attachment]:
    """Checked attachments for every image input. Raises before anything is sent."""
    images = image_inputs(inputs)
    if not images:
        return []
    volumes = [x.item_id for x in images if not isinstance(x, CXRImage)]
    if volumes:
        raise UnsupportedError(f"3D volumes are not supported yet: {volumes}", code="volume_3d_unsupported")
    if resolver is None:
        raise UnsupportedError("image inputs need a FileResolver, and none is configured", code="no_file_resolver")
    out: list[Attachment] = []
    for item in images:
        out.append(await _load_one(item, resolver, max_bytes))
    return out


def _check_item(item: CXRImage, max_bytes: int) -> str:
    """Checks on the item before its bytes are read. Returns the content type."""
    iid, ref = item.item_id, item.file
    if item.format not in CONTENT_TYPES:
        raise _refuse("image_format", f"{iid}: format {item.format} is not supported (PNG or JPEG only)")
    content_type = CONTENT_TYPES[item.format]
    declared = (ref.content_type or "").lower()
    if declared and declared != content_type and not (content_type == "image/jpeg" and declared in _JPEG_ALIASES):
        raise _refuse("image_format", f"{iid}: content_type does not match format {item.format.value}")
    if ref.size_bytes is not None and ref.size_bytes > max_bytes:
        raise _refuse("image_too_large", f"{iid}: file is larger than {max_bytes} bytes")
    return content_type


def check_bytes(item: CXRImage, data: object, max_bytes: int) -> Attachment:
    """Size, sha256 against the FileRef, and magic bytes. Returns the checked Attachment."""
    content_type = _check_item(item, max_bytes)
    iid, ref = item.item_id, item.file
    if not isinstance(data, bytes | bytearray):
        raise _refuse("image_unreadable", f"{iid}: got {type(data).__name__}, not bytes")
    data = bytes(data)
    if len(data) > max_bytes:
        raise _refuse("image_too_large", f"{iid}: file is larger than {max_bytes} bytes")
    if hashlib.sha256(data).hexdigest() != ref.sha256:
        raise _refuse("image_hash_mismatch", f"{iid}: file bytes do not match FileRef.sha256")
    if not data.startswith(_MAGIC[item.format]):
        raise _refuse("image_format", f"{iid}: bytes are not a {item.format.value.upper()} file")
    return Attachment(item_id=iid, content_type=content_type, sha256=ref.sha256, data=data)


async def _load_one(item: CXRImage, resolver: FileResolver, max_bytes: int) -> Attachment:
    iid = item.item_id
    _check_item(item, max_bytes)
    try:
        data = await resolver.read(item.patient_id, item.file, max_bytes=max_bytes)
    except FileStorageUnavailable as e:  # resolver text may hold storage paths; keep it out of the message
        raise FileUnavailableError(f"{iid}: file store unavailable ({type(e).__name__})", detail=str(e)) from e
    except FileRefused as e:
        raise _refuse("image_refused", f"{iid}: file refused by the store ({type(e).__name__})", str(e)) from e
    except Exception as e:
        raise _refuse("image_unreadable", f"{iid}: file could not be read ({type(e).__name__})", str(e)) from e
    return check_bytes(item, data, max_bytes)


def check_attachments(attachments: list[Attachment] | tuple[Attachment, ...], inputs: list | tuple, *,
                      max_bytes: int) -> list[Attachment]:
    """Re-check caller-supplied attachments against the inputs they claim to be (chat() / structured()).

    Each must name a CXR image among `inputs`, and its bytes must pass the same checks as a loaded image:
    size, sha256 equal to that item's FileRef (so another patient's or altered bytes are refused), magic bytes,
    and a content type matching the item's format. Returns normalised attachments.
    """
    by_id = {getattr(x, "item_id", None): x for x in inputs}
    out: list[Attachment] = []
    for a in attachments:
        if not isinstance(a, Attachment):
            raise _refuse("attachment_invalid", f"attachment is a {type(a).__name__}, not an Attachment")
        item = by_id.get(a.item_id)
        if item is None:
            raise InputRefusedError(f"attachment {a.item_id!r} is not among the inputs", code="attachment_not_input")
        if isinstance(item, CTVolume | MRIVolume):
            raise UnsupportedError(f"3D volumes are not supported yet: {[a.item_id]}", code="volume_3d_unsupported")
        if not isinstance(item, CXRImage):
            raise _refuse("attachment_not_image", f"attachment {a.item_id!r} is not an image input")
        checked = check_bytes(item, a.data, max_bytes)
        if a.sha256 != checked.sha256:
            raise _refuse("image_hash_mismatch", f"{a.item_id}: attachment sha256 does not match FileRef.sha256")
        if a.content_type.lower() != checked.content_type and not (
                checked.content_type == "image/jpeg" and a.content_type.lower() in _JPEG_ALIASES):
            raise _refuse("image_format", f"{a.item_id}: attachment content_type does not match format")
        out.append(checked)
    return out
