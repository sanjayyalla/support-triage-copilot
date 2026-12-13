import streamlit as st

browser_storage = st.components.v2.component(
    "copilot_session_storage",
    js="""
    export default function ({ data, setStateValue }) {
        if (data.acknowledged === data.version) return;
        const key = "support-triage-copilot.session.v1";
        let ticket = "";
        try {
            if (data.write === "") sessionStorage.removeItem(key);
            else if (data.write !== null) sessionStorage.setItem(key, data.write);
            ticket = sessionStorage.getItem(key) || "";
        } catch {
            // The regular sign-in flow also works when storage is unavailable.
        }
        setStateValue("stored", { version: data.version, ticket });
    }
    """,
)


def write_browser_session(ticket: str) -> None:
    state = st.session_state
    state.browser_session_version = state.get("browser_session_version", 0) + 1
    state.browser_session_write = ticket


def read_browser_session() -> dict | None:
    state = st.session_state
    version = state.get("browser_session_version", 0)
    current = state.get("_copilot_session_storage", {}).get("stored")
    result = browser_storage(
        key="_copilot_session_storage",
        data={
            "version": version,
            "acknowledged": current["version"] if current else None,
            "write": state.get("browser_session_write"),
        },
        on_stored_change=lambda: None,
    )
    stored = result.stored
    if stored is None or stored["version"] != version:
        return None
    state.pop("browser_session_write", None)
    return stored
