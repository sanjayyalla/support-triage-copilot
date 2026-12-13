import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from re import fullmatch
from secrets import token_urlsafe
from time import perf_counter, time
from typing import Annotated, Literal
from uuid import UUID, uuid4

import httpx
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, FastAPI, File, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.genai.errors import APIError as GeminiAPIError
from postgrest.exceptions import APIError
from pydantic import BaseModel, Field, StringConstraints
from storage3.exceptions import StorageException
from supabase import Client
from supabase_auth.errors import AuthApiError, AuthRetryableError

from support_copilot.answers import SupportReply, answer_question, create_answer_chain, create_gemini_model, create_query_chain
from support_copilot.conversation import MEMORY_TURNS, QUESTION_LENGTH, ConversationTurn, contextual_search_question
from support_copilot.session_ticket import open_session, seal_session
from support_copilot.supabase_store import (
    BUCKET_NAME, DOCUMENT_FIELDS, DOCUMENTS, document_for_user, public_client, rpc, search, service_client,
)
from support_copilot.uploads import MAX_UPLOAD_BYTES, validate_upload

logger = logging.getLogger("uvicorn.error.copilot")
app = FastAPI(title="Support Triage Copilot", version="2.0.0")
bearer = HTTPBearer(auto_error=False)
NO_ACCESS = "Workspace or document not found."
Email = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=254)]
NewPassword = Annotated[str, Field(min_length=8, max_length=72)]
EmailCode = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{6,10}$")]


class LoginRequest(BaseModel):
    email: Email
    password: str = Field(min_length=1, max_length=256)


class EmailRequest(BaseModel):
    email: Email


class SignUpRequest(EmailRequest):
    password: NewPassword
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] = ""


class ConfirmEmailRequest(EmailRequest):
    code: EmailCode


class ResetPasswordRequest(ConfirmEmailRequest):
    password: NewPassword


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=4096)


class RestoreSessionRequest(BaseModel):
    ticket: str


class WorkspaceRequest(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class InviteRequest(BaseModel):
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=20, max_length=120)]


class AskRequest(BaseModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=QUESTION_LENGTH)]
    document_id: UUID | None = None
    mode: Literal["hybrid", "vector"] = "hybrid"
    generate: bool = False
    limit: int = Field(default=5, ge=1, le=10)
    history: list[ConversationTurn] = Field(default_factory=list, max_length=MEMORY_TURNS)


@dataclass
class User:
    id: str
    client: Client


def cloud_configured() -> None:
    if not all(os.getenv(key) for key in ("SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "SUPABASE_SECRET_KEY")):
        raise HTTPException(503, "Configure the Supabase URL, publishable key, and secret key on the API server.")


def require_user(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> User:
    if credentials is None:
        raise HTTPException(401, "Sign in to continue.", headers={"WWW-Authenticate": "Bearer"})
    cloud_configured()
    client = public_client()
    token = credentials.credentials
    account = client.auth.get_user(token)
    if account is None or account.user is None:
        raise HTTPException(401, "Sign in to continue.", headers={"WWW-Authenticate": "Bearer"})
    client.postgrest.auth(token)
    return User(str(account.user.id), client)


CurrentUser = Annotated[User, Depends(require_user)]
router = APIRouter()
public = APIRouter(dependencies=[Depends(cloud_configured)])


def workspace_role(user: User, workspace_id: UUID) -> str:
    rows = (user.client.table("support_members").select("role").eq("workspace_id", str(workspace_id))
            .eq("user_id", user.id).limit(1).execute().data)
    if not rows:
        raise HTTPException(404, NO_ACCESS)
    return rows[0]["role"]


def budget(bucket: str, limit: int) -> None:
    if not rpc(service_client(), "support_consume_budget", p_bucket=bucket, p_limit=limit):
        raise HTTPException(429, "Too many requests. Try again in a minute.", headers={"Retry-After": "60"})


def client_fingerprint(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    return sha256(host.encode()).hexdigest()


def email_auth_budget(action: str, request: Request, email: str, limit: int) -> None:
    # Streamlit shares a loopback address. Cap total traffic and individual addresses.
    budget(f"auth:{action}:{client_fingerprint(request)}", 60)
    email_hash = sha256(email.casefold().encode()).hexdigest()
    budget(f"auth:{action}:email:{email_hash}", limit)


def validate_request_size(request: Request) -> JSONResponse | None:
    if request.method != "POST":
        return None
    path = request.url.path.rstrip("/")
    upload_path = path.endswith("/documents")
    json_path = path.startswith("/auth/") or path.endswith("/questions") or path in {"/workspaces", "/workspaces/join"}
    if not (upload_path or json_path):
        return None
    length = request.headers.get("content-length", "")
    if not length.isascii() or not length.isdecimal() or len(length) > 10:
        return JSONResponse({"detail": "A valid Content-Length header is required."}, status_code=411)
    maximum = MAX_UPLOAD_BYTES + 65536 if upload_path else 16384
    if path.endswith("/questions"):
        maximum = 65536
    if int(length) > maximum:
        return JSONResponse({"detail": "The request body is too large."}, status_code=413)
    return None


@app.middleware("http")
async def log_request(request: Request, call_next):
    request_id = uuid4().hex
    start = perf_counter()
    response = validate_request_size(request)
    if response is None:
        response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    response.headers["Cache-Control"] = "no-store"
    route = getattr(request.scope.get("route"), "path", "unmatched")
    logger.info("request id=%s method=%s route=%s status=%s duration_ms=%.1f",
                request_id, request.method, route, response.status_code, (perf_counter() - start) * 1000)
    return response


@app.exception_handler(AuthApiError)
async def auth_error(_: Request, error: AuthApiError) -> JSONResponse:
    if error.code == "weak_password":
        return JSONResponse({"detail": "Choose a stronger password that meets the project’s password policy."}, status_code=400)
    if error.code == "email_address_invalid":
        return JSONResponse({"detail": "Enter a valid email address."}, status_code=400)
    if error.status == 429:
        return JSONResponse({"detail": "Too many sign-in attempts. Try again later."}, status_code=429)
    if error.status and error.status >= 500:
        return JSONResponse({"detail": "Sign-in is temporarily unavailable."}, status_code=502)
    return JSONResponse({"detail": "Sign-in failed or expired."}, status_code=401, headers={"WWW-Authenticate": "Bearer"})


@app.exception_handler(APIError)
@app.exception_handler(StorageException)
@app.exception_handler(httpx.HTTPError)
@app.exception_handler(AuthRetryableError)
async def upstream_error(_: Request, error: Exception) -> JSONResponse:
    code = getattr(error, "code", None)
    if code == "PT409":
        return JSONResponse({"detail": "The workspace or document limit was reached."}, status_code=409)
    if code == "42501":
        return JSONResponse({"detail": "This operation is not permitted."}, status_code=403)
    logger.warning("upstream_error kind=%s", type(error).__name__)
    return JSONResponse({"detail": "Supabase could not complete the request. Try again shortly."}, status_code=502)


@app.get("/health/live")
def live() -> dict:
    return {"status": "ok"}


@public.get("/health/ready")
def ready() -> dict:
    service_client().table("support_workspaces").select("id").limit(1).execute()
    return {"status": "ready"}


def session_tokens(session) -> dict:
    if session is None:
        raise HTTPException(401, "Sign-in failed or expired.")
    metadata = session.user.user_metadata or {}
    name = metadata.get("display_name") or metadata.get("full_name") or metadata.get("name")
    tokens = {
        "access_token": session.access_token,
        "refresh_token": session.refresh_token,
        "expires_at": session.expires_at,
        "email": session.user.email,
        "display_name": name.strip()[:80] if isinstance(name, str) else "",
    }
    return {**tokens, "browser_session": seal_session(tokens)}


@public.post("/auth/login")
def login(body: LoginRequest, request: Request) -> dict:
    email_auth_budget("login", request, body.email, 10)
    return session_tokens(public_client().auth.sign_in_with_password(body.model_dump()).session)


@public.post("/auth/signup", status_code=204)
def sign_up(body: SignUpRequest, request: Request) -> Response:
    email_auth_budget("signup", request, body.email, 3)
    try:
        credentials = {"email": body.email, "password": body.password}
        if body.display_name:
            credentials["options"] = {"data": {"display_name": body.display_name}}
        public_client().auth.sign_up(credentials)
    except AuthApiError as error:
        if error.code == "signup_disabled":
            raise HTTPException(403, "New account registration is currently closed.") from error
        if error.code not in {"user_already_exists", "email_exists", "email_address_not_authorized", "over_email_send_rate_limit"}:
            raise
    return Response(status_code=204)


@public.post("/auth/confirm", status_code=204)
def confirm_email(body: ConfirmEmailRequest, request: Request) -> Response:
    email_auth_budget("confirm", request, body.email, 8)
    verify_email_code(public_client(), body, "email")
    return Response(status_code=204)


@public.post("/auth/recovery", status_code=204)
def send_recovery_code(body: EmailRequest, request: Request) -> Response:
    email_auth_budget("recovery", request, body.email, 3)
    try:
        public_client().auth.reset_password_for_email(body.email)
    except AuthApiError as error:
        if error.code not in {"user_not_found", "email_address_not_authorized", "over_email_send_rate_limit"}:
            raise
    return Response(status_code=204)


def verify_email_code(client: Client, body: ConfirmEmailRequest, kind: Literal["email", "recovery"]) -> None:
    try:
        result = client.auth.verify_otp({"email": body.email, "token": body.code, "type": kind})
    except AuthApiError as error:
        if error.status in {400, 401, 403, 404, 422}:
            raise HTTPException(400, "That code is invalid or expired. Request a new code and try again.") from error
        raise
    if result.session is None:
        raise HTTPException(400, "That code is invalid or expired. Request a new code and try again.")


@public.post("/auth/recovery/complete", status_code=204)
def reset_password(body: ResetPasswordRequest, request: Request) -> Response:
    email_auth_budget("reset", request, body.email, 8)
    client = public_client()
    verify_email_code(client, body, "recovery")
    client.auth.update_user({"password": body.password})
    return Response(status_code=204)


@public.post("/auth/refresh")
def refresh(body: RefreshRequest, request: Request) -> dict:
    budget(f"refresh:{client_fingerprint(request)}", 30)
    return session_tokens(public_client().auth.refresh_session(body.refresh_token).session)


@public.post("/auth/restore")
def restore_session(body: RestoreSessionRequest, request: Request) -> dict:
    budget(f"auth:restore:{client_fingerprint(request)}", 120)
    try:
        tokens = open_session(body.ticket)
    except InvalidToken:
        raise HTTPException(401, "Session expired. Sign in again.") from None

    if (tokens.get("expires_at") or 0) > time() + 60:
        return {**tokens, "browser_session": body.ticket}
    return session_tokens(public_client().auth.refresh_session(tokens["refresh_token"]).session)


@router.get("/workspaces")
def list_workspaces(user: CurrentUser) -> list[dict]:
    return (user.client.table("support_members").select("role,workspace:support_workspaces(id,name)")
            .eq("user_id", user.id).execute().data)


@router.post("/workspaces", status_code=201)
def create_workspace(body: WorkspaceRequest, user: CurrentUser) -> dict:
    budget(f"workspace:{user.id}", 4)
    return {"id": rpc(user.client, "support_create_workspace", p_name=body.name)}


@router.post("/workspaces/{workspace_id}/invites", status_code=201)
def invite(workspace_id: UUID, user: CurrentUser) -> dict:
    if workspace_role(user, workspace_id) != "owner":
        raise HTTPException(403, "Only workspace owners can create invitations.")
    budget(f"invite:{user.id}", 6)
    code = token_urlsafe(24)
    rpc(user.client, "support_create_invite", p_workspace=str(workspace_id), p_hash=sha256(code.encode()).hexdigest())
    return {"code": code, "expires_in_hours": 24}


@router.post("/workspaces/join")
def join_workspace(body: InviteRequest, user: CurrentUser) -> dict:
    budget(f"join:{user.id}", 10)
    joined = rpc(user.client, "support_redeem_invite", p_hash=sha256(body.code.encode()).hexdigest())
    if not joined:
        raise HTTPException(404, "The invitation is invalid, expired, or already used.")
    return {"id": joined}


@router.get("/workspaces/{workspace_id}/documents")
def list_documents(workspace_id: UUID, user: CurrentUser, offset: Annotated[int, Query(ge=0)] = 0) -> list[dict]:
    workspace_role(user, workspace_id)
    return (user.client.table(DOCUMENTS).select(DOCUMENT_FIELDS).eq("workspace_id", str(workspace_id))
            .order("created_at", desc=True).order("id").range(offset, offset + 29).execute().data)


@router.post("/workspaces/{workspace_id}/documents", status_code=202)
def upload(workspace_id: UUID, file: Annotated[UploadFile, File()], user: CurrentUser) -> dict:
    workspace_role(user, workspace_id)
    budget(f"upload:{user.id}", 5)
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Choose a file of 10 MB or less.")
    try:
        filename = validate_upload(file.filename or "", data)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error

    extension = Path(filename).suffix.lower()
    media_type = "application/pdf" if extension == ".pdf" else "text/plain"
    row = rpc(user.client, "support_reserve_document", p_workspace=str(workspace_id),
              p_filename=filename, p_size=len(data), p_extension=extension)[0]
    service = service_client()
    try:
        service.storage.from_(BUCKET_NAME).upload(row["object_path"], data, {"content-type": media_type})
    except (StorageException, httpx.HTTPError):
        service.table(DOCUMENTS).update({"status": "failed", "error_code": "upload_failed"}).eq(
            "id", row["id"]).eq("status", "uploading").execute()
        raise
    queued = (service.table(DOCUMENTS).update({"status": "queued"}).eq("id", row["id"])
              .eq("status", "uploading").execute().data)
    if not queued:
        raise HTTPException(409, "The upload expired before it could be queued.")
    return {"id": row["id"], "filename": filename, "status": "queued"}


@router.get("/workspaces/{workspace_id}/documents/{document_id}/download")
def download(workspace_id: UUID, document_id: UUID, user: CurrentUser) -> dict:
    doc = document_for_user(user.client, str(workspace_id), str(document_id), "object_path,filename,status")
    if not doc or doc["status"] != "ready":
        raise HTTPException(404, NO_ACCESS)
    signed = service_client().storage.from_(BUCKET_NAME).create_signed_url(
        doc["object_path"], 60, {"download": doc["filename"]})
    return {"url": signed["signedURL"]}


def request_job(workspace_id: UUID, document_id: UUID, user: User, *, delete: bool) -> dict:
    workspace_role(user, workspace_id)
    budget(f"document-job:{user.id}", 15)
    changed = rpc(user.client, "support_request_document_job", p_workspace=str(workspace_id),
                  p_document=str(document_id), p_delete=delete)
    if not changed:
        doc = document_for_user(user.client, str(workspace_id), str(document_id))
        if not doc:
            raise HTTPException(404, NO_ACCESS)
        if delete and doc["status"] == "deleting":
            return {"status": "deleting"}
        raise HTTPException(409, "The document cannot be changed while in its current state.")
    return {"status": "deleting" if delete else "queued"}


@router.delete("/workspaces/{workspace_id}/documents/{document_id}", status_code=202)
def delete_document(workspace_id: UUID, document_id: UUID, user: CurrentUser) -> dict:
    return request_job(workspace_id, document_id, user, delete=True)


@router.post("/workspaces/{workspace_id}/documents/{document_id}/retry", status_code=202)
def retry_document(workspace_id: UUID, document_id: UUID, user: CurrentUser) -> dict:
    return request_job(workspace_id, document_id, user, delete=False)


@router.post("/workspaces/{workspace_id}/questions", response_model=SupportReply)
def ask(
    workspace_id: UUID, body: AskRequest, user: CurrentUser,
    gemini_api_key: Annotated[str | None, Header(alias="X-Gemini-API-Key")] = None,
) -> SupportReply:
    workspace_role(user, workspace_id)
    if body.document_id and not document_for_user(user.client, str(workspace_id), str(body.document_id), "id"):
        raise HTTPException(404, NO_ACCESS)
    budget(f"search:{user.id}", 60)
    if body.generate and gemini_api_key is not None and not fullmatch(r"[A-Za-z0-9_.-]{8,256}", gemini_api_key):
        raise HTTPException(422, "Enter a valid Gemini API key.")
    model = None
    if body.generate:
        budget(f"generate:{user.id}", 8)
        with handle_gemini_errors():
            model = create_gemini_model(gemini_api_key)
        if model is None:
            raise HTTPException(503, "Add a Gemini API key in the sidebar, or turn off Gemini in Search options.")

    with handle_gemini_errors():
        rewrite = create_query_chain(model) if model is not None and body.history else None
        query = contextual_search_question(body.question, body.history, rewrite)

    matches = search(user.client, str(workspace_id), query,
                     str(body.document_id) if body.document_id else None, body.mode, body.limit)
    with handle_gemini_errors():
        chain = create_answer_chain(model) if model is not None and matches else None
        reply = answer_question(query, matches, chain)
    return replace(reply, search_question=query)


@contextmanager
def handle_gemini_errors():
    try:
        yield
    except Exception as error:
        logger.warning("answer_error kind=%s", type(error).__name__)
        provider_error = error if isinstance(error, GeminiAPIError) else error.__cause__
        if isinstance(provider_error, GeminiAPIError):
            if provider_error.code in (400, 401, 403):
                raise HTTPException(422, "Gemini rejected the request. Check your API key and its Gemini API access.") from None
            if provider_error.code == 429:
                raise HTTPException(429, "The Gemini key reached its usage limit. Try later or use passage search.") from None
        raise HTTPException(502, "Gemini could not answer. Try again or use passage search.") from None


@public.post("/demo/questions", response_model=SupportReply)
def ask_demo(body: AskRequest, request: Request) -> SupportReply:
    workspace = os.getenv("DEMO_WORKSPACE_ID")
    if not workspace:
        raise HTTPException(404, "The sample demo is not enabled.")
    client = service_client()
    if not client.table("support_workspaces").select("id").eq("id", workspace).eq("is_demo", True).limit(1).execute().data:
        raise HTTPException(404, "The sample demo is not enabled.")
    budget(f"demo:{client_fingerprint(request)}", 15)
    query = contextual_search_question(body.question, body.history)
    matches = search(client, workspace, query, None, body.mode, min(body.limit, 5))
    return replace(answer_question(query, matches), search_question=query)


app.include_router(public)
app.include_router(router)
