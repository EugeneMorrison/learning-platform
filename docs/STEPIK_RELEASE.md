# Stepik phase one · production release

The operator confirmed the deployed Git revision as `43607b8aac577b5457870b9956b571be559de07c`. This is also the starting point of the release checkout. The delta includes the author and learner editors, shared converter, OAuth and lesson import, grading, progress, history, privacy and exports. The only new migration is `api.0030_number_block`. The Compose service definitions, Dockerfiles, package locks, Python requirements and runner implementation match the deployed revision.

## Readiness decision

The checkout is ready to package for a controlled deployment. Before cutover, publish the reviewed release SHA, verify the backup, check the Linux images, mounts and available memory, and configure the production Stepik application. During restricted-access verification, use a real author account for the HTTPS authorization and import. The public production health endpoint returned `ok`. Production OAuth credentials, VPS resource usage and a live import were outside the local rehearsal.

| Local qualification | Result |
|---|---|
| Full Django regression with Chrome enabled | Final run reported `Ran 706 tests … OK (skipped=16)`. The skips require POSIX or the Linux runner container. Chrome rehearsed the archived 17-step lesson using simulated Stepik responses. |
| Previously failing tests | The migration test now restores the graph leaves. The startup test explicitly shadows the local dotenv key. The dashboard test sets distinct activity timestamps. The project-local Python 3.14 runtime enabled the second interpreter's tests. The final run passed with the runner's original five-second limit. |
| Frontend and static files | All 159 frontend tests passed. The production Vite build succeeded with its bundle-size warning. Production-mode Django collection generated 277 manifest entries, including the frontend bundle. |
| Proxy and service wiring | Compose 2.29.2 validated the YAML with synthetic settings. nginx 1.27.5 passed a loopback HTTPS rehearsal using a temporary certificate and upstream. It forwarded the callback query, omitted the synthetic code from logs, refused the HTTP callback and returned 429 on the third concurrent lesson request. |
| OAuth and Git | Tests exercised the production editor origin, secure proof cookie, callback and return. No private Stepik export or credential file appeared in the proposed Git inputs. The full Linux stack and isolation checks still require a Docker host. Actual production authorization requires the registered app and an author account. |

## 1. Prepare an immutable release

On the development machine, review the tracked changes **and** new files. Review the synthetic fixture separately. For this release the candidate paths can be staged together:

```sh
git status --short --branch
git diff --stat
git switch -c release/stepik-phase-one
git add -- .env.example .dockerignore .gitignore api backend frontend/src nginx/uchebus.conf docs/STEPIK_IMPORT.md docs/STEPIK_RELEASE.md
git diff --cached --check
git diff --cached --name-status
git diff --cached
git ls-files -- '*.step' '*.sqlite3*' '*.pem' '*.key' '*authorization.json' '*uchebus_browser_profile*' 'Uchebus_Stepik*/**' 'private-exports/**' 'exports/**'
git commit -m "Release Stepik author imports and native numerical exercises"
git push -u origin release/stepik-phase-one
git rev-parse HEAD
```

In the sensitive-path list the expected sole result is `api/fixtures/stepik_synthetic.step`. Review any unexpected changes before committing. Use the reviewed commit SHA below. A checkout of the original main branch alone omits the importer. Old repository history includes a 128 KiB development SQLite file at `1d6a757` (zero users and sessions) and a historical Django development signing key removed in `e1c3951`. The current release excludes local data and configuration. Verify that production uses its own independently generated signing key.

## 2. Record the running installation

Use the existing trusted VPS shell, the same Compose project and the same project directory throughout. Run the following in one root Bash session. Save the private release directory path for rollback. Confirm the VPS host key through the hosting console if using a new SSH client.

```bash
set -eu
cd /root/learning-platform
OLD_SHA=$(git rev-parse HEAD)
test "$OLD_SHA" = 43607b8aac577b5457870b9956b571be559de07c
test -z "$(git status --porcelain)"
umask 077
SAVE=$(mktemp -d /root/stepik-release-XXXXXXXX)
echo "Private rollback directory: $SAVE"
printf '%s\n' "$OLD_SHA" > "$SAVE/git-revision"
cp -p .env "$SAVE/env.before"
chmod 600 "$SAVE/env.before"
docker compose version
docker compose config --quiet
docker compose ps
if ! systemctl is-active runner-firewall.service; then echo 'Verify the equivalent host firewall rules for br-runner'; fi
docker inspect -f 'runner read-only={{.HostConfig.ReadonlyRootfs}} memory={{.HostConfig.Memory}} pids={{.HostConfig.PidsLimit}}' "$(docker compose ps -q runner)"
docker compose exec -T web python manage.py showmigrations api
docker inspect -f '{{range .Mounts}}{{println .Name .Destination}}{{end}}' "$(docker compose ps -q web)"
for service in web runner nginx; do
  cid=$(docker compose ps -q "$service")
  docker inspect -f '{{.Config.Image}}' "$cid" > "$SAVE/$service.ref"
  docker image tag "$(docker inspect -f '{{.Image}}' "$cid")" "uchebus-rollback-$service:${OLD_SHA:0:12}"
done
free -h
df -h /root /var/lib/docker
docker stats --no-stream
```

Expect all three services, a healthy runner with a read-only root, 1,073,741,824-byte memory limit and PID limit 200, migrations checked through `0029`, and the existing DB and media volumes mounted at `/app/db` and `/app/media`. Confirm that backups and the build fit alongside the current images. Keep the saved image tags until the release is accepted. Compose 2.24+ supports the optional env-file syntax. Plain `docker compose config` expands secrets, so use `--quiet` for validation.

## 3. Configure Stepik and the VPS

Create a separate production app while signed in to Stepik. Set its name to **УЧЁБУС**, client type to **Confidential**, authorization grant type to **Authorization code**, and redirect URI to exactly **`https://uchebus.ru/api/stepik/oauth/callback/`**. Open the production editor at **`https://uchebus.ru`**. The browser cookie and the editor origin must match. The application requests the `read` scope. The person importing must have permission to read the author sources of that lesson. [Stepik applications](https://stepik.org/oauth2/applications/) · [Stepik OAuth documentation](https://help.stepik.org/article/64188)

Edit `/root/learning-platform/.env` privately. Preserve the existing Django signing key, runner token, mail settings and other production values. Set:

```dotenv
DEBUG=False
STEPIK_CLIENT_ID=<production application client ID>
STEPIK_CLIENT_SECRET=<production application client secret>
STEPIK_REDIRECT_URI=https://uchebus.ru/api/stepik/oauth/callback/
```

Set `chmod 600 .env`. Compose injects these settings into `web`. The frontend needs no build variables. The runner receives its existing runner token and slot count only. Keep TLS files under `/root/certs/uchebus`. Allow outbound DNS and HTTPS from `web` to `stepik.org:443` and browser access to the public HTTPS callback. Web must remain reachable through nginx with its original Host and forwarded HTTPS scheme.

## 4. Build and preflight

```bash
git fetch origin release/stepik-phase-one
read -rp 'Reviewed full release SHA: ' RELEASE_SHA
git merge-base --is-ancestor "$OLD_SHA" "$RELEASE_SHA"
git switch --detach "$RELEASE_SHA"
docker compose config --quiet
docker compose build web
docker compose run --rm --no-deps -T web python manage.py check --deploy --tag stepik --fail-level WARNING
docker compose run --rm --no-deps -T web python manage.py check --deploy
docker compose run --rm --no-deps -T web python manage.py migrate --plan
docker compose run --rm --no-deps -T nginx nginx -t
docker compose run --rm --no-deps -T web python -c "import http.client; c=http.client.HTTPSConnection('stepik.org',timeout=10); c.request('GET','/api/lessons/1'); status=c.getresponse().status; print('Stepik HTTPS',status); c.close(); assert status in (200,401,403,404)"
```

The tagged Django check verifies the presence of the credential pair and callback shape without displaying values. Inspect every general deployment warning. At the baseline HTTPS redirect is provided by nginx, HSTS is unset, the site permits same-origin framing, and Django session/CSRF cookies lack the Secure setting. The OAuth proof cookie itself is Secure on HTTPS, HttpOnly, SameSite=Lax and scoped to the callback. A public Stepik HTTP error still distinguishes reachable TLS from a DNS/TLS/timeout failure. The authorized preview below checks the credentials and access to private sources.

Stop here if DEBUG is enabled, Django reports a weak signing key, the Stepik check fails, the migration plan has unexpected operations, nginx rejects its certificates/configuration, or outbound TLS fails. The SQLite rehearsal on a disposable copy verified identical contents of all 25 application and framework tables across the 0029/0030 round trip, plus integrity and foreign-key checks. The copy held two courses and 48 blocks. A separate migration regression verified a nonempty saved student answer, its enrollment and course lessons through the current migration graph.

Build the web image once, off peak. The separate runner image and its internal firewall/bridge are unchanged. Keep one serving web process and one web replica. OAuth state, tokens, confirmation receipts and preview caches are process-local. A restart requires a fresh preview and possibly a new authorization. Multiple web workers or replicas require shared state with atomic consumption before enabling link import.

For Linux image qualification, use an isolated staging host with the same Compose configuration. Run `docker compose build web runner`, then `docker compose run --rm --no-deps -T runner python -m unittest discover -s /srv/runner/tests`. This exercises the POSIX and slot-user checks skipped on Windows. The deployed stack uses Django's Daphne-backed `runserver` entrypoint. The Windows Compose configuration check and loopback nginx rehearsal do not start that Linux stack.

## 5. Take the backup and apply the migration

Schedule a short write freeze and arrange operator-only access at the hosting firewall or upstream proxy for the smoke test. Set that restriction before bringing nginx back online. Stop ingress and drain active requests, including exports and editor saves, before taking the backup. Pause other writers if present. The backup script needs the existing web container running. Keep the freeze in place through acceptance or rollback.

```bash
docker compose stop nginx
scripts/backup.sh
read -rp 'Backup name printed by backup.sh: ' BACKUP
scripts/restore.sh --check "$BACKUP"
printf '%s\n' "$BACKUP" > "$SAVE/backup-name"
docker compose stop web
docker compose run --rm --no-deps -T web python manage.py migrate --noinput
docker compose up -d --no-deps --no-build --force-recreate web
docker compose exec -T web python manage.py migrate --check
docker compose exec -T web python manage.py showmigrations api
docker compose exec -T web python manage.py check --deploy --tag stepik --fail-level WARNING
docker compose up -d --no-deps --no-build --force-recreate nginx
docker compose exec -T nginx nginx -t
docker compose ps
```

The entrypoint uses the existing database service lock. On normal web startup it checks migrations again and runs `collectstatic`. Recreating nginx picks up the bind-mounted config and the new web container address. Restrict ingress to the operator during smoke testing if other users could resume writing. Preserve the Compose project name and named volumes. The backup records the checked-out Git SHA in `info.txt`. The old web container was still running when the snapshot was taken, so `$SAVE/git-revision` and the saved image tags identify the rollback version. The backup contains SQLite and media. The protected release directory contains the separate environment copy. Keep the TLS keys in the existing protected backup arrangement. [Backup and restore guide](BACKUP.md)

## 6. Verify before reopening writes

1. Wait for web startup with `curl --retry 10 --retry-all-errors --retry-delay 2 -fsS https://uchebus.ru/api/status/`. Expect JSON with status `ok`. Check the landing page, bundled assets and an existing course. As an existing learner, verify a known saved answer and course progress. Check the author dashboard, edit history and a learner export.
2. Verify callback logging with a **synthetic** marker. Expect HTTP 400 for stale state and no marker in either service log. The exact callback location suppresses nginx access and upstream error logging. Django removes the query from request logs. Check any external CDN or host-level proxy separately. [nginx access log documentation](https://nginx.org/en/docs/http/ngx_http_log_module.html)

   ```bash
   marker=STEPREADY_$(date +%s)
   curl -sS -o /dev/null -w '%{http_code}\n' "https://uchebus.ru/api/stepik/oauth/callback/?code=$marker"
   if docker compose logs --since 2m nginx web | grep -Fq "$marker"; then echo 'STOP: callback marker in logs'; fi
   ```

3. Use an owned unpublished draft. Preview one synthetic file, cancel, then confirm and reopen it. Start **По ссылке Stepik**, authorize with your course-admin account and verify return to the same draft. Preview lesson `https://stepik.org/lesson/1607549`. The archived version of «Цикл while» yields 17/17 with a numerical exercise at position 4. Inspect the live rows before confirming. Verify exactly one ordered editable lesson, including on repeated confirmation. Test a mixed lesson's partial confirmation, skipped positions and author-only history. Test the numerical exercise with a correct and incorrect answer using a learner account with access.
4. Verify the internal runner with a benign program on both interpreters, then grade an imported Python exercise with a visible and a hidden case. Confirm learner responses omit the hidden values. Inspect runner health, free memory, disk, swap and service restarts during a real preview.

   ```bash
   docker compose exec -T web python manage.py shell -c "from api.runner import run_python; versions=('Python 3.12','Python 3.14'); assert all(run_python('print(6*7)',version=v).stdout.strip()=='42' for v in versions)"
   docker stats --no-stream
   free -h
   docker compose ps
   ```

## 7. Roll back

Keep ingress closed. If the startup, OAuth, grading or progress checks fail, record the error without credentials. A code-only rollback after creating imported content can expose old readers to unfamiliar block formats. Use the verified pre-release snapshot for a full rollback **while writes are frozen**. If users have written data since the snapshot, stop and decide how to preserve those changes before any restore. A restore replaces DB and media.

```bash
cd /root/learning-platform
# Set SAVE to the private directory printed/recorded in step 2 if using a new shell.
OLD_SHA=$(cat "$SAVE/git-revision")
BACKUP=$(cat "$SAVE/backup-name")
docker compose stop nginx web
git switch --detach "$OLD_SHA"
cp -p "$SAVE/env.before" .env
for service in web runner nginx; do
  docker image tag "uchebus-rollback-$service:${OLD_SHA:0:12}" "$(cat "$SAVE/$service.ref")"
done
docker compose create --no-build --force-recreate web
scripts/restore.sh --check "$BACKUP"
scripts/restore.sh "$BACKUP"
docker compose up -d --no-deps --no-build --force-recreate nginx
docker compose ps
curl -fsS https://uchebus.ru/api/status/
```

The restore script verifies the archive, saves the current data, fences SQLite, restores the snapshot, migrates with the selected **old** image and starts web. Keep the existing runner running during this procedure. Verify the prior course and learner progress before reopening access. Preserve both the release and rollback backups.

## Capacity and timeout evidence

The local 57-lesson replay read 838 author exports in place. The longest lesson had 22 steps. The largest folder held 131,705 source bytes and the largest serialized lesson confirmation was 62,213 bytes. The highest traced Python allocation peak for one preview was 2.56 MiB. A separate Windows Django process started at a 74.4 MiB working set and peaked at 84.7 MiB while replaying all lessons and caching their confirmations. Without network calls or tracing, median conversion time was 0.13 s and the slowest was 0.41 s on the development machine. The 771 accepted exercises and 28 fully compatible lessons survived the release limits. These measurements exclude network latency, live server traffic and SQLite writes during confirmation.

The web process fetches one lesson plus one author source per position, sequentially, with a 1 MiB response limit. Only transient GET failures retry, up to three attempts per resource and four extra requests across the lesson. The socket inactivity timeout is 10 s. Long provider Retry-After values defer later fetches. After 120 s the importer starts no further steps and reports unvisited positions as retryable. An already-running source and its retries can finish later; the socket and proxy timeouts measure inactivity and a slow trickle can extend elapsed time. The lesson nginx location has a 240 s upstream read timeout and admits two simultaneous requests. Interrupted previews create no lesson. After a lost confirmation response, retry the same receipt and inspect the course before starting a fresh import.

The web process independently admits two active lesson fetches, including work finishing after a browser disconnect. The limit is 100 positions and 2 MiB of serialized rows and block content per preview. Larger lessons can use single-step import. The separate in-memory cache holds up to 16 lesson confirmations for ten minutes, with eviction under pressure. Fetching and conversion happen before the SQLite write transaction. Confirmation writes the lesson, blocks and history together. SQLite admits one writer at a time. If a simultaneous edit causes a lock error, the transaction rolls back and the receipt can be retried while it remains cached.

The runner has a 1 GiB container limit, four slots, and 256 MiB/5 s per code run. Import previews consume web memory and no runner slot. On a 3 GB machine the remaining RAM also serves Linux, web, SQLite, nginx and Docker. Monitor the host through a representative live import and grading run before broad author access. Build elsewhere if the frontend build competes with live traffic for memory.

## Stage E production release gates

The local Stage E checkpoint does not clear these gates. Rehearse on isolated
Linux Docker infrastructure with synthetic sources and disposable volumes.

1. **Worker memory and cleanup.** Inspect an image worker's effective 256 MiB
   address-space limit and run the Linux-only over-limit allocation test.
   Measure worker termination and reaping during stalled DNS, stalled transfer
   and image processing, including under representative container load. Verify
   a bounded response, release of the localization slot, and cleanup of
   per-job files after supervised failures. Check separately for temporary files
   left by abrupt parent or host termination. [Downloader limits](STEPIK_IMPORT.md#security-and-limits)
2. **Linux admission.** Use two web processes sharing the private volume. Verify
   that one confirmed import localizes images while the other preserves its
   external URLs and reports the busy warning. Verify the slot can be acquired
   after completion or timeout. Terminate the web parent during a synthetic
   download and confirm the inherited Linux lock remains held through worker exit.
3. **Backup and restore.** Run the real Docker backup, check and restore against
   disposable volumes with a localized course. Verify checksums, restored PNG
   bytes, private permissions, authenticated rendering and offline export. Also
   restore a legacy backup without the private archive and verify that it
   restores an empty private store. Verify that a current-format backup with a
   missing or damaged image archive fails validation. [Backup and restore procedure](BACKUP.md)
4. **Request deadlines.** Exercise near-budget and stalled confirmations for
   both single-step routes and whole lessons through the deployed HTTP stack.
   The localization budget is 60 seconds, and each image worker gets at most
   15 seconds or the remaining budget. Disk writes, worker reaping and the final
   save add latency. The checked-in nginx upstream read timeouts are 240 seconds
   for whole lessons and 3600 seconds on the generic location used by single
   steps. Check actual ingress, browser and any additional proxy timeouts.
   Verify warnings arrive before a proxy times out and that retrying a lost
   whole-lesson confirmation recovers the receipt without a second lesson.
5. **Product policy.** Obtain explicit acceptance of text placeholders in public
   previews, current-reference and current-access restrictions in history and
   messages, and the rejection of cross-course moves of blocks or lessons with
   private images. [Stage E behavior](STEPIK_IMPORT.md#stage-e32-offline-course-exports)
