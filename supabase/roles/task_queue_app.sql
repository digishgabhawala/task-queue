-- Least-privilege login for the Task Queue API. PREPARED, NOT APPLIED.
--
-- Today the API connects as `postgres`, which owns every schema (showrun,
-- linkedin, platform, demo_reel) and skips row-level security. This login
-- reaches only the queue tables and reads platform.profiles (approval check
-- for self-service worker keys). It is not in supabase/migrations on
-- purpose: `supabase db push` must not create logins.
--
-- Apply (owner, when ready), on port 5432 only, never 6543:
--   psql "$DIRECT_URL" -v ON_ERROR_STOP=1 -f supabase/roles/task_queue_app.sql
--   alter role task_queue_app with password '<new>';   -- typed by you, never committed
-- Then switch DATABASE_URL (pooler user `task_queue_app.<project-ref>`).
-- pg_cron cleanup jobs keep running as postgres. Safe to run again; run it
-- again after a migration adds a queue table.

begin;

do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'task_queue_app') then
    create role task_queue_app login noinherit;
  end if;
end
$$;

grant usage on schema public to task_queue_app;
grant usage on schema platform to task_queue_app;
grant select, insert, update, delete
  on public.tasks, public.workers, public.artifacts, public.worker_keys, public.task_events
  to task_queue_app;
grant usage, select on all sequences in schema public to task_queue_app;
grant select on platform.profiles to task_queue_app;

do $$
declare
  tbl text;
begin
  foreach tbl in array array['tasks', 'workers', 'artifacts', 'worker_keys', 'task_events'] loop
    execute format('drop policy if exists task_queue_app_all on public.%I', tbl);
    execute format(
      'create policy task_queue_app_all on public.%I for all to task_queue_app using (true) with check (true)',
      tbl);
  end loop;
  drop policy if exists task_queue_app_read on platform.profiles;
  create policy task_queue_app_read on platform.profiles for select to task_queue_app using (true);
end
$$;

commit;
