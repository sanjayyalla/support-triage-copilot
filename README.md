# Support Triage Copilot

A document Q&A app for support teams. Upload PDFs or text files, watch them index, and ask questions with source citations. The public demo searches a curated sample library. Signed-in teams can maintain their own libraries and optionally get Gemini answers or draft handoffs.

Inspired by the [Customer Support Agent in 500 AI Agents Projects](https://github.com/ashishpatel26/500-AI-Agents-Projects/tree/main/agents/13-customer-support-agent).

The bundled LibreOffice sample is by the LibreOffice Documentation Team. Its copyright and redistribution terms are in the PDF. [Original Introducing LibreOffice chapter](https://books.libreoffice.org/assets/Uploads/Documentation/en/GS5.0/PDF/GS5001-IntroducingLibreOffice.pdf)

```mermaid
flowchart LR
  UI[Streamlit] --> API[FastAPI]
  API --> Auth[Supabase Auth]
  API --> Storage[Private Storage bucket]
  API --> DB[Postgres, pgvector and job state]
  Worker[Python worker] --> Storage
  Worker --> DB
  API --> Gemini[Optional Gemini answer]
```

## Set up Supabase when you're ready

1. Create a project on the Supabase Free plan. Apply the [library migration](migrations/001_document_library.sql), then the [retention migration](migrations/002_document_retention.sql) in its SQL Editor. For a project that already has the current library schema, apply only the retention migration.
2. Configure the [email authentication settings](#configure-sign-up-and-password-reset) for self-service accounts. For an invite-only pilot, disable public sign-ups and create confirmed accounts under **Authentication → Users**. Workspace owners can share one-use workspace invitations with confirmed users.
3. Copy `.env.example` to `.env`. Set the project URL, publishable key, and server-side secret key. The UI needs only `COPILOT_API_URL`. [Supabase API keys](https://supabase.com/docs/guides/getting-started/api-keys)
4. Start the app, sign in, and create a workspace. Upload one of the sample files in `knowledge_base/`. Wait for the worker to process it, then refresh document status. When it is **Ready**, ask a question and open **View sources**.

```powershell
Copy-Item .env.example .env
docker compose up --build
```

Open [Streamlit](http://127.0.0.1:8501) and [Swagger](http://127.0.0.1:8000/docs). Swagger accepts the `access_token` returned by `POST /auth/login` through **Authorize**.

### Run without Docker on Windows

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Start these commands in separate PowerShell windows in the project folder.

```powershell
.\.venv\Scripts\python.exe -m uvicorn support_copilot.api:app --env-file .env
.\.venv\Scripts\python.exe -m support_copilot.worker
.\.venv\Scripts\python.exe -m streamlit run app.py
```

FastEmbed downloads its model on first use. The model cache is local. The library's originals, chunks, embeddings, and indexing state live in Supabase.

### Configure sign-up and password reset

1. In Supabase **Authentication → Sign In / Providers**, enable the email provider, **Allow new users to sign up**, and **Confirm email**.
2. In **Authentication → Email**, edit **Confirm signup** and **Reset password**. Use the following HTML in the respective message bodies so users can enter a one-time code in the app. [Supabase email templates](https://supabase.com/docs/guides/auth/auth-email-templates)

   ```html
   <h2>Verify your Support Triage Copilot account</h2>
   <p>Enter this code on the Sign up screen: <strong>{{ .Token }}</strong></p>
   ```

   ```html
   <h2>Reset your Support Triage Copilot password</h2>
   <p>Enter this code on the Forgot password screen: <strong>{{ .Token }}</strong></p>
   <p>If you did not request a reset, you can ignore this email.</p>
   ```

3. For public email delivery, configure an SMTP provider in the same section. Supabase’s built-in email sender only delivers to the project team, and its shared limit applies to both flows. Custom SMTP is supported on Supabase Free. [Supabase SMTP setup](https://supabase.com/docs/guides/auth/auth-smtp)
4. In Streamlit, select **Sign up**, verify the email code, then choose **Sign in**. To test recovery, select **Forgot password**, enter the emailed code and a new password, then sign in with the new password.

### Enable the public portfolio demo

Create a separate workspace and upload only the bundled sample files into it. Record its workspace ID from `GET /workspaces`, then mark that specific workspace as public-demo content in the Supabase SQL Editor.

```sql
update public.support_workspaces set is_demo = true
where id = '<sample workspace UUID>';
```

Set `DEMO_WORKSPACE_ID` to that ID on the API server and restart it. The guest endpoint can search that workspace only. It performs passage retrieval without using the Gemini key. Use a separate private workspace for uploads and team testing.

### Document retention

New private uploads expire seven days after upload. Expired documents disappear from the library and search. The worker checks for expired documents about once per minute while running, removes originals from Supabase Storage, and deletes the metadata and indexed passages. If the worker is asleep, it picks up cleanup when it resumes. Existing uploads and public sample documents keep their original retention.

### Use Gemini with your own key

In a signed-in Streamlit session, open **Gemini API key** in the sidebar and enter a key from [Google AI Studio](https://aistudio.google.com/apikey). In your private workspace, open **Search options** and switch on **Generate an answer with Gemini**. Search retrieves matching passages, then Gemini uses those passages to write a cited answer.

The key lives in the Streamlit session. **Remove Gemini key** or **Sign out** clears it. Generated answers send the question and matching excerpts to Google and use the key's quota. Self-hosted operators can optionally set `GOOGLE_API_KEY` as a default when a user supplies no key. The public sample search uses passage retrieval only.

### Ask follow-up questions

The app uses the last four turns in the current workspace conversation. With Gemini enabled, LangChain rewrites follow-ups into standalone queries before retrieval. Passage search also uses recent context for common references. Each turn retrieves fresh passages, and answer citations refer to those passages. Conversation history lives in the current Streamlit session. **Clear conversation**, switching workspaces, or signing out starts a fresh conversation.

### Public preview and hosting

The [GitHub Pages preview](https://sanjayyalla.github.io/support-triage-copilot/) searches bundled excerpts in the browser and shows their sources. It works independently of Streamlit and Supabase. Share it alongside the [full app](https://support-triage-copilot.streamlit.app/) so viewers can see the demo while the free services are asleep.

To host the preview on a fork, set **Settings → Pages → Deploy from a branch** to `main` and `/docs`. The full app can hibernate on Streamlit Community Cloud after inactivity. Supabase Free can also pause. To remove both inactivity limits from the full app, run the app and worker on an always-running host and use a Supabase plan without inactivity pausing. [Streamlit hibernation](https://docs.streamlit.io/deploy/streamlit-community-cloud/manage-your-app#app-hibernation) · [Supabase project pausing](https://supabase.com/docs/guides/platform/free-project-pausing)

## Read the code in this order

| Flow | Start here | Follow it to |
| --- | --- | --- |
| Sign in and isolate workspaces | `require_user()` and `workspace_role()` in [api.py](support_copilot/api.py) | Supabase validates the token. PostgreSQL applies row-level security to membership, documents, and chunks. |
| Upload and index | `upload()` in [api.py](support_copilot/api.py) | Private file upload, durable job state, then `process_job()` in [worker.py](support_copilot/worker.py). |
| Recover a job | `support_claim_job()` in the [migration](migrations/001_document_library.sql) | A worker claims a lease. If it stops, another worker can reclaim the job after expiry. A lease token prevents expired workers from committing results. |
| Search and cite | `ask()` in [api.py](support_copilot/api.py) | [supabase_store.py](support_copilot/supabase_store.py) embeds the query and calls `support_match_chunks`. [answers.py](support_copilot/answers.py) attaches original excerpts and PDF page numbers. |
| Use the app | [app.py](app.py) | The UI calls the API for sign-in, workspace selection, indexing status, search, and original file downloads. |

### Hybrid search

Vector search compares meaning. “I can't sign in” can match a passage titled “Account access.” PostgreSQL full-text search looks at terms, which is useful for distinctive words or an error code like `ERR-1042`. Hybrid search runs both and merges their ranked lists. A result gets `1 / (60 + rank)` from each list it appears in, so passages near the top of both lists get a boost. The UI lets you switch to **Vector only** and compare. [Supabase hybrid search guide](https://supabase.com/docs/guides/ai/hybrid-search)

## Verify and evaluate

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

GitHub Actions runs the Python tests, exercises the SQL migration against PostgreSQL with pgvector, and builds the Docker image. The SQL checks cover cross-workspace isolation, single-use invitations, expired worker leases, hybrid ranking, and deletion.

The [evaluation set](evaluation/questions.json) contains 24 questions with expected filenames or PDF pages and six questions outside the sample corpus. After indexing all bundled documents in the public demo, run:

```powershell
.\.venv\Scripts\python.exe -m evaluation.run
```

The runner reports retrieval hit rate at five, p95 API latency, and missed questions for vector and hybrid search. To measure generated citations and handoffs, use `--workspace <UUID> --generate` with the same files in a private workspace. Supply a current Supabase access token when prompted. The runner respects the API rate limits. It checks citation source and page against the labels. Review the answer text separately for factual correctness.

In a local run with FastEmbed and pgvector, both search modes found the expected source or page within the top five for 24 of 24 answerable questions. The SQL regression case checks the ranking change on a distinctive error code. Hosted latency and live generated answers still need to be measured after setup.

## Deploy and operate

For a free portfolio deployment, push this repository to GitHub and create a Streamlit Community Cloud app with `streamlit_cloud.py` as the entry point and Python 3.12. Enter the Supabase values and optional `DEMO_WORKSPACE_ID` as root-level entries in **Advanced settings → Secrets**. The entry point starts the API on loopback and runs the worker in the same process, so the public URL exposes the Streamlit UI. When the host sleeps, indexing pauses and jobs remain in Supabase. [Community Cloud deployment](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/deploy) · [Secrets](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/secrets-management)

- Build the Docker image once. Run the API and worker as separate services, using the Dockerfile's default API command and `python -m support_copilot.worker` for the worker. Put the API behind HTTPS. Run the UI container separately or point a hosted Streamlit app to the HTTPS API via `COPILOT_API_URL`. Apply the migration before starting the services.
- Monitor `/health/live`, `/health/ready`, API error rates, and worker logs for `document_job_failed` and `worker_poll_failed`. The API logs a request ID and elapsed time. The UI shows failed indexing and deletion. Failed transient jobs retry up to three total attempts, with backoff. Deleting a document immediately hides it from search, and the worker removes the file and its database rows.
- Keep an independent export of important original documents. If recovering into a fresh project, apply the migration, recreate users and workspaces, and re-upload those originals to rebuild the index. Verify a known citation and a two-account isolation check before restoring traffic.
- Use Supabase Free for the portfolio demo. It has resource limits and can pause inactive projects. A public AWS deployment can add hosting costs. [Supabase pricing](https://supabase.com/pricing) · [AWS Fargate pricing](https://aws.amazon.com/fargate/pricing/)

For a LinkedIn walkthrough, show a PDF progressing from **Queued** to **Ready**, compare hybrid and vector results, open a cited page, and show an unsupported question becoming a handoff. Publish the results you measured on the deployed setup.
