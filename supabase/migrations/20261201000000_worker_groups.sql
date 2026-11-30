-- Queue controls (security Phase B, Option 3: groups, private by default).
--
-- A task may name the person behind it (owner_user_id). When TASK_PLACEMENT is
-- "groups", a user's worker key takes a task only if it is that user's own
-- task, or the task's owner and the key's owner share a group in which the
-- owner has switched on "let this group's machines run my tasks" and the key's
-- owner has switched on "let my machines run this group's tasks". Operator
-- keys and PLATFORM_WORKER_USERS keep serving every task. Nothing changes
-- until the owner sets TASK_PLACEMENT=groups.

alter table public.tasks add column owner_user_id uuid;

-- Which admin (by email) revoked a key, when it was not the key's own user.
alter table public.worker_keys add column revoked_by text;

create table public.worker_groups (
  id uuid primary key default gen_random_uuid(),
  name text not null check (char_length(name) between 1 and 60),
  created_by uuid not null,
  created_at timestamptz not null default now()
);

create table public.worker_group_members (
  group_id uuid not null references public.worker_groups(id) on delete cascade,
  user_id uuid not null,
  role text not null check (role in ('owner', 'member')),
  -- Both start off: joining a group shares nothing until the member says so.
  share_tasks boolean not null default false,
  serve_tasks boolean not null default false,
  joined_at timestamptz not null default now(),
  primary key (group_id, user_id)
);
create index worker_group_members_user_idx on public.worker_group_members (user_id);

create table public.worker_group_invites (
  id uuid primary key default gen_random_uuid(),
  group_id uuid not null references public.worker_groups(id) on delete cascade,
  code_hash text not null unique,
  created_by uuid not null,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  used_by uuid,
  used_at timestamptz
);

alter table public.worker_groups enable row level security;
alter table public.worker_group_members enable row level security;
alter table public.worker_group_invites enable row level security;
revoke all privileges on table public.worker_groups from anon, authenticated;
revoke all privileges on table public.worker_group_members from anon, authenticated;
revoke all privileges on table public.worker_group_invites from anon, authenticated;
