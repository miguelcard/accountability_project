# accountability_project

Django REST API for the accountability app. Commands, layout and conventions are in [AGENTS.md](AGENTS.md).

## Run it

```bash
docker compose up -d                                              # API on http://localhost:8000/api/
docker compose exec web python manage.py migrate                  # apply migrations
docker compose exec web python manage.py test --noinput           # tests
```

You need two local files that are not in git: `.env` (next to `docker-compose.yml`) and `accountability_project/firebase-service-account.json`. API docs: http://localhost:8000/docs/swagger/

More on the Docker setup: https://app.clickup.com/2475352/docs/2bhar-988/2bhar-113

## Guest users and usernames
A guest only exists in Firebase until they choose a username: the backend creates their Django user at that moment (`PATCH /v1/user/` with a `username`, or accepting an invite with one) and never just because a token was seen. Until then every endpoint except reading the profile, choosing a username and the invite signup flow answers `403` with `error.code = "USERNAME_REQUIRED"`. Views opt in with `allow_provisional_user = True`.

Rows created before that change may still be sitting in the database with an `fb_...` username. Run `python manage.py cleanup_unused_guest_users --dry-run` to see which ones are unused (anonymous, no spaces, habits or XP) and drop `--dry-run` to delete them (`--older-than-days N`, default 7). If the person is still around they are just asked for a username again.

The anonymous accounts themselves live in Firebase Authentication and are not touched by that command. **Do not enable Firebase's "automatic clean-up of anonymous accounts"**: it deletes every anonymous account older than 30 days, including guests who chose a username and have spaces, habits and XP, which would orphan their data. Use `python manage.py cleanup_orphan_firebase_guests` instead: it only deletes anonymous Firebase accounts that no user here belongs to (the person never chose a username) and that were inactive for `--older-than-days` (default 30). It is a dry run unless `--delete` is passed, and it refuses to run against a database without users.

## Pending invite cleanup
Run `python manage.py cleanup_expired_invites` to delete `PendingInvite` rows where `accepted=False` and the invite expired more than 30 days ago. Accepted invites are never deleted.

Options:
- `--older-than-days N` retention window after expiry (default 30, `0` = everything already expired). The window keeps the "This invite has expired." message working for recently expired links.
- `--dry-run` preview the deletion count without deleting.

Scheduling: the `invite_cleanup` service in `docker-compose.yml` runs it every 24h. Outside Docker Compose, run it daily from your platform's scheduler, for example:
`0 3 * * * /path/to/python /path/to/manage.py cleanup_expired_invites`


