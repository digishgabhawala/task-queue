-- Activity log: who submitted each task, which worker (and which human, for a
-- self-service key) claimed it, and how it ended. It answers "who saw my
-- data?". Only identities and times are stored, never payloads, results or
-- errors. There is no foreign key to tasks on purpose: tasks are deleted after
-- their short retention, while the log is kept for 90 days (owner to confirm).
create table public.task_events (
  id bigint generated always as identity primary key,
  task_id uuid not null,
  task_type text not null,
  event text not null check (event in ('submitted', 'claimed', 'completed', 'failed', 'reclaimed')),
  actor text not null,
  actor_user_id uuid,
  worker_id text,
  created_at timestamptz not null default now()
);
create index task_events_task_id_idx on public.task_events (task_id);
create index task_events_created_at_idx on public.task_events (created_at);

-- Who submitted the task, so a producer reads only its own tasks. Older rows
-- stay null and remain readable as before.
alter table public.tasks add column submitted_by text;

alter table public.task_events enable row level security;
revoke all privileges on table public.task_events from anon, authenticated;

select cron.schedule(
  'task-queue-cleanup-task-events',
  '15 3 * * *',
  $$ delete from public.task_events where created_at < now() - interval '90 days' $$
);
