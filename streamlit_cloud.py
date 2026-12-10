import os
import socket
import threading
import time

import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

from app import main

REQUIRED_SETTINGS = ("SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "SUPABASE_SECRET_KEY")


@st.cache_resource(show_spinner=False)
def start_backend() -> str:
    from uvicorn import Config, Server

    from support_copilot.api import app
    from support_copilot.worker import run_worker

    # Keep FastAPI private to the Streamlit process's host.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = Server(Config(app, access_log=False, log_level="warning"))
    api_thread = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, name="copilot-api", daemon=True
    )
    api_thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if not api_thread.is_alive() or time.monotonic() >= deadline:
            server.should_exit = True
            listener.close()
            raise RuntimeError("The local API could not start.")
        time.sleep(0.05)

    threading.Thread(target=run_worker, args=(threading.Event(),), name="copilot-worker", daemon=True).start()
    return f"http://127.0.0.1:{port}"


def cloud_main() -> None:
    try:
        # Streamlit loads root-level secrets into the process environment.
        st.secrets.to_dict()
    except StreamlitSecretNotFoundError:
        pass
    if missing := [key for key in REQUIRED_SETTINGS if not os.getenv(key)]:
        st.title("Support Triage Copilot")
        st.info(f"The app owner needs to configure these settings: {', '.join(missing)}.")
        return
    try:
        backend_url = start_backend()
    except (RuntimeError, OSError):
        st.error("The app could not start. Please try again in a moment.")
        return
    main(api_base_url=backend_url)


if __name__ == "__main__":
    cloud_main()
