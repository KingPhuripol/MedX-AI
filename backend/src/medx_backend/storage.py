"""Object storage for images, volumes and audio (S1-R60).

Only the S3 API is used, so the dev SeaweedFS container can be swapped for real S3 or any
S3-compatible server. The database stores the object key, never the bytes.
"""

import asyncio

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError

from .config import Settings


def make_client(settings: Settings) -> BaseClient:
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name=settings.s3_region,
        config=Config(
            connect_timeout=settings.dependency_timeout,
            read_timeout=settings.dependency_timeout,
            retries={"max_attempts": 1},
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
