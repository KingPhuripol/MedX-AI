"""Object storage for images, volumes and audio (S1-R60).

Only the S3 API is used, so the dev SeaweedFS container can be swapped for real S3 or any
S3-compatible server. The database stores the object key, never the bytes.

Downloads stream through the backend (GET /patients/{id}/files/{sha256}) instead of using
presigned URLs: inside compose the S3 host isn't reachable from the browser, and this keeps
the permission checks in one place.
"""

import asyncio

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError

from .config import DEV_S3_SECRET, Settings


def make_client(settings: Settings) -> BaseClient:
    """The S3 client. Refuses the dev secret outside dev, so the backend doesn't start with it."""
    if not settings.dev and settings.s3_secret_key == DEV_S3_SECRET:
        raise RuntimeError("MEDX_S3_SECRET_KEY must be set when MEDX_ENVIRONMENT is not 'dev'")
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name=settings.s3_region,
        config=Config(
            connect_timeout=settings.s3_connect_timeout,
            read_timeout=settings.s3_read_timeout,
            retries={"total_max_attempts": settings.s3_max_attempts, "mode": "standard"},
            s3={"addressing_style": "path"},
        ),
    )


async def ensure_bucket(client: BaseClient, bucket: str) -> None:
    """Create the bucket if it doesn't exist. boto3 is blocking, so run it in a thread."""

    def _ensure() -> None:
        try:
            client.head_bucket(Bucket=bucket)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") not in ("404", "NoSuchBucket"):
                raise
            client.create_bucket(Bucket=bucket)

    await asyncio.to_thread(_ensure)


ALLOWED_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "application/dicom",
        "application/gzip",  # NIfTI volumes (.nii.gz)
        "application/x-gzip",  # what some browsers send for .gz
        "audio/wav",
        "audio/x-wav",
        "audio/wave",
        "audio/mpeg",
        "audio/ogg",
        "audio/webm",  # browser MediaRecorder, for Voice Agent recordings
        "application/octet-stream",  # anything else binary, e.g. a bare .nii
    }
)
"""Content types an upload may have. Anything else gets 415."""

DEFAULT_TYPE = "application/octet-stream"


def base_type(content_type: str | None) -> str | None:
    """The media type without parameters, lower case: `audio/webm;codecs=opus` -> `audio/webm`."""
    if not content_type:
        return None
    return content_type.split(";", 1)[0].strip().lower() or None


def served_type(stored: str | None) -> str:
    """The Content-Type to send on download. Unknown or old types are sent as plain bytes."""
    t = base_type(stored)
    return t if t in ALLOWED_TYPES else DEFAULT_TYPE


def split_uri(uri: str) -> tuple[str, str]:
    """`s3://bucket/key` -> (bucket, key)."""
    bucket, _, key = uri.removeprefix("s3://").partition("/")
    return bucket, key
