set role authenticated;
select set_config('request.jwt.claim.sub', '11111111-1111-4111-8111-111111111111', false);
select set_config('support_test.workspace', support_create_workspace('Alpha')::text, false);
select set_config('support_test.document', id::text, false)
from support_reserve_document(current_setting('support_test.workspace')::uuid, 'manual.pdf', 123, '.pdf');

select set_config('request.jwt.claim.sub', '22222222-2222-4222-8222-222222222222', false);
do $$
begin
  if exists (select 1 from support_documents) then raise exception 'Document leaked across workspaces'; end if;
  if support_request_document_job(current_setting('support_test.workspace')::uuid,
      current_setting('support_test.document')::uuid, true) then raise exception 'Unauthorized delete'; end if;
  if has_function_privilege('authenticated', 'public.support_claim_job()', 'execute') then
    raise exception 'User can execute worker functions';
  end if;
end;
$$;

reset role;
set role service_role;
update support_documents set status = 'queued';
do $$
declare
  first_job support_documents;
  reclaimed support_documents;
  semantic_vector text := to_json(array[1] || array_fill(0, array[383]))::text;
  code_vector text := to_json(array[0,1] || array_fill(0, array[382]))::text;
  chunks jsonb;
begin
  select * into first_job from support_claim_job();
  if first_job.id is null or first_job.attempts <> 1 then raise exception 'Job was not claimed'; end if;
  if exists (select 1 from support_claim_job()) then raise exception 'An active lease was claimed twice'; end if;
  update support_documents set lease_until = now() - interval '1 second' where id = first_job.id;
  select * into reclaimed from support_claim_job();
  if reclaimed.id is null or reclaimed.attempts <> 2 then raise exception 'Expired lease was not recovered'; end if;
  chunks := jsonb_build_array(
    jsonb_build_object('chunk_number', 0, 'content', 'General log-in advice', 'page', 0, 'embedding', semantic_vector),
    jsonb_build_object('chunk_number', 1, 'content', 'ERR-1042 means the account is locked', 'page', 4, 'embedding', code_vector)
  );
  if support_finish_index(first_job.id, first_job.job_token, chunks) then
    raise exception 'An expired worker overwrote an active job';
  end if;
  if not support_finish_index(reclaimed.id, reclaimed.job_token, chunks) then raise exception 'Index did not finish'; end if;
  if not support_consume_budget('test', 1) or support_consume_budget('test', 1) then raise exception 'Budget was bypassed'; end if;
end;
$$;

reset role;
set role authenticated;
do $$
declare
  space uuid := current_setting('support_test.workspace')::uuid;
  vec extensions.vector := (to_json(array[1] || array_fill(0, array[383]))::text)::extensions.vector;
begin
  if exists (select 1 from support_match_chunks(space, vec, 'ERR-1042')) then raise exception 'Search leaked passages'; end if;
  perform set_config('request.jwt.claim.sub', '11111111-1111-4111-8111-111111111111', false);
  if (select page from support_match_chunks(space, vec, 'ERR-1042', null, 'hybrid', 1)) is distinct from 4 then
    raise exception 'Hybrid did not prioritize the exact code';
  end if;
  if (select page from support_match_chunks(space, vec, 'ERR-1042', null, 'vector', 1)) is distinct from 0 then
    raise exception 'Vector-only baseline was altered';
  end if;
  perform support_create_invite(space, repeat('a', 64));
  perform set_config('request.jwt.claim.sub', '22222222-2222-4222-8222-222222222222', false);
  if support_redeem_invite(repeat('a', 64)) is distinct from space then raise exception 'Invite failed'; end if;
  if support_redeem_invite(repeat('a', 64)) is not null then raise exception 'Invite was reused'; end if;
  if not exists (select 1 from support_match_chunks(space, vec, 'ERR-1042')) then raise exception 'Member cannot search'; end if;
  if not support_request_document_job(space, current_setting('support_test.document')::uuid, true) then
    raise exception 'Delete could not be queued';
  end if;
  if exists (select 1 from support_match_chunks(space, vec, 'ERR-1042')) then raise exception 'Deleting document is still searchable'; end if;
end;
$$;

reset role;
set role service_role;
do $$
declare job support_documents;
begin
  select * into job from support_claim_job();
  if job.status is distinct from 'deleting' or not support_finish_delete(job.id, job.job_token) then
    raise exception 'Delete job did not finish';
  end if;
  if exists (select 1 from support_chunks) then raise exception 'Deleted chunks were retained'; end if;
end;
$$;
reset role;

insert into support_documents (workspace_id, filename, object_path, size_bytes, status)
values (current_setting('support_test.workspace')::uuid, 'previous.txt', 'previous.txt', 1, 'ready');

set role authenticated;
select set_config('request.jwt.claim.sub', '11111111-1111-4111-8111-111111111111', false);
do $$
declare upload support_documents;
begin
  select * into upload from support_reserve_document(current_setting('support_test.workspace')::uuid, 'temporary.txt', 1, '.txt');
  if upload.expires_at is distinct from now() + interval '168 hours' then
    raise exception 'New private upload must expire in seven days';
  end if;
  if has_function_privilege('authenticated', 'public.support_queue_expired_documents()', 'execute') then
    raise exception 'Users can enqueue expired documents';
  end if;
end;
$$;
reset role;

update support_documents set expires_at = now() - interval '1 second', status = 'ready'
where filename = 'temporary.txt';
set role authenticated;
do $$
begin
  if exists (select 1 from support_documents where filename = 'temporary.txt') then
    raise exception 'Expired uploads remain visible';
  end if;
  if not exists (select 1 from support_documents where filename = 'previous.txt') then
    raise exception 'Existing upload was hidden';
  end if;
end;
$$;
reset role;

set role service_role;
do $$
declare job support_documents;
begin
  if support_queue_expired_documents() <> 1 or support_queue_expired_documents() <> 0 then
    raise exception 'Expiry scan failed to enqueue the upload once';
  end if;
  select * into job from support_claim_job();
  if job.filename is distinct from 'temporary.txt' or job.status is distinct from 'deleting'
    or not support_finish_delete(job.id, job.job_token) then
    raise exception 'Expired upload did not use the delete queue';
  end if;
end;
$$;
reset role;
