"""Hospital MCP server: knowledge-base search and static hospital information (public data).

Run standalone: ``python -m app.mcp.servers.hospital_server`` (stdio transport).
"""
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp.server_base import bootstrap_server, ctx, mcp_tool
from app.rag import knowledge_store
from app.rag.retrieval import get_retriever
from app.services import hospital_service
from app.services.doctor_service import DoctorService

mcp = FastMCP("hospital")

Query = Annotated[str, Field(min_length=2, max_length=300, description="Natural-language question")]


@mcp.tool()
@mcp_tool
def search_hospital_faq(auth_token: str, query: Query, top_k: Annotated[int, Field(ge=1, le=8)] = 4) -> dict[str, Any]:
    """Semantic search over approved hospital FAQ documents. Returns chunks with source and confidence."""
    return get_retriever().search(query, doc_type="faq", k=top_k).to_dict()


@mcp.tool()
@mcp_tool
def search_hospital_policy(auth_token: str, query: Query, top_k: Annotated[int, Field(ge=1, le=8)] = 4) -> dict[str, Any]:
    """Semantic search over approved hospital policy documents. Returns chunks with source and confidence."""
    return get_retriever().search(query, doc_type="policy", k=top_k).to_dict()


@mcp.tool()
@mcp_tool
def get_department_information(auth_token: str, department_name: Annotated[str | None, Field(max_length=100)] = None) -> dict[str, Any]:
    """Department details from the hospital database. Omit the name to list all departments."""
    service = DoctorService(ctx().db)
    if department_name:
        return {"departments": [service.department_by_name(department_name).model_dump(mode="json")]}
    return {"departments": [d.model_dump(mode="json") for d in service.departments()]}


@mcp.tool()
@mcp_tool
def get_hospital_hours(auth_token: str, service: Annotated[str | None, Field(max_length=60)] = None) -> dict[str, Any]:
    """Operating and visiting hours."""
    return hospital_service.get_hours(service)


@mcp.tool()
@mcp_tool
def get_hospital_location(auth_token: str) -> dict[str, Any]:
    """Hospital address, landmark, parking and phone numbers."""
    return hospital_service.get_location()


# --------------------------------------------------------------- knowledge-base administration (admin only)
DocType = Annotated[str, Field(pattern="^(faq|policy)$")]


@mcp.tool()
@mcp_tool
def get_knowledge_base_stats(auth_token: str) -> dict[str, Any]:
    """All knowledge-base documents with their indexed chunk counts, plus rejected files."""
    return knowledge_store.stats()


@mcp.tool()
@mcp_tool
def add_knowledge_document(auth_token: str,
                           title: Annotated[str, Field(min_length=1, max_length=150)],
                           text: Annotated[str, Field(min_length=40, max_length=1_000_000)],
                           doc_type: DocType,
                           category: Annotated[str, Field(max_length=60)] = "general",
                           origin: Annotated[str, Field(pattern="^(upload|disk|url)$")] = "upload",
                           source_ref: Annotated[str, Field(max_length=300)] = "",
                           uploaded_by: Annotated[str, Field(max_length=120)] = "") -> dict[str, Any]:
    """Store an approved document (already converted to text) and index it."""
    return {"document": knowledge_store.add_document(title, text, doc_type, category, origin, source_ref, uploaded_by)}


@mcp.tool()
@mcp_tool
def remove_knowledge_document(auth_token: str, filename: Annotated[str, Field(min_length=4, max_length=80)]) -> dict[str, Any]:
    """Delete an uploaded document and its chunks. Bundled documents cannot be deleted."""
    return knowledge_store.delete_document(filename)


@mcp.tool()
@mcp_tool
def rebuild_knowledge_base(auth_token: str) -> dict[str, Any]:
    """Re-index every approved document from scratch."""
    result = knowledge_store.rebuild()
    get_retriever().reset()  # the old collection handle is gone after a full rebuild
    return result


def main() -> None:
    bootstrap_server()
    retriever = get_retriever()
    retriever.ensure_index()
    retriever.search("hospital departments", k=1)  # load the embedding model and open the collection before serving
    mcp.run("stdio")


if __name__ == "__main__":
    main()
