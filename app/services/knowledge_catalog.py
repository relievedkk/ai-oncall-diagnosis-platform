"""Read the shared upload catalog without serving paths, historical blobs or raw logs."""

import hashlib
import io
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.config import config
from app.core.auth import is_path_allowed
from app.core.data_safety import redact_sensitive
from app.services.vector_index_service import manifest_revision, upload_object

KEY = re.compile(r"[0-9a-f]{64}")
MAX_DOCUMENTS = 2500
PREVIEW_LIMIT = 12000
TEMPLATES = {
    "cpu_high_usage.md": "CPU 使用率过高",
    "memory_high_usage.md": "内存使用率过高",
    "disk_high_usage.md": "磁盘空间不足",
    "service_unavailable.md": "服务不可用",
    "slow_response.md": "服务响应缓慢",
}


@dataclass
class Document:
    identity: str
    name: str
    path: Path
    source: str
    size: int
    modified: float
    content_hash: str
    revision: str
    receipt_version: str | None
    template: bool = False

    def summary(self, versions: dict[str, str] | None) -> dict:
        version = versions.get(self.source) if versions is not None else None
        if versions is None:
            status = "unknown"
        elif not version:
            status = "template" if self.template else "pending"
        elif not self.receipt_version:
            status = "legacy"
        elif version != self.receipt_version:
            status = "pending"
        else:
            status = "indexed"
        return {
            "id": self.identity,
            "filename": redact_sensitive(self.name),
            "title": TEMPLATES.get(self.name, "") if self.template else "",
            "format": self.path.suffix[1:].lower(),
            "size": self.size,
            "updated_at": datetime.fromtimestamp(self.modified, UTC),
            "content_hash": self.content_hash,
            "revision": self.revision,
            "index_version": version,
            "status": status,
            "template": self.template,
        }


def _read_record(path: Path) -> bytes:
    if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("Invalid catalog entry")
    with path.open("rb") as stream:
        data = stream.read(8193)
    if len(data) > 8192:
        raise ValueError("Oversized catalog entry")
    return data


def _upload(path: Path) -> Document:
    raw = _read_record(path)
    manifest = json.loads(raw)
    identity = path.stem
    if not isinstance(manifest, dict) or manifest.get("document_id") != identity:
        raise ValueError("Mismatched catalog identity")
    obj = upload_object(path.parent.parent, manifest)
    receipt_version = None
    receipt_file = path.with_suffix(".receipt")
    if receipt_file.exists():
        receipt = json.loads(_read_record(receipt_file))
        if not isinstance(receipt, dict):
            raise ValueError("Invalid index receipt")
        matches = receipt.get("hash") == manifest["content_hash"] and (
            receipt.get("attempt") == manifest.get("attempt")
        )
        receipt_version = receipt.get("version") if matches else "stale"
    return Document(
        identity,
        manifest["filename"],
        obj,
        f"upload:{identity}",
        obj.stat().st_size,
        path.stat().st_mtime,
        manifest["content_hash"],
        manifest_revision(raw),
        receipt_version,
    )


def _template(name: str, identity: str) -> Document | None:
    # Only the five distributed examples can be listed. No enumeration of arbitrary
    # operator-configured source trees or unknown rows in the version ledger.
    path = config.resolve_config_path("aiops-docs") / name
    if not path.is_file() or not is_path_allowed(path):
        return None
    if path.resolve() != path or path.stat().st_nlink != 1 or path.stat().st_size > 512 * 1024:
        return None
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    return Document(
        identity,
        name,
        path,
        path.as_posix(),
        len(data),
        path.stat().st_mtime,
        digest,
        digest,
        None,
        True,
    )


def catalog(root: Path, identity: str | None = None) -> tuple[list[Document], int, bool]:
    if identity is not None and not KEY.fullmatch(identity):
        raise ValueError("Invalid document identifier")
    directory = root.resolve() / ".documents"
    if directory.resolve() != directory:
        raise ValueError("Invalid catalog directory")
    selection = [directory / f"{identity}.json"] if identity else directory.glob("*.json")
    documents: list[Document] = []
    reserved: set[str] = set()
    rejected = 0
    truncated = False
    for number, path in enumerate(selection):
        if number == MAX_DOCUMENTS:
            truncated = True
            break
        if not path.exists() and identity is not None:
            break
        reserved.add(path.stem)
        try:
            if not KEY.fullmatch(path.stem):
                raise ValueError("Invalid catalog key")
            documents.append(_upload(path))
        except (OSError, TypeError, ValueError, KeyError, RecursionError, RuntimeError):
            rejected += 1
    if not truncated:
        for name in TEMPLATES:
            key = hashlib.sha256(name.casefold().encode()).hexdigest()
            if key not in reserved and (not identity or identity == key):
                template = _template(name, key)
                if template:
                    documents.append(template)
    documents.sort(key=lambda doc: (doc.template, -doc.modified, doc.identity))
    return documents, rejected, truncated


def verified_bytes(doc: Document) -> bytes:
    if (
        doc.size > config.max_upload_bytes
        or doc.path.resolve(strict=True) != doc.path
        or doc.path.stat().st_nlink != 1
    ):
        raise ValueError("Invalid document object")
    with doc.path.open("rb") as stream:
        data = stream.read(config.max_upload_bytes + 1)
    if len(data) != doc.size or hashlib.sha256(data).hexdigest() != doc.content_hash:
        raise ValueError("Object digest mismatch")
    return data


def preview(doc: Document) -> dict:
    data = verified_bytes(doc)
    more_pages = False
    suffix = doc.path.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        more_pages = len(reader.pages) > 3
        text = "\n\n".join(page.extract_text() or "" for page in reader.pages[:3])
    elif suffix == ".docx":
        import zipfile

        import docx2txt

        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > 1000 or sum(m.file_size for m in members) > min(
                config.max_archive_uncompressed_bytes, 8 * 1024 * 1024
            ):
                raise ValueError("Document too large for preview")
        text = docx2txt.process(io.BytesIO(data))
    else:
        text = data.decode("utf-8-sig")
    safe = redact_sensitive(text)
    return {"text": safe[:PREVIEW_LIMIT], "truncated": more_pages or len(safe) > PREVIEW_LIMIT}
