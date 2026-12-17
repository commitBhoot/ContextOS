"""Upload a project's code and design documents to the Meko knowledge base."""
from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from pathlib import Path

from .client import MekoError, ToolCaller
from .sink import scrub

# An allow-list: data folders, tests, drafts and environment notes are never picked up.
INCLUDE = ("README.md", "docs/design/0[1-46-9]*.md", "src/contextos/**/*.py", "src/contextos/**/*.sql",
           "tools/*.py")
MAX_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class Document:
    path: str          # relative to the project
    filename: str
    content: bytes


def collect(root: Path) -> list[Document]:
    """The files to upload, as Markdown with secrets and personal paths removed."""
    documents = []
    for path in sorted({p for pattern in INCLUDE for p in root.glob(pattern) if p.is_file()}):
        relative = path.relative_to(root).as_posix()
        text = scrub(path.read_text(encoding="utf-8", errors="replace"))
        if not text.strip():
            continue
        if path.suffix != ".md":
            # Code is wrapped so it is read as text whatever formats Meko accepts.
            text = f"# {relative}\n\n```{path.suffix[1:]}\n{text}\n```\n"
        content = text.encode("utf-8")
        if len(content) <= MAX_BYTES:
            documents.append(Document(relative, relative.replace("/", "__").removesuffix(".md") + ".md", content))
    return documents


async def upload(caller: ToolCaller, document: Document, *, datapack_id: str, conversation_id: str, post) -> str:
    """Register one file, send it to the returned address, and give back Meko's document key."""
    result = await caller.call("knowledgebase_upload_document", {
        "filename": document.filename,
        "size": len(document.content),
        "content_hash": hashlib.sha256(document.content).hexdigest(),
        "content_head_base64": base64.b64encode(document.content[:3072]).decode(),
        "conversation_id": conversation_id,
        "datapack_id": datapack_id,
    })
    if result.get("error"):
        raise MekoError("TOOL", f"upload of {document.path} was refused")
    address = result.get("url") or result.get("upload_url") or result.get("presigned_url")
    if not isinstance(address, str) or not address.startswith("https://"):
        # Field names only: the values may be signed addresses.
        raise MekoError("TOOL", f"no upload address in the response (fields: {', '.join(sorted(result))})")
    await post(address, result.get("fields"), document)
    return str(result.get("key") or "")


async def send_file(address: str, fields: dict | None, document: Document) -> None:
    """A form POST when Meko supplies form fields, otherwise a PUT of the bytes."""
    import httpx2

    async with httpx2.AsyncClient(timeout=60) as http:
        if fields:
            response = await http.post(address, data=fields, files={"file": (document.filename, document.content)})
        else:
            response = await http.put(address, content=document.content)
    if response.status_code >= 300:
        raise MekoError("TRANSPORT", f"file transfer for {document.path} failed (HTTP {response.status_code})")
