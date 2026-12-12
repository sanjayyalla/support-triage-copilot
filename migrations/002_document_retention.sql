begin;

alter table public.support_documents add column expires_at timestamptz;
create index support_documents_expiry on public.support_documents (expires_at)
  where expires_at is not null;

alter policy support_read_document on public.support_documents using (
  (expires_at is null or expires_at > now())
  and exists (select 1 from public.support_members m where m.workspace_id = support_documents.workspace_id)
);

create or replace function public.support_reserve_document(p_workspace uuid, p_filename text, p_size integer, p_extension text)
returns setof public.support_documents language plpgsql security definer set search_path = '' as $$
declare
  new_id uuid := gen_random_uuid();
  demo_workspace boolean;
begin
  if not exists (select 1 from public.support_members where workspace_id = p_workspace and user_id = auth.uid()) then
    raise insufficient_privilege;
  end if;
  if p_extension not in ('.txt', '.pdf') then raise invalid_parameter_value; end if;
  select is_demo into demo_workspace from public.support_workspaces where id = p_workspace for update;
  if (select count(*) from public.support_documents where workspace_id = p_workspace) >= 30 then
    raise exception 'Workspace document limit reached' using errcode = 'PT409';
  end if;
  return query insert into public.support_documents (id, workspace_id, filename, object_path, size_bytes, status, expires_at)
    values (new_id, p_workspace, p_filename, p_workspace || '/' || new_id || '/original' || p_extension, p_size,
      'uploading', case when not demo_workspace then now() + interval '168 hours' end)
    returning *;
end;
$$;

create function public.support_queue_expired_documents() returns integer
language sql set search_path = '' as $$
  with expired as (
    select id from public.support_documents
    where expires_at <= now()
      and status <> 'deleting'
      and (status <> 'uploading' or created_at < now() - interval '15 minutes')
      and (status <> 'processing' or coalesce(lease_until, available_at) <= now())
      and (status <> 'delete_failed' or available_at <= now() - interval '1 hour')
    order by expires_at, id
    for update skip locked limit 50
  ), queued as (
    update public.support_documents d
    set status = 'deleting', available_at = now(), lease_until = null,
      job_token = null, attempts = 0, error_code = null
    from expired e where d.id = e.id returning 1
  )
  select count(*)::integer from queued;
$$;

revoke execute on function public.support_queue_expired_documents() from public, anon, authenticated;
grant execute on function public.support_queue_expired_documents() to service_role;

commit;
