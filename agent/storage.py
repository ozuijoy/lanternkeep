"""S3-compatible object storage (sync boto3 run in a thread pool)."""
from __future__ import annotations

import asyncio
from typing import IO, Any

from .config import Config
from .errors import AppError


class Storage:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._client: Any = None

    @property
    def enabled(self) -> bool:
        return self.cfg.s3_enabled

    def _c(self) -> Any:
        if not self.enabled:
            raise AppError("storage.not_configured", 503)
        if self._client is None:
            import boto3  # imported lazily: saves memory when files are unused
            from botocore.config import Config as BotoConfig

            self._client = boto3.client(
                "s3",
                endpoint_url=self.cfg.s3_endpoint or None,
                region_name=self.cfg.s3_region or "auto",
                aws_access_key_id=self.cfg.s3_access_key_id,
                aws_secret_access_key=self.cfg.s3_secret_access_key,
                config=BotoConfig(
                    signature_version="s3v4",
                    s3={"addressing_style": "path" if self.cfg.s3_force_path_style else "auto"},
                    retries={"max_attempts": 3, "mode": "standard"},
                    request_checksum_calculation="when_required",
                    response_checksum_validation="when_required",
                ),
            )
        return self._client

    def key_for(self, file_id: str) -> str:
        return self.key("files", file_id)

    def key(self, kind: str, oid: str) -> str:
        """Object key for a kind of object: files/<id>, images/<id>, snapshots/<id>."""
        return f"{self.cfg.s3_prefix}/{kind}/{oid}" if self.cfg.s3_prefix else f"{kind}/{oid}"

    async def upload_fileobj(self, fileobj: IO[bytes], key: str, content_type: str) -> None:
        client = self._c()
        try:
            await asyncio.to_thread(
                client.upload_fileobj, fileobj, self.cfg.s3_bucket, key,
                ExtraArgs={"ContentType": content_type},
            )
        except Exception as exc:
            raise AppError("storage.upload_failed", 502) from exc

    async def put_bytes(self, key: str, data: bytes, content_type: str) -> None:
        client = self._c()
        try:
            await asyncio.to_thread(
                client.put_object, Bucket=self.cfg.s3_bucket, Key=key, Body=data, ContentType=content_type,
            )
        except Exception as exc:
            raise AppError("storage.upload_failed", 502) from exc

    async def download_to(self, key: str, path: str) -> None:
        client = self._c()
        try:
            await asyncio.to_thread(client.download_file, self.cfg.s3_bucket, key, path)
        except Exception as exc:
            raise AppError("storage.download_failed", 502) from exc

    async def get_bytes(self, key: str, max_bytes: int) -> bytes:
        client = self._c()

        def _get() -> bytes:
            obj = client.get_object(Bucket=self.cfg.s3_bucket, Key=key)
            body = obj["Body"]
            try:
                return body.read(max_bytes + 1)
            finally:
                body.close()

        try:
            data = await asyncio.to_thread(_get)
        except Exception as exc:
            raise AppError("storage.download_failed", 502) from exc
        if len(data) > max_bytes:
            raise AppError("files.too_large", 413, max_mb=max_bytes // (1024 * 1024))
        return data

    def open_body(self, key: str) -> Any:
        """The object's streaming body (sync; call from a worker thread). Close it when done."""
        try:
            return self._c().get_object(Bucket=self.cfg.s3_bucket, Key=key)["Body"]
        except Exception as exc:
            raise AppError("storage.download_failed", 502) from exc

    async def open_stream(self, key: str) -> Any:
        return await asyncio.to_thread(self.open_body, key)

    async def delete(self, key: str) -> None:
        client = self._c()
        try:
            await asyncio.to_thread(client.delete_object, Bucket=self.cfg.s3_bucket, Key=key)
        except Exception as exc:
            raise AppError("storage.delete_failed", 502) from exc

    async def presigned_get(self, key: str, filename: str, expires: int = 300) -> str:
        from urllib.parse import quote

        client = self._c()
        disp = f"attachment; filename*=UTF-8''{quote(filename)}"
        return await asyncio.to_thread(
            client.generate_presigned_url, "get_object",
            Params={"Bucket": self.cfg.s3_bucket, "Key": key, "ResponseContentDisposition": disp},
            ExpiresIn=expires,
        )

    async def ping(self) -> bool:
        if not self.enabled:
            return False
        try:
            await asyncio.to_thread(self._c().head_bucket, Bucket=self.cfg.s3_bucket)
            return True
        except Exception:
            return False
