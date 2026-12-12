import os
import time

import httpx
import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

DEFAULT_API_URL = "http://127.0.0.1:8000"
EXAMPLES = ("Where can I download an invoice?", "How do I reset my password?")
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
        if error.response.status_code == 401 and st.session_state.session:
            st.session_state.session = None
            st.session_state.history = []
            st.rerun()
    except httpx.RequestError:
        st.error("Couldn't reach the API. Check that it is running and try again.")
    return None


def render_account(client: httpx.Client) -> bool:
    state = st.session_state
    with st.sidebar:
        st.header("Workspace")
        if state.session:
            if st.button("Sign out"):
                state.session = None
                state.history = []
                st.rerun()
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
                state.session = response.json()
                state.history = []
                st.rerun()
        return False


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
    st.subheader("Documents")
    with st.form("upload", clear_on_submit=True):
        file = st.file_uploader("Upload a PDF or TXT file", type=["pdf", "txt"])
        st.caption("Up to 10 MB. PDFs need selectable text.")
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
        with st.container(border=True):
            st.text(document["filename"])
            count = document["chunk_count"]
            st.caption(f"{STATUS_LABELS[status]} · {count} passages")
            if status in {"failed", "delete_failed"}:
                st.caption(
                    FAILURE_LABELS.get(
                        document["error_code"], "Try again, or check the worker logs."
                    )
                )
            download, retry, delete = st.columns(3)
            if status == "ready" and download.button(
                "Get file link", key=f"download-{doc_id}"
            ):
                if link := request(client, "GET", f"{path}/download"):
                    download.link_button("Download original", link.json()["url"])
            if status == "failed" and document["error_code"] not in {
                "upload_failed",
                "unreadable_document",
            }:
                if retry.button("Retry indexing", key=f"retry-{doc_id}") and request(
                    client, "POST", f"{path}/retry"
                ):
                    st.rerun()
            if status not in {"uploading", "deleting"}:
                if delete.button("Delete", key=f"delete-{doc_id}") and request(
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


def display_reply(reply: dict) -> None:
    st.text(reply["answer"])
    if reply["citations"]:
        with st.expander(f"View sources ({len(reply['citations'])})"):
            for citation in reply["citations"]:
                label = citation["filename"]
                if citation["page"] is not None:
                    label += f" · PDF page {citation['page']}"
                with st.container(border=True):
                    st.text(label)
                    st.text(citation["excerpt"])
    if reply["handoff"]:
        with st.expander("Review draft handoff", expanded=True):
            st.code(reply["handoff"], language=None)


def render_chat(
    client: httpx.Client, path: str, documents: list[dict] | None = None
) -> None:
    st.subheader("Ask the knowledge base")
    selected = None
    generate = False
    if documents is None:
        st.caption(
            "Public sample library · Search passages or sign in to manage your documents."
        )
    else:
        ready = {
            doc["id"]: doc["filename"] for doc in documents if doc["status"] == "ready"
        }
        selected = st.selectbox(
            "Search in",
            [None, *ready],
            format_func=lambda key: ready[key] if key else "All ready documents",
        )
        generate = st.toggle(
            "Generate an answer with Gemini",
            help="Sends your question and matching excerpts to Gemini.",
        )
    mode = st.radio(
        "Search method",
        ["hybrid", "vector"],
        horizontal=True,
        format_func=lambda value: "Hybrid" if value == "hybrid" else "Vector only",
    )
    if st.button("Clear conversation"):
        st.session_state.history = []

    example = None
    if documents is None and not st.session_state.history:
        for column, question in zip(st.columns(2), EXAMPLES):
            if column.button(question):
                example = question

    for question, reply in st.session_state.history:
        with st.chat_message("user"):
            st.text(question)
        with st.chat_message("assistant"):
            display_reply(reply)

    question = (
        st.chat_input("Ask about the documents", max_chars=1000) or example or ""
    ).strip()
    if not question:
        return
    with st.chat_message("user"):
        st.text(question)
    with st.chat_message("assistant"), st.spinner("Searching documents…"):
        answer = request(
            client,
            "POST",
            path,
            json={
                "question": question,
                "mode": mode,
                "generate": generate,
                "document_id": selected,
            },
        )
        if answer is not None:
            reply = answer.json()
            st.session_state.history.append((question, reply))
            display_reply(reply)


def main(api_base_url: str | None = None) -> None:
    st.set_page_config(
        page_title="Support Triage Copilot", page_icon=":material/forum:", layout="wide"
    )
    st.title("Support Triage Copilot")
    st.caption("Search support documents and trace each answer back to its source.")
    st.session_state.setdefault("history", [])
    st.session_state.setdefault("session", None)

    with httpx.Client(base_url=api_base_url or api_url(), timeout=90) as client:
        signed_in = render_account(client)
        if not signed_in:
            render_chat(client, "/demo/questions")
            return
        workspace = select_workspace(client)
        if workspace is None:
            st.info("Create or join a workspace from the sidebar.")
            return
        workspace_id, role = workspace
        if st.session_state.get("active_workspace") != workspace_id:
            st.session_state.active_workspace = workspace_id
            st.session_state.history = []
        base = f"/workspaces/{workspace_id}"
        chat, library = st.columns([3, 2], gap="large")
        with library:
            documents = render_documents(client, base, owner=role == "owner")
        with chat:
            render_chat(client, f"{base}/questions", documents)


if __name__ == "__main__":
    main()
