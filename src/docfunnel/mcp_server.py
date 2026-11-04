"""MCP server exposing ``extract_document`` and ``ask_document`` tools (extra ``mcp``).

Run it over stdio for MCP clients (Claude Desktop, IDEs, agents)::

    uv run --extra mcp docfunnel mcp

The tool logic is plain functions (:func:`extract_document`, :func:`ask_document`) so
it can be tested without the SDK installed. ``ask_document`` reads files only inside
``DOCFUNNEL_INPUT_DIR``, like the HTTP API.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from docfunnel.ask import AskOptions, ask
from docfunnel.ask.schema import ContextStrategy
from docfunnel.parse import parse_file, parse_text
from docfunnel.retrieval.search import RetrieverName
from docfunnel.service import get_extractor, get_settings, resolve_input_path

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

TOOL_DESCRIPTION = (
    "Extract structured data (vendor, date, currency, subtotal, tax, total, payment method, "
    "line items) from the text of a receipt or invoice. Returns validated JSON with per-field "
    "confidence, business-rule issues, and a needs_review flag with reasons."
)


ASK_DESCRIPTION = (
    "Answer a question about one document (contract, invoice, report). Give either the "
    "document text or a file path (txt/pdf/image, inside DOCFUNNEL_INPUT_DIR). The answer "
    "comes with citations (chunk id, verbatim quote, page, character span) that are checked "
    "against the document; invalid ones are flagged in review_reasons. context='retrieve' "
    "sends only the top_k most relevant chunks (cheaper); 'full' sends the whole document."
)


def ask_document(
    question: str,
    text: str | None = None,
    path: str | None = None,
    context: ContextStrategy = "retrieve",
    retriever: RetrieverName = "bm25",
    top_k: int = 5,
) -> dict[str, Any]:
    """Answer ``question`` from ``text`` or the file at ``path``, with verified citations."""
    if (text is None) == (path is None):
        raise ValueError("provide exactly one of 'text' or 'path'")
    if path is not None:
        document = parse_file(resolve_input_path(path, get_settings()))
    else:
        document = parse_text((text or "").split("\f"), doc_id="text")
    options = AskOptions(context=context, retriever=retriever, top_k=top_k)
    result = ask(document, question, get_extractor(), options)
    return result.model_dump(mode="json", exclude={"calls"})


def extract_document(text: str) -> dict[str, Any]:
    """Extract a receipt/invoice from raw text and return the result as JSON-compatible data."""
    result = get_extractor().extract(text)
    return result.model_dump(mode="json", exclude={"calls"})


def build_server() -> MCPServer:
    try:
        from mcp.server.mcpserver import MCPServer  # mcp >= 2

        server = MCPServer("docfunnel")
    except ImportError:  # pragma: no cover - mcp 1.x
        try:
            # Checked against the locked mcp 2.x, where this module is an import-time stub.
            from mcp.server.fastmcp import FastMCP  # type: ignore[attr-defined]
        except ImportError as exc:
            raise RuntimeError(
                "the MCP server requires the 'mcp' extra: uv sync --extra mcp"
            ) from exc
        server = FastMCP("docfunnel")  # same constructor and .tool()/.run() API in 1.x
    server.tool(name="extract_document", description=TOOL_DESCRIPTION)(extract_document)
    server.tool(name="ask_document", description=ASK_DESCRIPTION)(ask_document)
    return server


def main() -> None:  # pragma: no cover - blocking stdio loop
    build_server().run()


if __name__ == "__main__":  # pragma: no cover
    main()
