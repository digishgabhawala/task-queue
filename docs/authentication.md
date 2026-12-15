# Supabase authentication

Status: human authentication is active; separate producer and worker machine
credentials are implemented with a compatibility switch for staged rollout.

## Current scope

Task Queue uses the existing Supabase project as its first human identity
provider. The first milestone deliberately supports one administrator with
email and password:

- There is no public sign-up UI.
- Google and other social providers remain disabled.
- `GET /api/workers`, `GET /api/tasks`, and `GET /api/auth/me` require an
  authenticated administrator when `AUTH_ENABLED=true`.
- Health checks and static assets remain public.
- Machine routes use `X-API-Key`, with different key sets for producers and
  workers. Human bearer sessions do not authorize worker routes.

This establishes role separation but not tenant isolation. Tasks do not yet
have owner IDs, and artifact URLs are still public once known.

## Machine API keys

Each machine client keeps one raw secret in its own environment. The queue API
stores only SHA-256 hashes and compares the hash of each presented key using a
constant-time comparison.

- Producer apps use raw `TASK_QUEUE_API_KEY` values whose hashes are listed in
  server-side `SERVICE_API_KEYS`. Producers may submit a task, fetch one task,
  fetch one artifact, and read worker availability. `GET /api/workers` also
  accepts a human admin session for the dashboard.
- Demo Reel may instead use the additive server-only
  `DEMO_REEL_PRODUCER_API_KEY_HASH` (Waitless: `WAITLESS_PRODUCER_API_KEY_HASH`, the same way). Its single SHA-256 hash is merged at
  runtime under the fixed `demo-reel` producer identity; this avoids reading
  or rewriting the existing sensitive `SERVICE_API_KEYS` mapping. The raw key
  remains only in Demo Reel's environment as `TASK_QUEUE_API_KEY`.
- Workers use raw `WORKER_API_KEY` values whose hashes are listed separately
  in server-side `WORKER_API_KEYS`. Workers may register, heartbeat, claim,
  complete/fail, and upload artifacts.
- A producer key is rejected from worker routes and a worker key is rejected
  from producer routes. Removing a named hash and redeploying revokes it.
- Both `/api/*` and `/api/queue/*` mounts apply the same dependencies.

Create an independent key for each app or worker:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"   # raw key -> that client's .env
python -c "import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())" '<raw key>'
```

The API environment format is a comma-separated name/hash map:

```text
SERVICE_API_KEYS=linkedin-content-agent:<producer-hash>,another-app:<producer-hash>
DEMO_REEL_PRODUCER_API_KEY_HASH=<demo-reel-producer-hash>
WAITLESS_PRODUCER_API_KEY_HASH=<waitless-producer-hash>
WORKER_API_KEYS=digish-macbook:<worker-hash>,colab-worker:<worker-hash>
MACHINE_AUTH_REQUIRED=true
```

Malformed entries, conflicting Demo Reel identity/hash assignments, or
enforcement without both key classes fail closed at startup. An exact
`demo-reel`/hash duplicate in `SERVICE_API_KEYS` is safely deduplicated.
During a coordinated migration only, set
`MACHINE_AUTH_REQUIRED=false`: a missing key is temporarily accepted, while a
present but invalid/wrong-role key is still rejected. Give every client its
raw key before switching the server to `true`.

### Which worker may claim which task type (`TASK_TYPE_ROUTES`)

A worker names the task types it wants, so the server decides what each key
may take. `TASK_TYPE_ROUTES` is a semicolon list of `pattern=identity|identity`
rules (`app/routing.py`):

```text
TASK_TYPE_ROUTES=showrun_*=user:<owner's Supabase user id>
TASK_TYPE_ROUTES=showrun_*=worker:digish-macbook|user:<uuid>; showrun_analyze_script=*
```

- `pattern` is an exact task type or a prefix ending in `*`. The most specific
  match wins (exact beats prefix, longer prefix beats shorter).
- `identity` is `worker:<name>` (a `WORKER_API_KEYS` entry), `worker:*`,
  `user:<uuid>` (every self-service key that user owns), `user:*` or `*`.
- Task types no rule matches stay open to every worker.
- **Unset means `showrun_*=worker:*`**: Showrun work goes only to operator
  keys. A self-service key asking only for refused types gets `403`; asking
  for a mix claims only the allowed ones.
- A self-service key must send `worker_id` (`422` otherwise), and that worker
  must be registered to the key's owner (`409` otherwise).

### Whose tasks a user's key may take (`TASK_PLACEMENT`, worker groups)

`TASK_TYPE_ROUTES` decides which task *types* a key may take. Groups decide
*whose* tasks (security Phase B, Option 3, private by default):

- A producer names the person behind a task: `POST /tasks` with
  `owner_user_id` (a Supabase user id). Showrun sends the project's owner.
- `TASK_PLACEMENT=open` (default): nothing changes; any permitted key takes
  any task.
- `TASK_PLACEMENT=groups`: a user's self-service key takes a task only if the
  task's `owner_user_id` is that user, or both people are in a worker group
  where the task's owner switched on **share my tasks** and the key's owner
  switched on **serve this group**. Tasks without an owner go only to
  operator keys (`WORKER_API_KEYS`) and to keys of `PLATFORM_WORKER_USERS`
  (the owner's own machines), which serve every task.

Group endpoints (signed-in, approved users): `GET /worker-groups`,
`POST /worker-groups {name}`, `PATCH /worker-groups/{id}/me {share_tasks,
serve_tasks}`, `POST /worker-groups/{id}/invites` (owner; a single-use code
shown once, valid 7 days, only its hash stored), `POST /worker-groups/join
{code}`, `DELETE /worker-groups/{id}/me` (the owner leaving deletes the
group), `DELETE /worker-groups/{id}/members/{user_id}` (owner). Both switches
start off. Members see each other's email.

`GET /worker-keys/history` lists the tasks a user's keys took in the last 90
days (type, worker, time; never the data). Admins can list every key with
`GET /admin/worker-keys` and revoke one machine's key without suspending its
owner with `DELETE /admin/worker-keys/{id}` (recorded in `revoked_by`).

Every submit, claim, completion, failure and expired-lease reclaim is written
to `task_events` (identities and times only, kept 90 days). A producer reads
only tasks it submitted (`GET /tasks/{id}`), plus older tasks with no recorded
submitter, and can read where its task ran with `GET /tasks/{id}/events`.
`POST /tasks/{id}/claim-check {claim_token}` (submitting producer only, key
always required) answers whether the task is claimed right now with that
token and by which worker, plus the task type and payload; a wrong or expired
claim answers `{"claimed": false}`. If the same token's holder finished the
task in the last 10 minutes, it answers `{"claimed": false, "finished":
"done"|"failed", "worker_id", "task_type", "payload"}`, which is enough to
accept a "move on" nudge but never to hand out files. A producer's worker
gateway (Showrun Phase B) uses it to hand a worker the files of that one task
only.

### Additive Demo Reel rollout

1. Generate a new raw key in a secure local shell and compute its SHA-256 hash
   with the commands above. Do not commit or log the raw value.
2. Give the raw key only to Demo Reel as `TASK_QUEUE_API_KEY`.
3. Add only its hash to the Task Queue server as the sensitive environment
   variable `DEMO_REEL_PRODUCER_API_KEY_HASH`. Do not inspect or modify the
   existing `SERVICE_API_KEYS` value, and do not change worker credentials.
4. Redeploy Task Queue, then verify Demo Reel can call a producer route with
   `X-API-Key`; verify a wrong key receives `401`.
5. To revoke the credential, remove the dedicated hash and redeploy.

## One-time hosted setup

Complete these steps in this order to avoid publishing a login page before its
only account exists.

1. Open the existing Task Queue project in the Supabase dashboard.
2. Under **Authentication → Users**, create the administrator user with the
   intended email and a generated unique password. Mark the email confirmed.
3. Under **Authentication → Providers**, keep Email enabled and Google
   disabled.
4. Under the Authentication sign-up settings, disable creation of new users.
   User creation through the administrative dashboard remains available.
5. Under **Project Settings → API Keys**, copy the browser-safe publishable
   key. A legacy `anon` key also works during Supabase's key migration. Never
   expose or substitute the `service_role`/secret key.
6. Add these Vercel Production environment variables:

   ```text
   AUTH_ENABLED=true
   AUTH_ADMIN_EMAILS=<the exact administrator email>
   SUPABASE_PUBLISHABLE_KEY=<sb_publishable_... or legacy anon key>
   ```

   `SUPABASE_URL` and `SUPABASE_SERVICE_KEY` should already exist. Keep the
   service key server-only.
7. Redeploy after all variables are present.

`AUTH_ADMIN_EMAILS` accepts a comma-separated list if a second administrator is
needed later. Authentication fails closed at application startup when auth is
enabled without a publishable key or administrator email.

## Verification

After deployment:

1. Open `/admin` in a private browser window. The queue dashboard must not be
   visible before sign-in.
2. Confirm an incorrect password shows a generic error and no account details.
3. Sign in with the created administrator and verify workers/tasks load.
4. Sign out and confirm protected data disappears.
5. Request each machine route without `X-API-Key` and confirm HTTP `401`.
6. Confirm producer and worker keys work only on their respective routes.
7. Confirm `/api/health` still returns HTTP `200`.

## Local behavior

Authentication defaults to disabled so existing local workers and tests keep
working. Machine authentication also defaults to compatibility mode locally.
To exercise the production posture, configure both hashed key sets and set
`MACHINE_AUTH_REQUIRED=true`; give the producer client `TASK_QUEUE_API_KEY`
and the worker `WORKER_API_KEY`.

The static admin page loads a version-pinned Supabase browser SDK. The browser
receives only the publishable key. The FastAPI backend verifies each presented
access token with Supabase Auth and then applies the administrator allow-list.

## Later milestones

- Add owner IDs to tasks and workers.
- Create one-time worker enrollment/rotation rather than manual key setup.
- Add producer identity and enforce task ownership.
- Replace public artifact URLs with authorized or short-lived signed access.
- Enable Google inside the same Supabase Auth project when desired; existing
  ownership continues to use the Supabase user ID (`sub`).
- Consider local JWKS verification when traffic justifies removing the
  Supabase user lookup from each protected request.

### Least-privilege database login (prepared, not applied)

`supabase/roles/task_queue_app.sql` creates a `task_queue_app` login that can
reach only the queue tables (plus read `platform.profiles`), instead of the
shared `postgres` owner login. It was checked on the local stack inside a
rolled-back transaction: the role reads queue rows through row-level security
and is refused (42501) on `linkedin`, `showrun` and writes to
`platform.profiles`. Apply steps are in the file header.
