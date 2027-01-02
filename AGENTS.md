# Accountability App — backend (accountability_project)

Single source of truth for AI agents (Claude Code, Copilot and others). Edit this file, not a tool-specific copy.

## What this is

A Django 5.2 + Django REST Framework API (Python 3.12) with Postgres 17. Firebase Admin for auth and push, Resend for email, `django-simple-history`, `django-ratelimit`, `drf-spectacular`. The client is a separate repo (`acc-frontend-nextjs`).

## Layout

```
docker-compose.yml, db/        Local stack
openspec/                      Specs and change proposals
accountability_project/        Django root (manage.py, Dockerfile, requirements.txt)
  accountability_project/settings/   base.py, local.py (default), production.py
  Models/users|habits|spaces|notifications|reports/
                               models.py, api/ (api, serializers, urls, permissions), tests
  firebase/                    Authentication class and App Check middleware
  utils/                       Email service, API exceptions
```

## Commands

Run from the repo root. The stack runs in Docker; the source is mounted into the `web` service (container `back`).

| Task | Command |
|---|---|
| Start | `docker compose up -d` (add `--build` after changing `requirements.txt` or the Dockerfile) |
| Logs | `docker compose logs -f web` |
| All tests | `docker compose exec web python manage.py test --noinput` |
| One app | `docker compose exec web python manage.py test Models.spaces` |
| System check | `docker compose exec web python manage.py check` |
| Missing migrations | `docker compose exec web python manage.py makemigrations --check --dry-run` |
| Create migrations | `docker compose exec web python manage.py makemigrations` |

API: http://localhost:8000/api/ · Swagger: `/docs/swagger/` · Postgres on host port 5433 · pgAdmin on 5051.

Before calling a change done, run the system check, the migration check and the tests. CI runs all three and then `docker build`. Tests use Django's test runner, not pytest.

## Auth and access rules

- Every request carries a Firebase ID token (`firebase/authentication.py`). The default permission is `IsAuthenticated`.
- A guest has **no Django user** until they choose a username (`Models/users/profile.py`). Until then views answer 403 `USERNAME_REQUIRED`, except those with `allow_provisional_user = True`. Never create user rows just because a token was seen.
- An anonymous account that links an email is upgraded in place (same `firebase_uid`).
- App Check middleware covers `/api/`. `FIREBASE_APP_CHECK_ENFORCEMENT` is `monitoring` (default) or `enforced`.
- Permission classes live in each app's `api/permissions.py`.
- Through the API a user may only write the fields in `EDITABLE_PROFILE_FIELDS` (`Models/users/api/serializers.py`). Keep everything else server-set: making more fields writable can grant admin rights.
- Creating a user needs `terms_version` (username choice and invite acceptance). `is_active=False` suspends an account.
- The API renders JSON only. Never enable DRF's browsable HTML renderer: its forms list every row a related field accepts, which exposes other users' data.
- A view whose queryset is `.objects.all()` needs a permission check for reads too; prefer filtering the queryset by `request.user`. Who-can-reach-what tests are in `Models/users/test_access_rules.py`.

## Domain rules

- Free-tier limits are constants on the models: spaces created and joined per user, members per space, habits per user per space. The habit limit raises `LimitReachedException` with an `error.code`; space limits raise Django `ValidationError`, and the member limit carries `SPACE_MEMBER_LIMIT_REACHED`. The frontend maps these to messages, so treat codes and error shapes as part of the API contract.
- XP and streaks are computed against the habit config that was in effect in each period (`RecurrentHabitConfigHistory`, `Models/habits/xp_utils.py`).
- Push goes through `Models/notifications/services.notify_user`, which never raises. Call it with `transaction.on_commit`.
- Space creation, invite and device endpoints are rate limited. Local settings cache in memory, production in Redis. Invitation emails also have daily limits per connection and per guest account (`Models/spaces/api/api.py`); tests that send them clear the cache first.

- Blocking: while `Block.exists_between(a, b)`, neither can add the other to a space or find them in the username search. Anything new that lets one user reach another must check it.
- Never assume an account owns its email: sign-up does not require confirming it. Adding by email goes through `email_is_confirmed` (`Models/spaces/api/api.py`); an unconfirmed address gets an invitation instead. Tests adding an existing account by email patch it.
- A habit is linked to a space only from the habit side, by its owner, and only to a space they belong to.

## API changes

Routes are under `/api/v1/`. When a response shape or error code changes, update the frontend in the same piece of work.

## Management commands

- `cleanup_expired_invites` (run daily by the `invite_cleanup` service)
- `cleanup_unused_guest_users --dry-run`
- `cleanup_orphan_firebase_guests` (dry run unless `--delete`)
- `delete_account <username|email>` (deletion requests by email; dry run unless `--delete`)
- `send_test_push`, `fix_config_history`

The cleanup and fix commands change or delete data. Run them only when asked, dry run first. **Never enable Firebase's automatic clean-up of anonymous accounts**: it would orphan guests who have data (see `README.md`).

## Secrets

Don't read, print or commit `.env` or `firebase-service-account.json`.

## Spec-driven workflow (OpenSpec)

- `openspec/specs/<capability>/spec.md`: current behaviour.
- `openspec/changes/<name>/`: active change (proposal → design → tasks). `changes/archive/` holds finished ones.
- Claude Code uses `/opsx:explore|propose|apply|archive` (`.claude/`). Copilot uses `/opsx-*` (`.github/`). Both are generated by OpenSpec: refresh with `openspec update` rather than editing them.
- Some generated files mention `openspec-sync-specs` or `openspec-continue-change`, which are not installed. To sync specs, merge the change's delta specs into `openspec/specs/` by hand.

## Git

The default branch is `master`. Commit or push only when asked.

## Before release

The app is not released yet, and the frontend's legal pages still have `YOUR_` placeholders, the hosting provider among them (`lib/legal-details.ts` in the frontend repo). When hosting or release work comes up, remind the user.
