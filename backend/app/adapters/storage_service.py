"""文件存储适配器。

统一抽象保留原有 ``save/load/delete`` 协议，并新增两个面向大文件的扩展：

* ``save_file(object_name, path, size, timeout_seconds, prefix)``：从磁盘文件流式写入，
  不在 Python 内存中拼装完整文件；
* ``open_stream(storage_id)``：返回可逐块读取的文件对象，供下载端点流式响应。

阻塞 I/O 由模块级固定大小执行器承载，不会为每次请求新建线程池。超时时调用方立即
返回；后台工作线程在发现取消标记后不会把迟到对象提升为最终可见对象，并会清理
暂存对象，避免 MinIO 超时后遗留孤立数据。

LocalDisk 使用“目标目录内临时文件 + fsync + os.replace”实现同目录原子替换。
FakeStorageService 保留原有 ``save/load/delete`` 与计数器接口，供既有测试替身使用。
"""

from __future__ import annotations

import io
import logging
import os
import shutil
import tempfile
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
from dataclasses import dataclass
from typing import (
    Any,
    BinaryIO,
    Callable,
    ContextManager,
    Dict,
    Iterator,
    Optional,
    Protocol,
    TypeVar,
    runtime_checkable,
)

from app.core.errors import ErrorCode

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "FakeStorageService",
    "LocalDiskStorageService",
    "MinioStorageService",
    "ObjectWriter",
    "StorageResult",
    "StorageService",
]

logger = logging.getLogger(__name__)
DEFAULT_TIMEOUT_SECONDS = 30
_T = TypeVar("_T")


def _remove_file_quietly(path: str) -> bool:
    """删除本地临时/取消对象；返回是否已不存在或删除成功。"""
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return True
    except OSError as exc:
        logger.warning("LocalDisk 临时对象清理失败：kind=%s reason=%s", "file", type(exc).__name__)
        return False


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


# 固定上限；超时后仍在执行的线程数量不会超过该值。
_STORAGE_IO_CONCURRENCY = _env_int("STORAGE_IO_CONCURRENCY", 4)
_STORAGE_EXECUTOR = ThreadPoolExecutor(
    max_workers=_STORAGE_IO_CONCURRENCY,
    thread_name_prefix="storage-io",
)


@dataclass(frozen=True)
class StorageResult:
    """不可变的存储保存结果。"""

    ok: bool
    storage_id: Optional[str] = None
    error_code: Optional[ErrorCode] = None

    def __post_init__(self) -> None:
        if self.ok:
            if not self.storage_id:
                raise ValueError("成功的 StorageResult 必须携带 storage_id")
            if self.error_code is not None:
                raise ValueError("成功的 StorageResult 不应携带 error_code")
        else:
            if self.error_code is None:
                raise ValueError("失败的 StorageResult 必须携带 error_code")
            if self.storage_id is not None:
                raise ValueError("失败的 StorageResult 不应携带 storage_id")

    @classmethod
    def success(cls, storage_id: str) -> "StorageResult":
        return cls(ok=True, storage_id=storage_id, error_code=None)

    @classmethod
    def timeout(cls) -> "StorageResult":
        return cls(ok=False, storage_id=None, error_code=ErrorCode.STORAGE_TIMEOUT)

    @classmethod
    def failed(cls) -> "StorageResult":
        return cls(ok=False, storage_id=None, error_code=ErrorCode.STORAGE_FAILED)


@dataclass
class ObjectWriter:
    """Small binary writer exposed by atomic streaming storage adapters.

    ``storage_id`` is assigned only after the context manager successfully commits
    the object.  A caller therefore cannot mistake a failed/cancelled upload for a
    published archive package.
    """

    raw: BinaryIO
    storage_id: Optional[str] = None
    bytes_written: int = 0

    def write(self, data: bytes) -> int:
        written = self.raw.write(data)
        if written:
            self.bytes_written += int(written)
        return int(written)

    def tell(self) -> int:
        tell = getattr(self.raw, "tell", None)
        if callable(tell):
            try:
                return int(tell())
            except Exception:
                pass
        return self.bytes_written

    def flush(self) -> None:
        flush = getattr(self.raw, "flush", None)
        if callable(flush):
            flush()

    def seekable(self) -> bool:
        checker = getattr(self.raw, "seekable", None)
        return bool(checker()) if callable(checker) else False

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        seeker = getattr(self.raw, "seek", None)
        if not callable(seeker):
            raise OSError("stream is not seekable")
        return int(seeker(offset, whence))

    @property
    def closed(self) -> bool:
        return bool(getattr(self.raw, "closed", False))


@runtime_checkable
class StorageService(Protocol):
    """存储服务协议；历史实现只需实现 save/load/delete 即可继续工作。"""

    def save(
        self,
        object_name: str,
        data: bytes,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        prefix: Optional[str] = None,
    ) -> StorageResult: ...

    def load(self, storage_id: str) -> Optional[bytes]: ...

    def delete(self, storage_id: str) -> bool | None: ...

    def save_file(
        self,
        object_name: str,
        path: str,
        size: int,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        prefix: Optional[str] = None,
    ) -> StorageResult: ...

    def open_stream(self, storage_id: str) -> Optional[BinaryIO]: ...

    def object_size(self, storage_id: str) -> Optional[int]: ...

    def available_bytes(self) -> Optional[int]: ...

    def open_writer(
        self,
        object_name: str,
        *,
        prefix: Optional[str] = None,
        content_type: str = "application/octet-stream",
    ) -> ContextManager[ObjectWriter]: ...


def _sanitize_segment(segment: str) -> str:
    text = (segment or "").strip().replace("/", "_").replace("\\", "_")
    for bad in ('\0', ':', '*', '?', '"', '<', '>', '|', '\n', '\r', '\t'):
        text = text.replace(bad, "_")
    text = text.strip(". ")
    return text or "_"


def _generate_object_key(object_name: str, prefix: Optional[str] = None) -> str:
    safe_name = (object_name or "file").strip().replace("/", "_").replace("\\", "_")
    key = f"{uuid.uuid4().hex}-{safe_name}"
    if prefix:
        segments = [_sanitize_segment(s) for s in str(prefix).split("/") if s.strip()]
        if segments:
            key = "/".join(segments) + "/" + key
    return key


def _parse_endpoint(raw: str) -> tuple[str, Optional[bool]]:
    value = (raw or "").strip()
    secure: Optional[bool] = None
    if value.lower().startswith("https://"):
        value = value[len("https://") :]
        secure = True
    elif value.lower().startswith("http://"):
        value = value[len("http://") :]
        secure = False
    value = value.split("/", 1)[0].strip("/")
    return value, secure


def _run_with_timeout(
    operation: Callable[[threading.Event], _T],
    timeout_seconds: float,
) -> tuple[Optional[_T], Optional[ErrorCode]]:
    """在有界执行器中运行操作；超时返回取消标记而不再等待工作线程。"""
    cancel = threading.Event()
    future: Future[_T] = _STORAGE_EXECUTOR.submit(operation, cancel)
    try:
        return future.result(timeout=max(0.001, float(timeout_seconds))), None
    except FuturesTimeoutError:
        cancel.set()
        future.cancel()
        return None, ErrorCode.STORAGE_TIMEOUT
    except Exception:
        cancel.set()
        return None, ErrorCode.STORAGE_FAILED


class _PipeWriter:
    """Writable end of an OS pipe consumed by the MinIO uploader thread."""

    def __init__(self, fd: int) -> None:
        self._fd: Optional[int] = fd

    def write(self, data: bytes) -> int:
        if self._fd is None:
            raise ValueError("write to closed storage stream")
        view = memoryview(data)
        total = 0
        while total < len(view):
            written = os.write(self._fd, view[total:])
            if written <= 0:
                raise OSError("storage stream write returned no progress")
            total += written
        return len(data)

    def tell(self) -> int:
        raise OSError("tell unavailable on streaming pipe")

    def flush(self) -> None:
        return None

    def seekable(self) -> bool:
        return False

    def close(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            os.close(fd)
        except OSError:
            pass

    @property
    def closed(self) -> bool:
        return self._fd is None


class _PipeReader:
    def __init__(self, fd: int) -> None:
        self._fd: Optional[int] = fd

    def read(self, size: int = -1) -> bytes:
        if self._fd is None:
            return b""
        try:
            return os.read(self._fd, size)
        except OSError:
            return b""

    def close(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            os.close(fd)
        except OSError:
            pass


class _MinioResponseStream:
    """包装 MinIO GET 响应，统一 close 时释放连接。"""

    def __init__(self, response: object) -> None:
        self._response = response

    def read(self, size: int = -1) -> bytes:
        return self._response.read(size)  # type: ignore[attr-defined]

    def close(self) -> None:
        try:
            self._response.close()  # type: ignore[attr-defined]
        finally:
            release = getattr(self._response, "release_conn", None)
            if callable(release):
                release()

    @property
    def closed(self) -> bool:
        return False


class MinioStorageService:
    """MinIO 实现：上传先写内部 staging key，成功后复制到最终 key。"""

    def __init__(
        self,
        endpoint: Optional[str] = None,
        access_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        bucket: Optional[str] = None,
        secure: Optional[bool] = None,
        region: Optional[str] = None,
    ) -> None:
        raw_endpoint = endpoint or os.getenv("MINIO_ENDPOINT", "localhost:9000")
        parsed_endpoint, inferred_secure = _parse_endpoint(raw_endpoint)
        self.endpoint = parsed_endpoint
        self.access_key = access_key or os.getenv("MINIO_ACCESS_KEY", "minioadmin")
        self.secret_key = secret_key or os.getenv("MINIO_SECRET_KEY", "minioadmin")
        self.bucket = bucket or os.getenv("MINIO_BUCKET", "homework")
        self.region = region or os.getenv("MINIO_REGION") or None
        if secure is not None:
            self.secure = secure
        elif inferred_secure is not None:
            self.secure = inferred_secure
        else:
            self.secure = os.getenv("MINIO_SECURE", "false").strip().lower() in {
                "true",
                "1",
                "yes",
            }
        try:
            self.network_timeout = float(
                os.getenv("MINIO_NETWORK_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS))
            )
        except (TypeError, ValueError):
            self.network_timeout = float(DEFAULT_TIMEOUT_SECONDS)
        self._client = None

    def _get_client(self):
        """懒加载客户端，并为真实网络请求设置连接/读取超时。"""
        if self._client is None:
            import urllib3
            from minio import Minio

            http_client = urllib3.PoolManager(
                timeout=urllib3.Timeout(
                    connect=self.network_timeout,
                    read=self.network_timeout,
                ),
                retries=False,
            )
            self._client = Minio(
                self.endpoint,
                access_key=self.access_key,
                secret_key=self.secret_key,
                secure=self.secure,
                region=self.region,
                http_client=http_client,
            )
        return self._client

    def _ensure_bucket(self, client: object) -> None:
        if not client.bucket_exists(self.bucket):  # type: ignore[attr-defined]
            client.make_bucket(self.bucket)  # type: ignore[attr-defined]

    def _put(self, object_key: str, data: bytes) -> None:
        """保留原有字节写入内部方法，供旧测试与兼容调用观察。"""
        client = self._get_client()
        self._ensure_bucket(client)
        client.put_object(
            self.bucket,
            object_key,
            io.BytesIO(data),
            length=len(data),
        )

    def _put_path(self, object_key: str, path: str, size: int) -> None:
        client = self._get_client()
        self._ensure_bucket(client)
        with open(path, "rb") as source:
            client.put_object(
                self.bucket,
                object_key,
                source,
                length=size,
            )

    def _copy_to_final(self, client: object, staging_key: str, final_key: str) -> None:
        from minio.commonconfig import CopySource

        client.copy_object(  # type: ignore[attr-defined]
            self.bucket,
            final_key,
            CopySource(self.bucket, staging_key),
        )

    def _remove_if_present(self, client: object, object_key: str) -> None:
        try:
            client.remove_object(self.bucket, object_key)  # type: ignore[attr-defined]
        except Exception as exc:
            logger.warning(
                "MinIO 暂存/迟到对象清理失败：bucket=%s kind=%s reason=%s",
                self.bucket,
                "staging" if object_key.startswith(".staging/") else "promoted",
                type(exc).__name__,
            )

    def _store_bytes_guarded(
        self, final_key: str, data: bytes, cancel: threading.Event
    ) -> None:
        staging_key = f".staging/{uuid.uuid4().hex}"
        client = self._get_client()
        promoted = False
        try:
            if cancel.is_set():
                return
            self._ensure_bucket(client)
            client.put_object(
                self.bucket,
                staging_key,
                io.BytesIO(data),
                length=len(data),
            )
            if cancel.is_set():
                return
            self._copy_to_final(client, staging_key, final_key)
            promoted = True
            if cancel.is_set():
                self._remove_if_present(client, final_key)
                promoted = False
        finally:
            self._remove_if_present(client, staging_key)
            if cancel.is_set() and promoted:
                self._remove_if_present(client, final_key)

    def _store_path_guarded(
        self, final_key: str, path: str, size: int, cancel: threading.Event
    ) -> None:
        staging_key = f".staging/{uuid.uuid4().hex}"
        client = self._get_client()
        promoted = False
        try:
            if cancel.is_set():
                return
            self._ensure_bucket(client)
            with open(path, "rb") as source:
                client.put_object(
                    self.bucket,
                    staging_key,
                    source,
                    length=size,
                )
            if cancel.is_set():
                return
            self._copy_to_final(client, staging_key, final_key)
            promoted = True
            if cancel.is_set():
                self._remove_if_present(client, final_key)
                promoted = False
        finally:
            self._remove_if_present(client, staging_key)
            if cancel.is_set() and promoted:
                self._remove_if_present(client, final_key)

    def save(
        self,
        object_name: str,
        data: bytes,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        prefix: Optional[str] = None,
    ) -> StorageResult:
        object_key = _generate_object_key(object_name, prefix)
        _, error = _run_with_timeout(
            lambda cancel: self._store_bytes_guarded(object_key, data, cancel),
            timeout_seconds,
        )
        if error is ErrorCode.STORAGE_TIMEOUT:
            logger.warning(
                "MinIO 保存超时：endpoint=%s bucket=%s timeout=%ss",
                self.endpoint,
                self.bucket,
                timeout_seconds,
            )
            return StorageResult.timeout()
        if error is not None:
            logger.error(
                "MinIO 保存失败：endpoint=%s bucket=%s",
                self.endpoint,
                self.bucket,
            )
            return StorageResult.failed()
        return StorageResult.success(object_key)

    def save_file(
        self,
        object_name: str,
        path: str,
        size: int,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        prefix: Optional[str] = None,
    ) -> StorageResult:
        object_key = _generate_object_key(object_name, prefix)
        _, error = _run_with_timeout(
            lambda cancel: self._store_path_guarded(object_key, path, size, cancel),
            timeout_seconds,
        )
        if error is ErrorCode.STORAGE_TIMEOUT:
            logger.warning(
                "MinIO 文件流保存超时：bucket=%s timeout=%ss",
                self.bucket,
                timeout_seconds,
            )
            return StorageResult.timeout()
        if error is not None:
            logger.error("MinIO 文件流保存失败：bucket=%s", self.bucket)
            return StorageResult.failed()
        return StorageResult.success(object_key)

    def open_stream(
        self, storage_id: str, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    ) -> Optional[BinaryIO]:
        def get(cancel: threading.Event) -> Optional[BinaryIO]:
            response = self._get_client().get_object(self.bucket, storage_id)
            stream = _MinioResponseStream(response)
            if cancel.is_set():
                stream.close()
                return None
            return stream  # type: ignore[return-value]

        result, error = _run_with_timeout(get, timeout_seconds)
        return result if error is None else None

    def load(self, storage_id: str) -> Optional[bytes]:
        stream = self.open_stream(storage_id)
        if stream is None:
            return None
        try:
            return stream.read()
        except Exception:
            return None
        finally:
            stream.close()

    def object_size(
        self, storage_id: str, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    ) -> Optional[int]:
        """Read exact object length without downloading it."""

        def stat_object(_cancel: threading.Event) -> int:
            info = self._get_client().stat_object(self.bucket, storage_id)
            size = getattr(info, "size", None)
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise ValueError("object stat returned invalid size")
            return int(size)

        result, error = _run_with_timeout(stat_object, timeout_seconds)
        return result if error is None else None

    def delete(self, storage_id: str) -> bool:
        def remove(_cancel: threading.Event) -> None:
            self._get_client().remove_object(self.bucket, storage_id)

        _, error = _run_with_timeout(remove, DEFAULT_TIMEOUT_SECONDS)
        return error is None

    def available_bytes(self) -> Optional[int]:
        """MinIO 不暴露可靠的服务端剩余容量；容量上限由归档服务配置控制。"""

        return None

    @contextmanager
    def open_writer(
        self,
        object_name: str,
        *,
        prefix: Optional[str] = None,
        content_type: str = "application/octet-stream",
    ) -> Iterator[ObjectWriter]:
        """Stream an unknown-length object to staging, then atomically publish it.

        A dedicated uploader consumes an OS pipe while the caller writes the ZIP.
        Python therefore does not need a second complete local copy.  The object is
        copied from the private staging key to the unique final key only after the
        producer closes normally and MinIO completed the multipart upload.
        """

        final_key = _generate_object_key(object_name, prefix)
        staging_key = f".staging/{uuid.uuid4().hex}"
        read_fd, write_fd = os.pipe()
        reader = _PipeReader(read_fd)
        writer = ObjectWriter(_PipeWriter(write_fd))
        upload_errors: list[BaseException] = []
        upload_done = threading.Event()

        def cleanup_key(key: str) -> None:
            try:
                self._remove_if_present(self._get_client(), key)
            except Exception:
                pass

        def upload() -> None:
            try:
                client = self._get_client()
                self._ensure_bucket(client)
                client.put_object(
                    self.bucket,
                    staging_key,
                    reader,
                    length=-1,
                    content_type=content_type or "application/octet-stream",
                    part_size=8 * 1024 * 1024,
                    num_parallel_uploads=1,
                )
            except BaseException as exc:  # surfaced after producer closes
                upload_errors.append(exc)
            finally:
                reader.close()
                upload_done.set()

        thread = threading.Thread(
            target=upload,
            name="minio-stream-upload",
            daemon=True,
        )
        thread.start()
        try:
            yield writer
        except BaseException:
            writer.raw.close()
            upload_done.wait(timeout=max(1.0, self.network_timeout * 6))
            cleanup_key(staging_key)
            raise
        else:
            writer.raw.close()
            upload_done.wait(timeout=max(1.0, self.network_timeout * 6))
            if upload_errors:
                cleanup_key(staging_key)
                raise OSError("MinIO 流式归档上传失败") from upload_errors[0]
            if not upload_done.is_set():
                cleanup_key(staging_key)
                raise TimeoutError("MinIO 流式归档上传超时")
            try:
                client = self._get_client()
                self._copy_to_final(client, staging_key, final_key)
                writer.storage_id = final_key
            except BaseException:
                cleanup_key(final_key)
                raise
            finally:
                cleanup_key(staging_key)


class FakeStorageService:
    """历史兼容的内存存储替身。"""

    def __init__(self, fail: bool = False, timeout: bool = False) -> None:
        self.fail = fail
        self.timeout = timeout
        self.objects: Dict[str, bytes] = {}
        self.save_call_count = 0

    def set_mode(self, *, fail: bool = False, timeout: bool = False) -> None:
        self.fail = fail
        self.timeout = timeout

    def save(
        self,
        object_name: str,
        data: bytes,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        prefix: Optional[str] = None,
    ) -> StorageResult:
        self.save_call_count += 1
        if self.timeout:
            return StorageResult.timeout()
        if self.fail:
            return StorageResult.failed()
        storage_id = _generate_object_key(object_name, prefix)
        while storage_id in self.objects:
            storage_id = _generate_object_key(object_name, prefix)
        self.objects[storage_id] = data
        return StorageResult.success(storage_id)

    def save_file(
        self,
        object_name: str,
        path: str,
        size: int,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        prefix: Optional[str] = None,
    ) -> StorageResult:
        with open(path, "rb") as source:
            data = source.read(size)
        return self.save(
            object_name,
            data,
            timeout_seconds=timeout_seconds,
            prefix=prefix,
        )

    def load(self, storage_id: str) -> Optional[bytes]:
        return self.objects.get(storage_id)

    def open_stream(self, storage_id: str) -> Optional[BinaryIO]:
        data = self.objects.get(storage_id)
        return io.BytesIO(data) if data is not None else None

    def object_size(self, storage_id: str) -> Optional[int]:
        data = self.objects.get(storage_id)
        return len(data) if data is not None else None

    def iter_file(self, storage_id: str, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
        stream = self.open_stream(storage_id)
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            stream.close()

    def delete(self, storage_id: str) -> bool:
        if storage_id not in self.objects:
            return True
        self.objects.pop(storage_id)
        return True

    def available_bytes(self) -> Optional[int]:
        return None

    @contextmanager
    def open_writer(
        self,
        object_name: str,
        *,
        prefix: Optional[str] = None,
        content_type: str = "application/octet-stream",
    ) -> Iterator[ObjectWriter]:
        del content_type
        buffer = io.BytesIO()
        writer = ObjectWriter(buffer)
        yield writer
        storage_id = _generate_object_key(object_name, prefix)
        while storage_id in self.objects:
            storage_id = _generate_object_key(object_name, prefix)
        data = buffer.getvalue()
        self.objects[storage_id] = data
        writer.storage_id = storage_id


class LocalDiskStorageService:
    """本地磁盘实现：同目录临时文件、fsync、os.replace 原子落盘。"""

    def __init__(self, base_dir: Optional[str] = None) -> None:
        resolved = base_dir or os.getenv("STORAGE_DIR") or os.path.join(os.getcwd(), "uploaded_files")
        self.base_dir = os.path.abspath(resolved)
        os.makedirs(self.base_dir, exist_ok=True)

    def path_for(self, storage_id: str) -> str:
        raw_segments = str(storage_id).replace("\\", "/").split("/")
        safe_segments = []
        for seg in raw_segments:
            seg = seg.strip()
            if not seg or seg in (".", ".."):
                continue
            safe_segments.append(os.path.basename(seg))
        if not safe_segments:
            safe_segments = ["file"]
        candidate = os.path.abspath(os.path.join(self.base_dir, *safe_segments))
        if os.path.commonpath([candidate, self.base_dir]) != self.base_dir:
            candidate = os.path.join(self.base_dir, safe_segments[-1])
        return candidate

    def _atomic_copy_guarded(
        self, source: BinaryIO, destination: str, cancel: threading.Event
    ) -> None:
        directory = os.path.dirname(destination)
        os.makedirs(directory, exist_ok=True)
        temp_path = ""
        replaced = False
        try:
            fd, temp_path = tempfile.mkstemp(prefix=".upload-", suffix=".tmp", dir=directory)
            with os.fdopen(fd, "wb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
                target.flush()
                os.fsync(target.fileno())
            if cancel.is_set():
                return
            os.replace(temp_path, destination)
            replaced = True
            try:
                directory_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                # 目录 fsync 在部分文件系统不支持；文件本身已原子替换并完成 fsync。
                pass
            if cancel.is_set():
                if _remove_file_quietly(destination):
                    replaced = False
        finally:
            if temp_path:
                _remove_file_quietly(temp_path)
            if cancel.is_set() and replaced:
                _remove_file_quietly(destination)

    def _save_bytes_guarded(self, storage_id: str, data: bytes, cancel: threading.Event) -> None:
        with io.BytesIO(data) as source:
            self._atomic_copy_guarded(source, self.path_for(storage_id), cancel)

    def save(
        self,
        object_name: str,
        data: bytes,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        prefix: Optional[str] = None,
    ) -> StorageResult:
        storage_id = _generate_object_key(object_name, prefix)
        _, error = _run_with_timeout(
            lambda cancel: self._save_bytes_guarded(storage_id, data, cancel),
            timeout_seconds,
        )
        if error is ErrorCode.STORAGE_TIMEOUT:
            return StorageResult.timeout()
        if error is not None:
            return StorageResult.failed()
        return StorageResult.success(storage_id)

    def save_file(
        self,
        object_name: str,
        path: str,
        size: int,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        prefix: Optional[str] = None,
    ) -> StorageResult:
        storage_id = _generate_object_key(object_name, prefix)
        destination = self.path_for(storage_id)

        def copy(cancel: threading.Event) -> None:
            with open(path, "rb") as source:
                self._atomic_copy_guarded(source, destination, cancel)

        _, error = _run_with_timeout(copy, timeout_seconds)
        if error is ErrorCode.STORAGE_TIMEOUT:
            return StorageResult.timeout()
        if error is not None:
            return StorageResult.failed()
        return StorageResult.success(storage_id)

    def open_stream(self, storage_id: str) -> Optional[BinaryIO]:
        path = self.path_for(storage_id)
        if not os.path.isfile(path):
            return None
        try:
            return open(path, "rb")
        except OSError:
            return None

    def load(self, storage_id: str) -> Optional[bytes]:
        stream = self.open_stream(storage_id)
        if stream is None:
            return None
        try:
            return stream.read()
        except Exception:
            return None
        finally:
            stream.close()

    def object_size(self, storage_id: str) -> Optional[int]:
        try:
            size = os.path.getsize(self.path_for(storage_id))
            return int(size) if size >= 0 else None
        except OSError:
            return None

    def delete(self, storage_id: str) -> bool:
        path = self.path_for(storage_id)
        try:
            if os.path.isfile(path):
                os.remove(path)
            return True
        except OSError:
            return False

    def available_bytes(self) -> Optional[int]:
        """返回本地存储所在文件系统的剩余字节数，用于归档峰值容量检查。"""

        try:
            return int(shutil.disk_usage(self.base_dir).free)
        except OSError:
            return None

    @contextmanager
    def open_writer(
        self,
        object_name: str,
        *,
        prefix: Optional[str] = None,
        content_type: str = "application/octet-stream",
    ) -> Iterator[ObjectWriter]:
        del content_type
        storage_id = _generate_object_key(object_name, prefix)
        destination = self.path_for(storage_id)
        directory = os.path.dirname(destination)
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(
            prefix=".upload-",
            suffix=".tmp",
            dir=directory,
        )
        raw = os.fdopen(fd, "w+b")
        writer = ObjectWriter(raw)
        committed = False
        try:
            yield writer
            raw.flush()
            os.fsync(raw.fileno())
            os.replace(temporary, destination)
            committed = True
            try:
                directory_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass
            writer.storage_id = storage_id
        finally:
            try:
                raw.close()
            except Exception:
                pass
            if not committed:
                _remove_file_quietly(temporary)
