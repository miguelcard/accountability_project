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

## Deploying

The image built from `accountability_project/Dockerfile` runs `start.sh`: it applies migrations, collects static files and serves the API with gunicorn, using the production settings.

- Needs Postgres, Redis and a proxy that terminates HTTPS (any app host does this).
- Set the variables listed in [env.production.example](env.production.example) in the host's settings.
- Schedule `python manage.py cleanup_expired_invites` daily (see below) and turn on database backups.
- Use a different Firebase project for development than for production: `cleanup_orphan_firebase_guests` run against a development database would delete real guests.

## Guest users and usernames
A guest only exists in Firebase until they choose a username: the backend creates their Django user at that moment (`PATCH /v1/user/` with a `username`, or accepting an invite with one) and never just because a token was seen. Until then every endpoint except reading the profile, choosing a username and the invite signup flow answers `403` with `error.code = "USERNAME_REQUIRED"`. Views opt in with `allow_provisional_user = True`.

Rows created before that change may still be sitting in the database with an `fb_...` username. Run `python manage.py cleanup_unused_guest_users --dry-run` to see which ones are unused (anonymous, no spaces, habits or XP) and drop `--dry-run` to delete them (`--older-than-days N`, default 7). If the person is still around they are just asked for a username again.

The anonymous accounts themselves live in Firebase Authentication and are not touched by that command. **Do not enable Firebase's "automatic clean-up of anonymous accounts"**: it deletes every anonymous account older than 30 days, including guests who chose a username and have spaces, habits and XP, which would orphan their data. Use `python manage.py cleanup_orphan_firebase_guests` instead: it only deletes anonymous Firebase accounts that no user here belongs to (the person never chose a username) and that were inactive for `--older-than-days` (default 30). It is a dry run unless `--delete` is passed, and it refuses to run against a database without users.

## Deletion requests by email
People can delete their account in the app. For a request received by email, first check it was sent from the account's address, then:

```bash
docker compose exec web python manage.py delete_account person@example.com            # dry run: shows what would go
docker compose exec web python manage.py delete_account person@example.com --delete
```

A username works too. It does what deleting in the app does. Django admin does not: it leaves the Firebase account and does not tidy up the person's spaces. In production, run it where the production settings and variables are.

## Reports and moderation

Users report people, spaces and habits from the app. Reports are listed in the Django admin (`/admin/`) under **Reports**; create your login once with `python manage.py createsuperuser`. Set `REPORT_NOTIFICATION_EMAIL` to also get an email for each one (it needs working invite emails).

To act on a report: edit or delete the content in the admin, or untick **Active** on the user to suspend them (they are refused everywhere, so a deletion request from them has to be handled with `delete_account`). To remove an account use `delete_account`, not the admin's delete button. Then mark the report resolved.

## Pending invite cleanup
Run `python manage.py cleanup_expired_invites` to delete `PendingInvite` rows where `accepted=False` and the invite expired more than 30 days ago. It never deletes accepted invites (deleting an account removes all invites to its address).

Options:
- `--older-than-days N` retention window after expiry (default 30, `0` = everything already expired). The window keeps the "This invite has expired." message working for recently expired links.
- `--dry-run` preview the deletion count without deleting.

Scheduling: the `invite_cleanup` service in `docker-compose.yml` runs it every 24h. Outside Docker Compose, run it daily from your platform's scheduler, for example:
`0 3 * * * /path/to/python /path/to/manage.py cleanup_expired_invites`


