import asyncio
import json
from pathlib import Path

import pytest

from docfunnel import mcp_server
from docfunnel.loaders import UnsupportedDocumentError, load_document, register_loader

from helpers import US_RECEIPT


def test_extract_document_tool_returns_json_compatible_data() -> None:
    result = mcp_server.extract_document(US_RECEIPT)
    assert result["document"]["total"] == 29.42
    assert "calls" not in result
    assert isinstance(result["needs_review"], bool)


def test_mcp_server_lists_and_calls_the_tool() -> None:
    pytest.importorskip("mcp")
    from mcp.types import CallToolResult, TextContent, Tool

    server = mcp_server.build_server()

    async def roundtrip() -> tuple[list[Tool], object]:
        tools = await server.list_tools()
        result = await server.call_tool("extract_document", {"text": US_RECEIPT})
        return tools, result

    tools, result = asyncio.run(roundtrip())
    assert [t.name for t in tools] == ["extract_document", "ask_document"]
    assert isinstance(result, CallToolResult)
    content = result.content[0]
    assert isinstance(content, TextContent)
    payload = json.loads(content.text)
    assert payload["document"]["vendor_name"] == "Maple Street Hardware"


CONTRACT = (
    "1. Term\nThis Agreement shall remain in force for 24 months.\n"
    "2. Governing Law\nThis Agreement is governed by the laws of the State of Texas."
)


def test_ask_document_tool_answers_with_verified_citations() -> None:
    result = mcp_server.ask_document("How long is the term of the agreement?", text=CONTRACT)
    assert result["answer"] == "24 months"
    assert result["citations"][0]["valid"] is True
    assert "calls" not in result
    with pytest.raises(ValueError, match="exactly one"):
        mcp_server.ask_document("q")


def test_ask_document_tool_reads_only_the_input_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from docfunnel.config import Settings
    from docfunnel.service import InputPathError

    (tmp_path / "c.txt").write_text(CONTRACT)
    settings = Settings(provider="fake", model="fake-pro", input_dir=tmp_path)
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    result = mcp_server.ask_document("Which law governs the agreement?", path="c.txt")
    assert result["answer"] == "the State of Texas"
    with pytest.raises(InputPathError, match="escapes"):
        mcp_server.ask_document("q", path="../c.txt")


def test_mcp_ask_tool_roundtrip() -> None:
    pytest.importorskip("mcp")
    from mcp.types import CallToolResult, TextContent

    server = mcp_server.build_server()
    arguments = {"question": "Which law governs the agreement?", "text": CONTRACT}
    result = asyncio.run(server.call_tool("ask_document", arguments))
    assert isinstance(result, CallToolResult)
    content = result.content[0]
    assert isinstance(content, TextContent)
    assert json.loads(content.text)["answer"] == "the State of Texas"


def test_text_loader(tmp_path: Path) -> None:
    path = tmp_path / "r.txt"
    path.write_text(US_RECEIPT)
    assert load_document(path) == US_RECEIPT


def test_unknown_suffix_and_custom_loader(tmp_path: Path) -> None:
    path = tmp_path / "r.custom"
    path.write_text("ignored")
    with pytest.raises(UnsupportedDocumentError):
        load_document(path)
    register_loader(".custom", lambda p: "from custom loader")
    assert load_document(path) == "from custom loader"


def test_pdf_loader(tmp_path: Path) -> None:
    pypdf = pytest.importorskip("pypdf")
    path = tmp_path / "blank.pdf"
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with path.open("wb") as handle:
        writer.write(handle)
    with pytest.raises(UnsupportedDocumentError, match="no text found"):
        load_document(path)
