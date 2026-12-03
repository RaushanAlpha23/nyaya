"""Tenant-scoped S3/MinIO object store wrapper.

Every key is prefixed with '{tenant_id}/' from a verified TenantContext so one tenant
can never read, overwrite, or enumerate another tenant's files or raw OCR payloads.
"""

import asyncio
from functools import lru_cache
from typing import Any

import boto3
from botocore.client import Config as BotoConfig
from botocore.exceptions import ClientError

from nyaya.config import get_settings
from nyaya.tenancy import TenantContext


@lru_cache
def _s3_client() -> Any:
    s = get_settings()
    return boto3.client(
        "s3",
        endpoint_url=s.s3_endpoint,
        aws_access_key_id=s.s3_access_key.get_secret_value(),
        aws_secret_access_key=s.s3_secret_key.get_secret_value(),
        config=BotoConfig(signature_version="s3v4"),
        region_name="us-east-1",
    )


class TenantObjectStore:
    def __init__(self, ctx: TenantContext, bucket: str | None = None) -> None:
        if not isinstance(ctx, TenantContext):
            raise TypeError("A TenantContext is required to build TenantObjectStore")
        self._ctx = ctx
        self._bucket = bucket or get_settings().s3_bucket

    def scoped_key(self, relative_key: str) -> str:
        clean = relative_key.lstrip("/")
        if not clean or ".." in clean.split("/"):
            raise ValueError("Invalid object key")
        return f"{self._ctx.tenant_id}/{clean}"

    async def put_bytes(
        self, relative_key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> str:
        key = self.scoped_key(relative_key)
        await asyncio.to_thread(
            _s3_client().put_object,
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )
        return key

    async def get_bytes(self, relative_key: str) -> bytes:
        key = self.scoped_key(relative_key)

        def _fetch() -> bytes:
            resp = _s3_client().get_object(Bucket=self._bucket, Key=key)
            body: bytes = resp["Body"].read()
            return body

        return await asyncio.to_thread(_fetch)

    async def exists(self, relative_key: str) -> bool:
        key = self.scoped_key(relative_key)

        def _head() -> bool:
            try:
                _s3_client().head_object(Bucket=self._bucket, Key=key)
                return True
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") == "404":
                    return False
                raise

        return await asyncio.to_thread(_head)