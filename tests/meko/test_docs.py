import asyncio

import pytest

from contextos.meko.client import MekoError
from contextos.meko.docs import collect, upload


def _project(tmp_path):
    fake = "mko_tkn_" + "a1b2c3d4e5" * 4
    files = {"README.md": f"key {fake} at C:\\Users\\alice\\x", "src/contextos/a.py": "x = 1",
             "data/private/real.txt": "secret data", "docs/design/00-env-facts.md": "env"}
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    return collect(tmp_path), fake


def test_only_allowed_files_are_collected_and_cleaned(tmp_path):
    documents, fake = _project(tmp_path)
    assert [d.path for d in documents] == ["README.md", "src/contextos/a.py"]
    text = documents[0].content.decode()
    assert fake not in text and "alice" not in text
    assert documents[1].filename == "src__contextos__a.py.md" and b"```py" in documents[1].content


def test_upload_needs_a_secure_address(tmp_path):
    document = _project(tmp_path)[0][0]

    class Caller:
        async def call(self, name, arguments):
            return {"url": "http://insecure.invalid", "key": "k"}

    async def post(*args):
        raise AssertionError("sent")

    with pytest.raises(MekoError):
        asyncio.run(upload(Caller(), document, datapack_id="dp", conversation_id="c", post=post))
