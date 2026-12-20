import os
import time
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from re import fullmatch

import httpx
import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

from support_copilot.conversation import MEMORY_ANSWER_LENGTH, MEMORY_TURNS, QUESTION_LENGTH
from support_copilot.session_storage import read_browser_session, write_browser_session

DEFAULT_API_URL = "http://127.0.0.1:8000"
PREVIEW_URL = "https://sanjayyalla.github.io/support-triage-copilot/"
STYLES = Path(__file__).parent / "docs" / "workspace.css"
EXAMPLES = {
    "Download an invoice": "Where can I download an invoice?",
    "Reset a password": "How do I reset my password?",
}
SAMPLE_FILES = ("GS5001-IntroducingLibreOffice.pdf", "account.txt", "billing.txt", "members.txt")
STATUS_LABELS = {
    "uploading": "Uploading",
    "queued": "Queued",
    "processing": "Indexing",
    "ready": "Ready",
    "failed": "Indexing failed",
    "deleting": "Deleting",
    "delete_failed": "Deletion failed",
}
FAILURE_LABELS = {
    "unreadable_document": "Use a UTF-8 text file or an unlocked PDF with selectable text.",
    "upload_failed": "The file could not be stored. Delete this entry and upload it again.",
    "upload_interrupted": "The upload was interrupted. Retry indexing, or delete this entry and upload it again.",
    "processing_failed": "The worker could not finish. Check the worker logs or retry.",
    "attempts_exhausted": "The worker ran out of retry attempts.",
}


def api_url() -> str:
    if configured := os.getenv("COPILOT_API_URL"):
        return configured
    try:
        return st.secrets.get("COPILOT_API_URL", DEFAULT_API_URL)
    except StreamlitSecretNotFoundError:
        return DEFAULT_API_URL


def clear_account_session() -> None:
    st.session_state.session = None
    st.session_state.history = []
    st.session_state.pop("gemini_api_key", None)
    write_browser_session("")


def request(
    client: httpx.Client, method: str, path: str, **kwargs
) -> httpx.Response | None:
    try:
        response = client.request(method, path, **kwargs)
        response.raise_for_status()
        return response
    except httpx.HTTPStatusError as error:
        try:
            payload = error.response.json()
            detail = payload.get("detail") if isinstance(payload, dict) else None
        except ValueError:
            detail = None
        st.error(
            detail
            if isinstance(detail, str)
            else f"Request failed ({error.response.status_code})."
        )
        if error.response.status_code == 401 and (st.session_state.session or path == "/auth/restore"):
            clear_account_session()
            st.rerun()
    except httpx.RequestError:
        st.error("Couldn't reach the API. Check that it is running and try again.")
    return None


def restore_browser_account(client: httpx.Client) -> bool:
    state = st.session_state
    stored = read_browser_session()
    if stored is None:
        return state.get("browser_session_checked", False) and "browser_session_write" not in state
    if not state.get("browser_session_checked"):
        state.browser_session_checked = True
        if not state.session and stored["ticket"]:
            restored = request(client, "POST", "/auth/restore", json={"ticket": stored["ticket"]})
            if restored is not None:
                state.session = restored.json()
                if state.session["browser_session"] != stored["ticket"]:
                    write_browser_session(state.session["browser_session"])
                    st.rerun()
    return True


def render_account(client: httpx.Client) -> bool:
    state = st.session_state
    with st.sidebar:
        st.header("Workspace")
        if state.session:
            expiry = state.session.get("expires_at")
            if expiry and expiry - time.time() < 60:
                refreshed = request(
                    client,
                    "POST",
                    "/auth/refresh",
                    json={
                        "refresh_token": state.session["refresh_token"],
                    },
                )
                if refreshed is None:
                    return False
                state.session = refreshed.json()
                if ticket := state.session.get("browser_session"):
                    write_browser_session(ticket)
                    st.rerun()
            with st.container(border=True):
                st.caption(":material/account_circle: Signed in")
                name = state.session.get("display_name")
                email = state.session.get("email")
                if name:
                    st.text(name)
                if email and email != name:
                    st.text(email)
                if st.button("Sign out"):
                    clear_account_session()
                    st.rerun()
            render_gemini_settings()
            client.headers["Authorization"] = f"Bearer {state.session['access_token']}"
            return True

        action = st.radio("Account", ["Sign in", "Sign up", "Forgot password"], horizontal=True)
        if action != "Sign in":
            render_email_flow(client, recovery=action == "Forgot password")
            return False

        with st.form("sign_in", clear_on_submit=True):
            email = st.text_input("Email", autocomplete="email", max_chars=254)
            password = st.text_input("Password", type="password", autocomplete="current-password", max_chars=256)
            signed_in = st.form_submit_button("Sign in", type="primary")
        if signed_in:
            if not email or not password:
                st.warning("Enter your email and password.")
            elif response := request(
                client,
                "POST",
                "/auth/login",
                json={"email": email, "password": password},
            ):
                clear_account_session()
                state.session = response.json()
                if ticket := state.session.get("browser_session"):
                    write_browser_session(ticket)
                st.rerun()
        return False


def render_gemini_settings() -> None:
    state = st.session_state
    with st.expander("Gemini API key", icon=":material/key:"):
        with st.form("gemini_key", clear_on_submit=True):
            key = st.text_input("Google AI Studio API key", type="password", autocomplete="off", max_chars=256).strip()
            if st.form_submit_button("Use for this session"):
                if fullmatch(r"[A-Za-z0-9_.-]{8,256}", key):
                    state.gemini_api_key = key
                else:
                    st.warning("Enter a valid Gemini API key.")
        if state.get("gemini_api_key"):
            if st.button("Remove Gemini key"):
                state.pop("gemini_api_key", None)
                st.rerun()
            st.caption("Your key is set for this session.")
        else:
            st.caption("Add your key to generate answers with Gemini.")


def render_email_flow(client: httpx.Client, *, recovery: bool) -> None:
    state = st.session_state
    flow = "recovery" if recovery else "signup"
    email_key = f"{flow}_email"
    pending_email = state.get(email_key)
    if not pending_email:
        with st.form(f"start_{flow}", clear_on_submit=True):
            email = st.text_input("Email", autocomplete="email", max_chars=254).strip()
            payload = {"email": email}
            if not recovery:
                payload["display_name"] = st.text_input("Display name (optional)", max_chars=80).strip()
                payload["password"] = st.text_input(
                    "Password", type="password", autocomplete="new-password", max_chars=72,
                    help="Use at least 8 characters.",
                )
            send = st.form_submit_button("Send reset code" if recovery else "Create account", type="primary")
            have_code = st.form_submit_button("I already have a code")
            if have_code:
                if email:
                    state[email_key] = email
                    st.rerun()
                st.warning("Enter the email address that received the code.")
            if send:
                if not email or (not recovery and len(payload["password"]) < 8):
                    st.warning("Enter your email." if recovery else "Enter your email and at least 8 password characters.")
                elif request(client, "POST", f"/auth/{flow}", json=payload) is not None:
                    state[email_key] = email
                    st.rerun()
        return

    st.caption(f"If eligible, {pending_email} will receive a code. Check your inbox and spam folder.")
    with st.form(f"complete_{flow}", clear_on_submit=True):
        code = st.text_input("Email code", autocomplete="one-time-code", max_chars=10).strip()
        payload = {"email": pending_email, "code": code}
        if recovery:
            payload["password"] = st.text_input(
                "New password", type="password", autocomplete="new-password", max_chars=72,
                help="Use at least 8 characters.",
            )
            confirmation = st.text_input("Confirm new password", type="password", autocomplete="new-password", max_chars=72)
        if st.form_submit_button("Reset password" if recovery else "Verify email", type="primary"):
            if not code.isascii() or not code.isdigit() or len(code) < 6:
                st.warning("Enter the numeric code from your email.")
            elif recovery and (len(payload["password"]) < 8 or payload["password"] != confirmation):
                st.warning("Enter matching passwords with at least 8 characters.")
            elif request(client, "POST", "/auth/recovery/complete" if recovery else "/auth/confirm", json=payload) is not None:
                state.pop(email_key, None)
                st.success("Password updated. Choose Sign in to continue." if recovery else "Email verified. Choose Sign in to continue.")
                return
    if st.button("Start over or request a new code", key=f"restart_{flow}"):
        state.pop(email_key, None)
        st.rerun()


def select_workspace(client: httpx.Client) -> tuple[str, str] | None:
    with st.sidebar:
        response = request(client, "GET", "/workspaces")
        if response is None:
            return None
        spaces = {
            row["workspace"]["id"]: row for row in response.json() if row["workspace"]
        }
        selected = st.selectbox(
            "Active workspace",
            list(spaces),
            format_func=lambda key: spaces[key]["workspace"]["name"],
        )
        with st.expander("Create or join a workspace", expanded=not spaces):
            with st.form("new_workspace", clear_on_submit=True):
                name = st.text_input("Workspace name", max_chars=80)
                if st.form_submit_button("Create workspace") and name.strip():
                    if request(client, "POST", "/workspaces", json={"name": name}):
                        st.rerun()
            with st.form("join_workspace", clear_on_submit=True):
                code = st.text_input("Invitation code", type="password")
                if st.form_submit_button("Join workspace") and code.strip():
                    if request(client, "POST", "/workspaces/join", json={"code": code}):
                        st.rerun()
        return (selected, spaces[selected]["role"]) if selected else None


def render_documents(client: httpx.Client, base: str, owner: bool) -> list[dict]:
    with st.form("upload", clear_on_submit=True):
        file = st.file_uploader("Upload a PDF or TXT file", type=["pdf", "txt"])
        st.caption("Private uploads expire after 7 days. Up to 10 MB. PDFs need selectable text.")
        submitted = st.form_submit_button("Upload and queue", type="primary")
    if submitted:
        if file is None:
            st.warning("Choose a file to upload.")
        else:
            with st.spinner("Uploading…"):
                result = request(
                    client,
                    "POST",
                    f"{base}/documents",
                    files={
                        "file": (file.name, file.getvalue(), file.type),
                    },
                )
            if result is not None:
                st.success("Upload queued. Refresh below to check its status.")

    st.button("Refresh document status")
    response = request(client, "GET", f"{base}/documents")
    documents = response.json() if response is not None else []
    if not documents:
        st.caption("Upload a document to start building this workspace’s library.")
    for document in documents:
        doc_id = document["id"]
        status = document["status"]
        path = f"{base}/documents/{doc_id}"
        expires_at = document.get("expires_at")
        expiry = (
            "Expires " + datetime.fromisoformat(expires_at).astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
            if expires_at else "No expiry"
        )
        render_file_row(document["filename"], f"{STATUS_LABELS[status]} · {document['chunk_count']} passages · {expiry}")
        with st.expander(f"Manage {document['filename']}"):
            if status in {"failed", "delete_failed"}:
                st.caption(
                    FAILURE_LABELS.get(
                        document["error_code"], "Try again, or check the worker logs."
                    )
                )
            if status == "ready" and st.button(
                "Get file link", key=f"download-{doc_id}"
            ):
                if link := request(client, "GET", f"{path}/download"):
                    st.link_button("Download original", link.json()["url"])
            if status == "failed" and document["error_code"] not in {
                "upload_failed",
                "unreadable_document",
            }:
                if st.button("Retry indexing", key=f"retry-{doc_id}") and request(
                    client, "POST", f"{path}/retry"
                ):
                    st.rerun()
            if status not in {"uploading", "deleting"}:
                if st.button("Delete", key=f"delete-{doc_id}") and request(
                    client, "DELETE", path
                ):
                    st.session_state.history = []
                    st.rerun()
    if owner:
        with st.expander("Invite a teammate"):
            st.caption(
                "Share a one-time code with someone who already has an account. It expires in 24 hours."
            )
            if st.button("Create invitation"):
                if response := request(client, "POST", f"{base}/invites"):
                    st.code(response.json()["code"], language=None)
    return documents


def render_file_row(filename: str, metadata: str) -> None:
    pdf = filename.lower().endswith(".pdf")
    badge = '<span class="file-badge pdf">PDF</span>' if pdf else '<span class="file-badge">TXT</span>'
    st.html(
        f'<div class="file-row"><span class="file-name">{badge}{escape(filename)}</span>'
        f'<span class="file-meta">{escape(metadata)}</span></div>'
    )


def display_reply(reply: dict) -> None:
    st.text(reply["answer"])
    if reply["citations"]:
        with st.expander(f"View sources ({len(reply['citations'])})", expanded=True):
            for citation in reply["citations"]:
                label = citation["filename"]
                if citation["page"] is not None:
                    label += f" · PDF page {citation['page']}"
                st.html(
                    f'<article class="excerpt-window"><h3 class="excerpt-bar">{escape(label)}</h3>'
                    f'<p class="excerpt-code">{escape(citation["excerpt"])}</p></article>'
                )
    if reply["handoff"]:
        with st.expander("Review draft handoff", expanded=True):
            st.code(reply["handoff"], language=None)


def render_chat(
    client: httpx.Client, path: str, documents: list[dict] | None = None
) -> None:
    with st.container(key="qa_title"):
        st.header("Answer with evidence", anchor="qa")
    selected = None
    generate = False
    with st.container(key="qa_controls"):
        with st.form("ask", clear_on_submit=True):
            field, button = st.columns([3, 1.25], vertical_alignment="bottom")
            question = field.text_input(
                "Ask a support question", placeholder="Ask a question or follow up…",
                max_chars=QUESTION_LENGTH, label_visibility="collapsed",
            ).strip()
            submitted = button.form_submit_button("Ask copilot", type="primary", width="stretch")
        mode = st.radio(
            "Search method", ["hybrid", "vector"], horizontal=True,
            format_func=lambda value: "Hybrid" if value == "hybrid" else "Vector only",
        )
        if documents is not None:
            ready = {doc["id"]: doc["filename"] for doc in documents if doc["status"] == "ready"}
            with st.expander("Search options"):
                selected = st.selectbox(
                    "Search in", [None, *ready],
                    format_func=lambda key: ready[key] if key else "All ready documents",
                )
                generate = st.toggle(
                    "Generate an answer with Gemini",
                    help="Sends recent turns to Google to interpret follow-ups, then sends the resolved question and matching excerpts for the answer.",
                )
        if not submitted:
            question = ""
        if documents is None:
            for column, (label, example) in zip(st.columns(2), EXAMPLES.items(), strict=True):
                if column.button(label):
                    question = example
        if st.session_state.history and st.button("Clear conversation"):
            st.session_state.history = []

    with st.container(key="qa_body"):
        if question:
            key = st.session_state.get("gemini_api_key") if generate else None
            headers = {"X-Gemini-API-Key": key} if key else None
            history = [
                {
                    "question": previous_question,
                    "search_question": reply.get("search_question") or "",
                    "answer": reply["answer"][:MEMORY_ANSWER_LENGTH] if reply.get("generated") else "",
                }
                for previous_question, reply in st.session_state.history[-MEMORY_TURNS:]
            ]
            with st.spinner("Searching documents…"):
                answer = request(
                    client, "POST", path,
                    headers=headers,
                    json={"question": question, "mode": mode, "generate": generate,
                          "document_id": selected, "history": history},
                )
            if answer is not None:
                reply = answer.json()
                reply["generated"] = generate and bool(reply["citations"])
                st.session_state.history.append((question, reply))
        if not st.session_state.history and not question:
            st.caption("Ask a question to see matching passages and their sources.")
        for previous_question, reply in st.session_state.history:
            with st.chat_message("user"):
                st.text(previous_question)
            with st.chat_message("assistant"):
                display_reply(reply)


def main(api_base_url: str | None = None) -> None:
    st.set_page_config(
        page_title="Support Triage Copilot", page_icon=":material/forum:", layout="wide"
    )
    st.html(
        '<style>@import url("https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700'
        '&family=Newsreader:opsz,wght@6..72,400&family=Roboto+Mono:wght@400&display=swap");'
        + STYLES.read_text(encoding="utf-8") + "</style>"
    )
    st.html(
        '<header class="topbar"><a class="brand" href="#qa">Support Triage Copilot</a>'
        '<nav aria-label="Workspace navigation"><a href="#qa">Q&amp;A</a>'
        '<a href="#document-library">Document library</a>'
        f'<a href="{PREVIEW_URL}" target="_blank" rel="noopener noreferrer">Sample preview</a>'
        '</nav></header>'
    )
    st.session_state.setdefault("history", [])
    st.session_state.setdefault("session", None)

    with httpx.Client(base_url=api_base_url or api_url(), timeout=90) as client:
        if not restore_browser_account(client):
            st.caption("Restoring your session…")
            return
        signed_in = render_account(client)
        workspace = select_workspace(client) if signed_in else None
        if signed_in and workspace is None:
            st.info("Create or join a workspace from the sidebar.")
            return
        base = "/demo"
        if workspace:
            workspace_id, role = workspace
            if st.session_state.get("active_workspace") != workspace_id:
                st.session_state.active_workspace = workspace_id
                st.session_state.history = []
            base = f"/workspaces/{workspace_id}"
        with st.container(key="workspace"):
            chat, library = st.columns([1.45, 1], gap="medium")
            with library, st.container(key="library", border=True):
                with st.container(key="library_title"):
                    st.header("Document library", anchor="document-library")
                with st.container(key="library_body"):
                    documents = None
                    if workspace:
                        documents = render_documents(client, base, owner=role == "owner")
                    else:
                        st.caption("Public samples")
                        for filename in SAMPLE_FILES:
                            render_file_row(filename, "Permanent")
            with chat, st.container(key="qa", border=True):
                render_chat(client, f"{base}/questions", documents)


if __name__ == "__main__":
    main()
