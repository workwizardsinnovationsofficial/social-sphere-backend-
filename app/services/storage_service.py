import asyncio
import hashlib
import io
import uuid
from typing import Any

import boto3
import httpx
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError
from PIL import Image

from app.core.config import Settings, get_settings
from app.core.constants import ErrorCode
from app.core.exceptions import ExternalProviderException


class R2StorageService:
    """Private Cloudflare R2 object storage service via S3-compatible Boto3 API."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._client: BaseClient | None = None

    def is_configured(self) -> bool:
        return self.settings.r2_configured

    def ensure_configured(self) -> None:
        if not self.is_configured():
            raise ExternalProviderException(
                message="Cloudflare R2 storage is not configured.",
                code=ErrorCode.PROVIDER_UNCONFIGURED,
                status_code=503,
            )

    def _get_client(self) -> BaseClient:
        self.ensure_configured()
        if self._client is None:
            self._client = boto3.client(
                "s3",
                endpoint_url=self.settings.R2_ENDPOINT_URL,
                aws_access_key_id=self.settings.R2_ACCESS_KEY,
                aws_secret_access_key=self.settings.R2_SECRET_KEY,
                region_name="auto",
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                    retries={"max_attempts": 3},
                ),
            )
        return self._client

    def create_presigned_put_url_sync(
        self,
        *,
        object_key: str,
        content_type: str,
        expires_in: int | None = None,
    ) -> str:
        client = self._get_client()
        ttl = expires_in or self.settings.R2_PRESIGN_UPLOAD_EXPIRE_SECONDS
        return str(
            client.generate_presigned_url(
                "put_object",
                Params={
                    "Bucket": self.settings.R2_BUCKET,
                    "Key": object_key,
                    "ContentType": content_type,
                },
                ExpiresIn=ttl,
            )
        )

    async def create_presigned_put_url(
        self, *, object_key: str, content_type: str, expires_in: int | None = None
    ) -> str:
        return await asyncio.to_thread(
            self.create_presigned_put_url_sync,
            object_key=object_key,
            content_type=content_type,
            expires_in=expires_in,
        )

    def create_multipart_upload_sync(self, *, object_key: str, content_type: str) -> str:
        client = self._get_client()
        resp = client.create_multipart_upload(
            Bucket=self.settings.R2_BUCKET,
            Key=object_key,
            ContentType=content_type,
        )
        return str(resp["UploadId"])

    async def create_multipart_upload(self, *, object_key: str, content_type: str) -> str:
        return await asyncio.to_thread(
            self.create_multipart_upload_sync,
            object_key=object_key,
            content_type=content_type,
        )

    def create_presigned_part_urls_sync(
        self,
        *,
        object_key: str,
        upload_id: str,
        part_count: int,
        expires_in: int | None = None,
    ) -> list[dict[str, Any]]:
        client = self._get_client()
        ttl = expires_in or self.settings.R2_PRESIGN_UPLOAD_EXPIRE_SECONDS
        urls = []
        for part_num in range(1, part_count + 1):
            url = client.generate_presigned_url(
                "upload_part",
                Params={
                    "Bucket": self.settings.R2_BUCKET,
                    "Key": object_key,
                    "UploadId": upload_id,
                    "PartNumber": part_num,
                },
                ExpiresIn=ttl,
            )
            urls.append({"part_number": part_num, "upload_url": url})
        return urls

    async def create_presigned_part_urls(
        self,
        *,
        object_key: str,
        upload_id: str,
        part_count: int,
        expires_in: int | None = None,
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self.create_presigned_part_urls_sync,
            object_key=object_key,
            upload_id=upload_id,
            part_count=part_count,
            expires_in=expires_in,
        )

    def complete_multipart_upload_sync(
        self, *, object_key: str, upload_id: str, parts: list[dict[str, Any]]
    ) -> None:
        client = self._get_client()
        formatted = [{"PartNumber": int(p["part_number"]), "ETag": p["etag"]} for p in parts]
        client.complete_multipart_upload(
            Bucket=self.settings.R2_BUCKET,
            Key=object_key,
            UploadId=upload_id,
            MultipartUpload={"Parts": formatted},
        )

    async def complete_multipart_upload(
        self, *, object_key: str, upload_id: str, parts: list[dict[str, Any]]
    ) -> None:
        await asyncio.to_thread(
            self.complete_multipart_upload_sync,
            object_key=object_key,
            upload_id=upload_id,
            parts=parts,
        )

    def create_presigned_get_url_sync(
        self, *, object_key: str, expires_in: int | None = None
    ) -> str:
        client = self._get_client()
        ttl = expires_in or self.settings.R2_PRESIGN_DOWNLOAD_EXPIRE_SECONDS
        return str(
            client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.settings.R2_BUCKET, "Key": object_key},
                ExpiresIn=ttl,
            )
        )

    async def create_presigned_get_url(
        self, *, object_key: str, expires_in: int | None = None
    ) -> str:
        return await asyncio.to_thread(
            self.create_presigned_get_url_sync,
            object_key=object_key,
            expires_in=expires_in,
        )

    def head_object_sync(self, object_key: str) -> dict[str, Any]:
        client = self._get_client()
        try:
            return dict(client.head_object(Bucket=self.settings.R2_BUCKET, Key=object_key))
        except ClientError as exc:
            raise ExternalProviderException(
                message="Uploaded media object not found in storage.",
                status_code=404,
            ) from exc

    async def head_object(self, object_key: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.head_object_sync, object_key)

    def get_object_bytes_sync(self, object_key: str, *, byte_range: str | None = None) -> bytes:
        client = self._get_client()
        kwargs: dict[str, Any] = {"Bucket": self.settings.R2_BUCKET, "Key": object_key}
        if byte_range:
            kwargs["Range"] = byte_range
        resp = client.get_object(**kwargs)
        return bytes(resp["Body"].read())

    async def get_object_bytes(self, object_key: str, *, byte_range: str | None = None) -> bytes:
        return await asyncio.to_thread(
            self.get_object_bytes_sync, object_key, byte_range=byte_range
        )

    def put_object_bytes_sync(self, *, object_key: str, data: bytes, content_type: str) -> None:
        client = self._get_client()
        client.put_object(
            Bucket=self.settings.R2_BUCKET,
            Key=object_key,
            Body=data,
            ContentType=content_type,
        )

    async def put_object_bytes(self, *, object_key: str, data: bytes, content_type: str) -> None:
        await asyncio.to_thread(
            self.put_object_bytes_sync,
            object_key=object_key,
            data=data,
            content_type=content_type,
        )

    def upload_file_sync(self, *, file_path: str, object_key: str, content_type: str) -> None:
        client = self._get_client()
        client.upload_file(
            Filename=file_path,
            Bucket=self.settings.R2_BUCKET,
            Key=object_key,
            ExtraArgs={"ContentType": content_type},
        )

    async def upload_file(self, *, file_path: str, object_key: str, content_type: str) -> None:
        await asyncio.to_thread(
            self.upload_file_sync,
            file_path=file_path,
            object_key=object_key,
            content_type=content_type,
        )

    def delete_object_sync(self, object_key: str) -> None:
        client = self._get_client()
        client.delete_object(Bucket=self.settings.R2_BUCKET, Key=object_key)

    async def delete_object(self, object_key: str) -> None:
        await asyncio.to_thread(self.delete_object_sync, object_key)

    def head_bucket_sync(self) -> dict[str, Any]:
        client = self._get_client()
        try:
            client.head_bucket(Bucket=self.settings.R2_BUCKET)
        except ClientError as exc:
            err_code = str(exc.response.get("Error", {}).get("Code", "R2Error"))
            raise ExternalProviderException(
                message=f"Cloudflare R2 bucket check failed ({err_code}).",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=502,
            ) from exc
        return {"reachable": True, "bucket": self.settings.R2_BUCKET}

    async def head_bucket(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.head_bucket_sync)

    def get_bucket_cors_sync(self) -> dict[str, Any]:
        client = self._get_client()
        try:
            resp = client.get_bucket_cors(Bucket=self.settings.R2_BUCKET)
            rules = resp.get("CORSRules", [])
            return {"configured": bool(rules), "rules": rules}
        except ClientError as exc:
            err_code = str(exc.response.get("Error", {}).get("Code", ""))
            if "NoSuchCORSConfiguration" in err_code or "NotImplemented" in err_code:
                return {"configured": False, "rules": [], "reason": err_code}
            return {"configured": False, "rules": [], "reason": err_code or "cors_check_failed"}

    async def get_bucket_cors(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_bucket_cors_sync)

    async def run_diagnostic_roundtrip(self) -> dict[str, Any]:
        """Run a non-destructive sample PNG presigned upload -> head -> download -> delete probe."""
        self.ensure_configured()
        img = Image.new("RGB", (8, 8), color=(37, 99, 235))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        sample_bytes = buf.getvalue()
        expected_sha = hashlib.sha256(sample_bytes).hexdigest()

        bucket_info = await self.head_bucket()
        cors_info = await self.get_bucket_cors()

        probe_key = f"diagnostics/r2_probe_{uuid.uuid4().hex}.png"
        put_url = await self.create_presigned_put_url(
            object_key=probe_key, content_type="image/png", expires_in=120
        )
        uploaded_ok = False
        head_meta: dict[str, Any] = {}
        downloaded_sha = ""
        cleaned_up = False

        try:
            async with httpx.AsyncClient(timeout=20.0, trust_env=False) as http:
                put_resp = await http.put(
                    put_url,
                    content=sample_bytes,
                    headers={"Content-Type": "image/png"},
                )
                put_resp.raise_for_status()
                uploaded_ok = True

                head_raw = await self.head_object(probe_key)
                head_meta = {
                    "content_length": int(head_raw.get("ContentLength", 0)),
                    "content_type": head_raw.get("ContentType"),
                }

                get_url = await self.create_presigned_get_url(
                    object_key=probe_key, expires_in=120
                )
                get_resp = await http.get(get_url)
                get_resp.raise_for_status()
                downloaded_sha = hashlib.sha256(get_resp.content).hexdigest()
        finally:
            if uploaded_ok:
                await self.delete_object(probe_key)
                cleaned_up = True

        return {
            "bucket": bucket_info["bucket"],
            "head_bucket_ok": bucket_info["reachable"],
            "cors": cors_info,
            "presigned_put_ok": uploaded_ok,
            "head_object": head_meta,
            "presigned_get_ok": downloaded_sha == expected_sha,
            "size_bytes": len(sample_bytes),
            "temporary_object_deleted": cleaned_up,
        }
