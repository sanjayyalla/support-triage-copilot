import json
import logging
import os
import signal
from threading import Event
from time import monotonic

from dotenv import load_dotenv
from supabase import Client

from support_copilot.supabase_store import BUCKET_NAME, embeddings, rpc, service_client
from support_copilot.uploads import prepare_upload

logger = logging.getLogger(__name__)


def process_job(client: Client, job: dict) -> None:
    identifiers = {"p_document": job["id"], "p_token": job["job_token"]}
    bucket = client.storage.from_(BUCKET_NAME)
    try:
        if job["status"] == "deleting":
            bucket.remove([job["object_path"]])
            finished = rpc(client, "support_finish_delete", **identifiers)
        else:
            data = bucket.download(job["object_path"])
            try:
                _, chunks = prepare_upload(job["filename"], data)
            except ValueError:
                logger.warning("document_unreadable document=%s", job["id"])
                rpc(client, "support_fail_job", p_error="unreadable_document", p_retry=False, **identifiers)
                return
            vectors = embeddings().embed_documents([chunk.page_content for chunk in chunks])
            rows = [
                {"chunk_number": number, "content": chunk.page_content, "page": chunk.metadata.get("page"),
                 "embedding": json.dumps(vector)}
                for number, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True))
            ]
            finished = rpc(client, "support_finish_index", p_chunks=rows, **identifiers)
        logger.info("document_job document=%s operation=%s applied=%s attempt=%s",
                    job["id"], job["status"], finished, job["attempts"])
    except Exception as error:
        logger.warning("document_job_failed document=%s operation=%s attempt=%s error=%s",
                       job["id"], job["status"], job["attempts"], type(error).__name__)
        rpc(client, "support_fail_job", p_error="processing_failed", p_retry=True, **identifiers)


def run_worker(stop: Event) -> None:
    client = service_client()
    next_expiry_check = 0.0
    logger.info("worker_started")
    while not stop.is_set():
        if monotonic() >= next_expiry_check:
            next_expiry_check = monotonic() + 60
            try:
                queued = rpc(client, "support_queue_expired_documents")
                if queued:
                    logger.info("expired_documents_queued count=%s", queued)
            except Exception as error:
                logger.warning("document_expiry_check_failed error=%s", type(error).__name__)
        try:
            jobs = rpc(client, "support_claim_job")
            if jobs:
                process_job(client, jobs[0])
            else:
                stop.wait(3)
        except Exception as error:
            logger.warning("worker_poll_failed error=%s", type(error).__name__)
            stop.wait(5)


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    required = ("SUPABASE_URL", "SUPABASE_SECRET_KEY")
    if missing := [name for name in required if not os.getenv(name)]:
        raise SystemExit(f"Configure {', '.join(missing)} before starting the worker.")
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    run_worker(stop)


if __name__ == "__main__":
    main()
