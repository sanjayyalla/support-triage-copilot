import json
import os
from functools import lru_cache

from langchain_core.documents import Document
from supabase import Client, create_client
from supabase.client import ClientOptions

from support_copilot.embeddings import LocalEmbeddings

BUCKET_NAME = "support-documents"
DOCUMENTS = "support_documents"
DOCUMENT_FIELDS = "id,workspace_id,filename,size_bytes,status,chunk_count,error_code,created_at,expires_at"


def rpc(client: Client, name: str, **parameters):
    return client.rpc(name, parameters).execute().data


def new_client(key: str) -> Client:
    return create_client(
        os.environ["SUPABASE_URL"], key,
        options=ClientOptions(auto_refresh_token=False, persist_session=False,
                              postgrest_client_timeout=30, storage_client_timeout=60),
    )


@lru_cache
def service_client() -> Client:
    return new_client(os.environ["SUPABASE_SECRET_KEY"])


def public_client() -> Client:
    return new_client(os.environ["SUPABASE_PUBLISHABLE_KEY"])


@lru_cache
def embeddings() -> LocalEmbeddings:
    return LocalEmbeddings()


def search(client: Client, workspace_id: str, question: str, document_id: str | None, mode: str, limit: int) -> list[Document]:
    rows = rpc(client, "support_match_chunks", p_workspace=workspace_id,
               p_embedding=json.dumps(embeddings().embed_query(question)), p_question=question,
               p_document=document_id, p_mode=mode, p_limit=limit)
    return [Document(page_content=row["content"], metadata={
        "source": row["filename"], "page": row["page"], "document_id": row["document_id"],
    }) for row in rows]


def document_for_user(client: Client, workspace_id: str, document_id: str, columns: str = DOCUMENT_FIELDS) -> dict | None:
    rows = (client.table(DOCUMENTS).select(columns).eq("workspace_id", workspace_id)
            .eq("id", document_id).limit(1).execute().data)
    return rows[0] if rows else None
