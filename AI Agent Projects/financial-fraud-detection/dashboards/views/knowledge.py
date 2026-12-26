"""Knowledge base: search and cited answers for readers; upload, review and versions for managers."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from dashboards.api_client import ApiError, SessionExpired, UserApi

CATEGORIES = ["BANKING_POLICY", "FRAUD_PROCEDURE", "ACCOUNT_TAKEOVER", "CARD_FRAUD", "AML_KYC", "COMPLIANCE",
              "HISTORICAL_CASE", "PLAYBOOK"]
ROLES = ["ADMIN", "FRAUD_ANALYST", "INVESTIGATOR", "READ_ONLY"]


def _call(fn, success: str | None = None):  # type: ignore[no-untyped-def]
    try:
        result = fn()
    except SessionExpired:
        raise
    except ApiError as exc:
        st.error(str(exc))
        return None
    if success:
        st.success(success)
    return result if result is not None else True


def _req(api: UserApi, method: str, path: str, **kw):  # type: ignore[no-untyped-def]
    return api.client.request(api.auth, method, f"/api/v1/knowledge{path}", **kw)


def _citations(citations: list[dict]) -> None:  # type: ignore[type-arg]
    for c in citations:
        where = f" · page {c['page']}" if c["page"] else (f" · {c['heading']}" if c["heading"] else "")
        label = f"[{c['source_id']}] {c['title']} (v{c['version']}{where}) · score {c['score']:.2f}"
        with st.expander(label):
            if c["injection_flags"]:
                st.warning(f"Contains instruction-like text: {', '.join(c['injection_flags'])}. Treated as data only.")
            st.text(c["text"])


def _search_tab(api: UserApi) -> None:
    with st.form("kb_search"):
        query = st.text_input("Search approved documents", max_chars=1000)
        cats = st.multiselect("Categories (optional)", CATEGORIES)
        top_k = st.slider("Results", 1, 20, 5)
        go = st.form_submit_button("Search")
    if go and query:
        r = _call(lambda: _req(api, "POST", "/search", json={"query": query, "categories": cats, "top_k": top_k}))
        if isinstance(r, dict):
            st.caption(f"{len(r['results'])} results · embeddings: {r['embedding_model']} · only approved, current "
                       "versions you are allowed to read")
            if not r["results"]:
                st.info("Nothing relevant found.")
            _citations(r["results"])


def _ask_tab(api: UserApi) -> None:
    st.caption("Answers come only from approved documents you can read, with [S#] citations. "
               "They are drafts for review, not decisions.")
    with st.form("kb_ask"):
        question = st.text_area("Question", max_chars=1000)
        cats = st.multiselect("Categories (optional)", CATEGORIES, key="ask_cats")
        go = st.form_submit_button("Ask")
    if go and question:
        with st.spinner("Retrieving sources and asking the model..."):
            r = _call(lambda: _req(api, "POST", "/ask", json={"question": question, "categories": cats}))
        if isinstance(r, dict):
            for w in r["warnings"]:
                st.warning(w)
            (st.info if r["insufficient_context"] else st.success)(
                "Not enough information in the knowledge base" if r["insufficient_context"] else "Answer")
            st.markdown(r["answer"])
            if r["provider"]:
                st.caption(f"{r['provider']} · {r['model']}")
            st.markdown("**Sources**")
            _citations(r["citations"])


def _documents_tab(api: UserApi) -> None:
    docs = _call(lambda: _req(api, "GET", "/documents"))
    if not isinstance(docs, list):
        return
    if not docs:
        st.info("No documents yet. Upload one, or run `python -m app.cli seed-knowledge` for the samples.")
        return
    rows = []
    for d in docs:
        latest = d["versions"][0] if d["versions"] else {}
        rows.append({"title": d["title"], "category": d["category"], "current": d["current_version"] or "-",
                     "latest": latest.get("version"), "latest status": f"{latest.get('approval_status')} / "
                                                                       f"{latest.get('processing_status')}",
                     "chunks": latest.get("chunk_count"), "roles": ", ".join(d["allowed_roles"]),
                     "flags": ", ".join(latest.get("injection_flags") or [])})
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")

    by_title = {d["title"]: d for d in docs}
    doc = by_title[st.selectbox("Document", sorted(by_title))]
    st.markdown(f"**{doc['title']}** · {doc['category']} · current version {doc['current_version'] or 'none'}")
    if doc["description"]:
        st.caption(doc["description"])
    vdf = pd.DataFrame(doc["versions"])
    st.dataframe(vdf[["version", "approval_status", "processing_status", "filename", "file_size", "chunk_count",
                      "embedding_model", "injection_flags", "page_count", "error", "review_comment", "created_at"]],
                 hide_index=True, width="stretch")

    versions = {f"v{v['version']} ({v['approval_status']})": v for v in doc["versions"]}
    v = versions[st.selectbox("Version", list(versions))]
    if v["injection_flags"]:
        st.warning(f"This version contains instruction-like text ({', '.join(v['injection_flags'])}). Read the chunks "
                   "before approving; approval needs a review comment.")
    with st.expander("Preview chunks"):
        chunks = _call(lambda: _req(api, "GET", f"/versions/{v['id']}/chunks"))
        if isinstance(chunks, list):
            for c in chunks[:30]:
                st.markdown(f"**Chunk {c['chunk_index']}** · page {c['page'] if c['page'] != -1 else '-'} · "
                            f"{c['heading']} {('⚠ ' + c['injection']) if c['injection'] else ''}")
                st.text(c["text"][:1500])
    if v["approval_status"] == "DRAFT":
        with st.form("review"):
            comment = st.text_area("Review comment", max_chars=1000)
            a, b = st.columns(2)
            approve, reject = a.form_submit_button("Approve", type="primary"), b.form_submit_button("Reject")
        if approve and _call(lambda: _req(api, "POST", f"/versions/{v['id']}/approve", json={"comment": comment}),
                             "Approved. It is now the searchable version."):
            st.rerun()
        if reject and _call(lambda: _req(api, "POST", f"/versions/{v['id']}/reject", json={"comment": comment}),
                            "Rejected"):
            st.rerun()

    with st.expander("Upload a new version"):
        new_file = st.file_uploader("File", type=["pdf", "docx", "txt", "md"], key="new_version")
        if new_file is not None and st.button("Upload version"):
            files = {"file": (new_file.name, new_file.getvalue(), new_file.type or "application/octet-stream")}
            if _call(lambda: _req(api, "POST", f"/documents/{doc['id']}/versions", files=files),
                     "Uploaded as DRAFT. The current version keeps serving until this one is approved."):
                st.rerun()
    with st.expander("Edit metadata"):
        with st.form("meta"):
            title = st.text_input("Title", value=doc["title"])
            category = st.selectbox("Category", CATEGORIES, index=CATEGORIES.index(doc["category"]))
            roles = st.multiselect("Roles allowed to retrieve", ROLES, default=doc["allowed_roles"])
            description = st.text_area("Description", value=doc["description"])
            if st.form_submit_button("Save") and _call(lambda: _req(
                    api, "PATCH", f"/documents/{doc['id']}", json={"title": title, "category": category,
                                                                    "allowed_roles": roles,
                                                                    "description": description}),
                    "Saved. Access changes apply to the next search."):
                st.rerun()
    with st.expander("Withdraw or delete"):
        reason = st.text_input("Reason", key="withdraw_reason")
        a, b = st.columns(2)
        if a.button("Withdraw current version") and _call(
                lambda: _req(api, "POST", f"/documents/{doc['id']}/withdraw", json={"comment": reason}), "Withdrawn"):
            st.rerun()
        if b.button("Delete document permanently") and _call(
                lambda: _req(api, "DELETE", f"/documents/{doc['id']}"), "Deleted"):
            st.rerun()


def _upload_tab(api: UserApi) -> None:
    with st.form("upload", clear_on_submit=True):
        file = st.file_uploader("PDF, DOCX, TXT or Markdown", type=["pdf", "docx", "txt", "md"])
        title = st.text_input("Title", max_chars=255)
        category = st.selectbox("Category", CATEGORIES)
        roles = st.multiselect("Roles allowed to retrieve", ROLES, default=["ADMIN", "FRAUD_ANALYST", "INVESTIGATOR"])
        description = st.text_area("Description", max_chars=2000)
        go = st.form_submit_button("Upload", type="primary")
    if go:
        if file is None or not title:
            st.error("Choose a file and enter a title.")
            return
        files = {"file": (file.name, file.getvalue(), file.type or "application/octet-stream")}
        data = {"title": title, "category": category, "description": description, "allowed_roles": roles}
        with st.spinner("Extracting, chunking and embedding..."):
            r = _call(lambda: _req(api, "POST", "/documents", files=files, data=data))
        if isinstance(r, dict):
            if r["processing_status"] == "INDEXED":
                st.success(f"Indexed {r['chunk_count']} chunks as DRAFT. Approve it on the Documents tab to make it "
                           "searchable.")
            else:
                st.error(f"Stored but indexing failed: {r['error']}. Fix the cause and run re-index.")
            if r["injection_flags"]:
                st.warning(f"Instruction-like text found: {', '.join(r['injection_flags'])}")


def render(api: UserApi) -> None:
    st.title("Knowledge Base")
    status = _call(lambda: _req(api, "GET", "/status"))
    if isinstance(status, dict):
        c = st.columns(4)
        c[0].metric("Documents", status["documents"])
        c[1].metric("Approved versions", status["versions_by_status"].get("APPROVED", 0))
        c[2].metric("Drafts awaiting review", status["versions_by_status"].get("DRAFT", 0))
        c[3].metric("Indexed chunks", status["indexed_chunks"])
        st.caption(f"Embeddings: {status['embedding_model']}"
                   + (f" · {status['versions_needing_reindex']} version(s) need re-indexing"
                      if status["versions_needing_reindex"] else ""))
    names = ["Search", "Ask"]
    manage = api.auth.can("knowledge:manage")
    if manage:
        names += ["Documents", "Upload"]
    tabs = st.tabs(names)
    with tabs[0]:
        _search_tab(api)
    with tabs[1]:
        _ask_tab(api)
    if manage:
        with tabs[2]:
            _documents_tab(api)
        with tabs[3]:
            _upload_tab(api)
        if isinstance(status, dict) and status["versions_needing_reindex"] and st.button("Re-index now"):
            _call(lambda: _req(api, "POST", "/reindex"), "Re-index finished")
