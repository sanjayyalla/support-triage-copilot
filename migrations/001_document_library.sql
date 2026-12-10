begin;

create schema if not exists extensions;
create extension if not exists vector with schema extensions;
grant usage on schema extensions to authenticated, service_role;

insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('support-documents', 'support-documents', false, 10485760, array['application/pdf', 'text/plain'])
on conflict (id) do update set public = false,
  file_size_limit = excluded.file_size_limit, allowed_mime_types = excluded.allowed_mime_types;

create table public.support_workspaces (
  id uuid primary key default gen_random_uuid(),
  name text not null check (char_length(btrim(name)) between 1 and 80),
  is_demo boolean not null default false
);

create table public.support_members (
  workspace_id uuid references public.support_workspaces on delete cascade,
  user_id uuid references auth.users on delete cascade,
  role text not null check (role in ('owner', 'member')),
  primary key (workspace_id, user_id)
);
create index support_members_user on public.support_members (user_id);

create table public.support_invites (
  code_hash text primary key check (code_hash ~ '^[a-f0-9]{64}$'),
  workspace_id uuid not null references public.support_workspaces on delete cascade,
  expires_at timestamptz not null default now() + interval '1 day'
);

create table public.support_documents (
  id uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references public.support_workspaces on delete cascade,
  filename text not null check (char_length(filename) between 1 and 240),
  object_path text not null unique,
  size_bytes integer not null check (size_bytes between 1 and 10485760),
  status text not null check (status in ('uploading', 'queued', 'processing', 'ready', 'failed', 'deleting', 'delete_failed')),
  chunk_count integer not null default 0,
  error_code text,
  attempts integer not null default 0,
  job_token uuid,
  lease_until timestamptz,
  available_at timestamptz not null default now(),
  created_at timestamptz not null default now()
);
create index support_documents_workspace on public.support_documents (workspace_id, created_at desc);
create index support_documents_queue on public.support_documents (available_at)
  where status in ('queued', 'processing', 'deleting');

create table public.support_chunks (
  document_id uuid not null references public.support_documents on delete cascade,
  chunk_number integer not null,
  content text not null,
  page integer check (page >= 0),
  embedding extensions.vector(384) not null,
  terms tsvector generated always as (to_tsvector('english', content)) stored,
  primary key (document_id, chunk_number)
);
create index support_chunks_terms on public.support_chunks using gin (terms);

create table public.support_rate_limits (
  bucket text primary key,
  window_start timestamptz not null,
  hits integer not null
);

alter table public.support_workspaces enable row level security;
alter table public.support_members enable row level security;
alter table public.support_invites enable row level security;
alter table public.support_documents enable row level security;
alter table public.support_chunks enable row level security;
alter table public.support_rate_limits enable row level security;

revoke all on public.support_workspaces, public.support_members, public.support_invites,
  public.support_documents, public.support_chunks, public.support_rate_limits from public, anon, authenticated;
grant select on public.support_workspaces, public.support_members, public.support_documents, public.support_chunks to authenticated;
grant all on public.support_workspaces, public.support_members, public.support_invites,
  public.support_documents, public.support_chunks, public.support_rate_limits to service_role;

create policy support_read_membership on public.support_members for select to authenticated using (user_id = (select auth.uid()));
create policy support_read_workspace on public.support_workspaces for select to authenticated using (
  exists (select 1 from public.support_members m where m.workspace_id = id)
);
create policy support_read_document on public.support_documents for select to authenticated using (
  exists (select 1 from public.support_members m where m.workspace_id = support_documents.workspace_id)
);
create policy support_read_chunk on public.support_chunks for select to authenticated using (
  exists (select 1 from public.support_documents d where d.id = document_id and d.status = 'ready')
);

create function public.support_create_workspace(p_name text) returns uuid
language plpgsql security definer set search_path = '' as $$
declare new_id uuid;
begin
  if auth.uid() is null then raise insufficient_privilege; end if;
  perform pg_advisory_xact_lock(hashtextextended(auth.uid()::text, 0));
  if (select count(*) from public.support_members where user_id = auth.uid() and role = 'owner') >= 10 then
    raise exception 'Workspace ownership limit reached' using errcode = 'PT409';
  end if;
  insert into public.support_workspaces(name) values (btrim(p_name)) returning id into new_id;
  insert into public.support_members values (new_id, auth.uid(), 'owner');
  return new_id;
end;
$$;

create function public.support_create_invite(p_workspace uuid, p_hash text) returns void
language plpgsql security definer set search_path = '' as $$
begin
  if not exists (select 1 from public.support_members
      where workspace_id = p_workspace and user_id = auth.uid() and role = 'owner') then
    raise insufficient_privilege;
  end if;
  delete from public.support_invites where workspace_id = p_workspace and expires_at < now();
  insert into public.support_invites(code_hash, workspace_id) values (p_hash, p_workspace);
end;
$$;

create function public.support_redeem_invite(p_hash text) returns uuid
language plpgsql security definer set search_path = '' as $$
declare joined uuid;
begin
  if auth.uid() is null then raise insufficient_privilege; end if;
  delete from public.support_invites where code_hash = p_hash and expires_at > now()
    returning workspace_id into joined;
  if joined is null then return null; end if;
  insert into public.support_members values (joined, auth.uid(), 'member') on conflict do nothing;
  return joined;
end;
$$;

create function public.support_reserve_document(p_workspace uuid, p_filename text, p_size integer, p_extension text)
returns setof public.support_documents language plpgsql security definer set search_path = '' as $$
declare new_id uuid := gen_random_uuid();
begin
  if not exists (select 1 from public.support_members where workspace_id = p_workspace and user_id = auth.uid()) then
    raise insufficient_privilege;
  end if;
  if p_extension not in ('.txt', '.pdf') then raise invalid_parameter_value; end if;
  perform 1 from public.support_workspaces where id = p_workspace for update;
  if (select count(*) from public.support_documents where workspace_id = p_workspace) >= 30 then
    raise exception 'Workspace document limit reached' using errcode = 'PT409';
  end if;
  return query insert into public.support_documents (id, workspace_id, filename, object_path, size_bytes, status)
    values (new_id, p_workspace, p_filename, p_workspace || '/' || new_id || '/original' || p_extension, p_size, 'uploading')
    returning *;
end;
$$;

create function public.support_request_document_job(p_workspace uuid, p_document uuid, p_delete boolean)
returns boolean language plpgsql security definer set search_path = '' as $$
begin
  if not exists (select 1 from public.support_members where workspace_id = p_workspace and user_id = auth.uid()) then
    return false;
  end if;
  update public.support_documents
    set status = case when p_delete then 'deleting' else 'queued' end,
        lease_until = null, job_token = null, attempts = 0, available_at = now(), error_code = null
    where id = p_document and workspace_id = p_workspace and (
      (p_delete and status not in ('uploading', 'deleting')) or
      (not p_delete and status = 'failed' and coalesce(error_code, '') not in ('unreadable_document', 'upload_failed'))
    );
  return found;
end;
$$;

create function public.support_claim_job() returns setof public.support_documents
language plpgsql set search_path = '' as $$
begin
  update public.support_documents set status = 'failed', error_code = 'upload_interrupted'
    where status = 'uploading' and created_at < now() - interval '15 minutes';
  update public.support_documents
    set status = case when status = 'deleting' then 'delete_failed' else 'failed' end,
        error_code = 'attempts_exhausted', lease_until = null, job_token = null
    where status in ('processing', 'deleting') and attempts >= 3 and lease_until <= now();

  return query with candidate as (
    select id from public.support_documents where attempts < 3 and (
      (status = 'queued' and available_at <= now()) or
      (status in ('processing', 'deleting') and coalesce(lease_until, available_at) <= now())
    ) order by available_at, id for update skip locked limit 1
  ) update public.support_documents as d
    set status = case when d.status = 'deleting' then 'deleting' else 'processing' end,
        attempts = attempts + 1, job_token = gen_random_uuid(), lease_until = now() + interval '10 minutes'
    from candidate c where d.id = c.id returning d.*;
end;
$$;

create function public.support_finish_index(p_document uuid, p_token uuid, p_chunks jsonb) returns boolean
language plpgsql set search_path = '' as $$
begin
  perform 1 from public.support_documents where id = p_document and job_token = p_token
    and status = 'processing' and lease_until > now() for update;
  if not found then return false; end if;
  if jsonb_array_length(p_chunks) not between 1 and 600 then raise invalid_parameter_value; end if;
  delete from public.support_chunks where document_id = p_document;
  insert into public.support_chunks (document_id, chunk_number, content, page, embedding)
    select p_document, c.chunk_number, c.content, c.page, c.embedding::extensions.vector(384)
    from jsonb_to_recordset(p_chunks) as c(chunk_number integer, content text, page integer, embedding text);
  update public.support_documents set status = 'ready', chunk_count = jsonb_array_length(p_chunks),
    lease_until = null, job_token = null, error_code = null where id = p_document;
  return true;
end;
$$;

create function public.support_finish_delete(p_document uuid, p_token uuid) returns boolean
language plpgsql set search_path = '' as $$
begin
  delete from public.support_documents where id = p_document and job_token = p_token
    and status = 'deleting' and lease_until > now();
  return found;
end;
$$;

create function public.support_fail_job(p_document uuid, p_token uuid, p_error text, p_retry boolean) returns boolean
language plpgsql set search_path = '' as $$
begin
  update public.support_documents
    set status = case when p_retry and attempts < 3 then
        case when status = 'deleting' then 'deleting' else 'queued' end
        else case when status = 'deleting' then 'delete_failed' else 'failed' end end,
      job_token = null, lease_until = null, error_code = p_error,
      available_at = now() + (5 * power(2, attempts)) * interval '1 second'
    where id = p_document and job_token = p_token and status in ('processing', 'deleting') and lease_until > now();
  return found;
end;
$$;

create function public.support_match_chunks(p_workspace uuid, p_embedding extensions.vector, p_question text,
    p_document uuid default null, p_mode text default 'hybrid', p_limit integer default 5)
returns table (document_id uuid, filename text, content text, page integer)
language sql stable set search_path = '' as $$
  with ready as not materialized (
    select id, filename from public.support_documents where workspace_id = p_workspace and status = 'ready'
      and (p_document is null or id = p_document)
  ), semantic as (
    select c.document_id, c.chunk_number,
      row_number() over (order by c.embedding operator(extensions.<=>) p_embedding, c.document_id, c.chunk_number) as rank
    from public.support_chunks c join ready d on d.id = c.document_id
    order by rank limit 25
  ), lexical as (
    select c.document_id, c.chunk_number,
      row_number() over (order by ts_rank_cd(c.terms, q.value) desc, c.document_id, c.chunk_number) as rank
    from public.support_chunks c join ready d on d.id = c.document_id
    cross join lateral (select websearch_to_tsquery('english', p_question) as value) q
    where p_mode = 'hybrid' and c.terms @@ q.value
    order by rank limit 25
  ), ranked as (
    select document_id, chunk_number, sum(weight) as score from (
      select document_id, chunk_number, 1.0 / (60 + rank) as weight from semantic
      union all select document_id, chunk_number, 1.0 / (60 + rank) from lexical
    ) candidates group by document_id, chunk_number
  )
  select c.document_id, d.filename, c.content, c.page from ranked r
  join public.support_chunks c using (document_id, chunk_number) join ready d on d.id = c.document_id
  order by r.score desc, c.document_id, c.chunk_number limit least(greatest(p_limit, 1), 10);
$$;

create function public.support_consume_budget(p_bucket text, p_limit integer) returns boolean
language plpgsql set search_path = '' as $$
begin
  insert into public.support_rate_limits as b (bucket, window_start, hits)
    values (p_bucket, date_trunc('minute', now()), 1)
  on conflict (bucket) do update set window_start = excluded.window_start,
    hits = case when b.window_start = excluded.window_start then b.hits + 1 else 1 end
    where b.window_start <> excluded.window_start or b.hits < p_limit;
  return found;
end;
$$;

revoke execute on function public.support_create_workspace(text), public.support_create_invite(uuid, text),
  public.support_redeem_invite(text), public.support_reserve_document(uuid, text, integer, text),
  public.support_request_document_job(uuid, uuid, boolean), public.support_claim_job(),
  public.support_finish_index(uuid, uuid, jsonb), public.support_finish_delete(uuid, uuid),
  public.support_fail_job(uuid, uuid, text, boolean),
  public.support_match_chunks(uuid, extensions.vector, text, uuid, text, integer),
  public.support_consume_budget(text, integer) from public, anon, authenticated;
grant execute on function public.support_create_workspace(text), public.support_create_invite(uuid, text),
  public.support_redeem_invite(text), public.support_reserve_document(uuid, text, integer, text),
  public.support_request_document_job(uuid, uuid, boolean) to authenticated;
grant execute on function public.support_match_chunks(uuid, extensions.vector, text, uuid, text, integer) to authenticated, service_role;
grant execute on function public.support_claim_job(), public.support_finish_index(uuid, uuid, jsonb),
  public.support_finish_delete(uuid, uuid), public.support_fail_job(uuid, uuid, text, boolean),
  public.support_consume_budget(text, integer) to service_role;

commit;
