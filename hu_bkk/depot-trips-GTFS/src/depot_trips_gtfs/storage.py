"""Files over HTTP and on S3: downloads, uploads and listings shared by the commands."""

import io
import logging
import zipfile
from collections.abc import Buffer, Iterator
from pathlib import Path
from urllib.parse import urlparse

import boto3
import httpx

logger = logging.getLogger(__name__)

ZIP_READ_BUFFER_BYTES = 64 * 1024


def download_http(url: str, target: Path) -> Path:
    with httpx.stream("GET", url, timeout=300, follow_redirects=True) as response:
        response.raise_for_status()
        with target.open("wb") as file:
            for chunk in response.iter_bytes():
                file.write(chunk)

    return target


def read_zip_member_http(url: str, name: str) -> bytes:
    """One file of a zip on a server that takes Range requests, reading only its central directory and that file."""
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        reader = io.BufferedReader(_HttpRangeReader(client, url), buffer_size=ZIP_READ_BUFFER_BYTES)
        with zipfile.ZipFile(reader) as archive:
            return archive.read(name)


class _HttpRangeReader(io.RawIOBase):
    def __init__(self, client: httpx.Client, url: str) -> None:
        response = client.head(url)
        response.raise_for_status()
        if response.headers.get("Accept-Ranges") != "bytes":
            raise OSError(f"{url} doesn't take Range requests")

        self.client = client
        self.url = url
        self.size = int(response.headers["Content-Length"])
        self.position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        origins = {io.SEEK_SET: 0, io.SEEK_CUR: self.position, io.SEEK_END: self.size}
        self.position = max(0, origins[whence] + offset)

        return self.position

    def readinto(self, buffer: Buffer) -> int:
        view = memoryview(buffer).cast("B")
        if self.position >= self.size or not len(view):
            return 0

        last = min(self.position + len(view), self.size) - 1
        response = self.client.get(self.url, headers={"Range": f"bytes={self.position}-{last}"})
        response.raise_for_status()
        if response.status_code != httpx.codes.PARTIAL_CONTENT:
            raise OSError(f"{self.url} ignored the Range request")

        data = response.content
        view[: len(data)] = data
        self.position += len(data)

        return len(data)


def local_copy(location: str, target: Path) -> Path:
    """The file at `location` as a local path: itself, or downloaded to `target` when it is an s3:// URI."""
    if not location.startswith("s3://"):
        return Path(location)

    bucket, key = split_uri(location)
    boto3.client("s3").download_file(bucket, key, str(target))

    return target


def upload(path: Path, uri: str, content_type: str) -> None:
    bucket, key = split_uri(uri)
    boto3.client("s3").upload_file(str(path), bucket, key, ExtraArgs={"ContentType": content_type})
    logger.info("Uploaded %s to %s", path.name, uri)


def upload_bytes(data: bytes, uri: str, content_type: str) -> None:
    bucket, key = split_uri(uri)
    boto3.client("s3").put_object(Bucket=bucket, Key=key, Body=data, ContentType=content_type)


def read_bytes(uri: str) -> bytes:
    bucket, key = split_uri(uri)

    return boto3.client("s3").get_object(Bucket=bucket, Key=key)["Body"].read()


def list_uris(prefix_uri: str) -> Iterator[str]:
    """Every object's URI under the prefix, in key order."""
    for uri, _ in list_objects(prefix_uri):
        yield uri


def list_objects(prefix_uri: str) -> Iterator[tuple[str, str]]:
    """Every object's URI under the prefix with its ETag, which changes with its content, in key order; folder
    placeholders left out."""
    bucket, prefix = split_uri(prefix_uri)
    pages = boto3.client("s3").get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)

    for page in pages:
        for item in page.get("Contents", []):
            if not item["Key"].endswith("/"):
                yield f"s3://{bucket}/{item['Key']}", item["ETag"]


def split_uri(uri: str) -> tuple[str, str]:
    parsed = urlparse(uri)

    return parsed.netloc, parsed.path.lstrip("/")
