# Upgrading the live site

The real thing, on kukanjiten.com. Merge to `master`, build a release from
it, switch, verify, and know how to get back.

**This document is self-contained.** Everything you need is here.

**Do not start until the rehearsal has passed.** `deploy/REHEARSAL.md` runs the
whole upgraded stack in a container against a scrubbed copy of the real
database. It is where the expensive mistakes are cheap.

---

## Contents

1. [What changes](#1-what-changes)
2. [What to be careful about](#2-what-to-be-careful-about)
3. [Before you begin](#3-before-you-begin)
4. [Merge to master on GitHub](#4-merge-to-master-on-github)
5. [Back up](#5-back-up)
6. [Build and copy the release](#6-build-and-copy-the-release)
7. [Install it beside the old site](#7-install-it-beside-the-old-site)
8. [Switch](#8-switch)
9. [Verify from outside](#9-verify-from-outside)
10. [Verify in a browser](#10-verify-in-a-browser)
11. [The first Anki sync](#11-the-first-anki-sync)
12. [Going back](#12-going-back)
13. [The week after](#13-the-week-after)
14. [Routine deploys from here on](#14-routine-deploys-from-here-on)

---

## 1. What changes

| | Before | After |
|---|---|---|
| Python | whatever `mod_wsgi.so` is linked against | 3.12 |
| Django | 4.2.7 | 6.1 |
| anki | 23.10.1 | 24.11 (ceiling — see below) |
| PSNAWP | 1.3.3 | 3.0.3 |
| Application process | inside httpd (mod_wsgi) | `kukan.service` (gunicorn) |
| Restarting the app | `systemctl restart Apache.service` | `systemctl reload kukan` |
| Concurrency | one request at a time | 1 worker × 4 threads |
| App logs | `/home/fred/apache/error_log` | `journalctl -u kukan` |
| Settings | `settings.py` + `settings_prod.py` | `kukansite.settings.prod` + `/etc/kukan/kukan.env` |
| Folder | `/home/fred/kukan` | `/home/fred/kukan-app` |
| Dependencies | installed on the server with pip | part of a release built on a PC |
| Frontend | Vue 2 + Buefy + axios + `node_modules/` | server-rendered HTML + HTMX + Alpine.js |

**What does not change:** the hostname, the certificate, the database file, the
URLs the site serves, and the temperature sensor's endpoint. Nobody is logged
out. Logging in once on the new site does end that person's other sessions,
because the new Django stores the password with a stronger hash.

**The old site stays where it is, untouched.** The new one is installed beside it
and both use `/home/fred/db`, one after the other, never at the same time. The
database only gains tables, so the old code can still use it afterwards.

The old site does not use the stock Apache service. It runs from
`/home/fred/apache` under a unit of its own, `Apache.service`; `httpd.service` is
installed but disabled. The upgrade stops the first and starts the second.

Apache keeps :443, TLS, `/static` and `/.well-known`. It no longer loads
Python; it proxies everything else to gunicorn on `127.0.0.1:8000`.

---

## 2. What to be careful about

**1. The new code must not open the live database while the old site runs.** It
turns on SQLite's WAL mode. The side files that mode creates belong to whichever
account made them, and the old site (`apache`) and the new one (`fred`) would
lock each other out, sensor readings included. `deploy/live.sh` keeps to this;
do not run `manage.py` from `kukan-app` by hand before the switch.

**2. The crontab is replaced.** `live.sh switch` saves the old one in
`/home/fred/kukan-before/crontab` first, and `live.sh back` restores it.

**3. The first `sync_anki` after this upgrade has no undo.** It can delete notes,
and this release changes the content of a field on kanji notes, so it will want
to update many of them. Section 11 is the reason that job stays off until then.

---

## 3. Before you begin

**Pick a morning.** The sensor mostly posts in the evening, and its readings are
lost while the site is down. The switch takes the site down while the database is
copied and migrated and the new process starts.

**Have `fred`'s password ready** for the one `sudo` in section 7.
Everything else runs without a password, because `fred` may use `systemctl`.

**Confirm what is running now:**

```bash
ssh fred@kukanjiten.com

systemctl is-active Apache.service httpd.service   # expect: active, inactive
crontab -l                                         # expect: three entries
ls -l /home/fred/db/db.sqlite3
df -h /home                                        # 2 GB free is plenty
httpd -M | grep -E 'proxy_module|proxy_http_module|headers_module|ssl_module'   # expect four
```

---

## 4. Merge to master on GitHub

The upgrade deploys from `master`. Get the work there first.

`master` is behind and **zero commits ahead** — every
stage branch was built on the one before it, so this is a fast-forward, not a
merge with conflicts.

### 4.1 Check the pull request

Open <https://github.com/RepoKK/kukan/pulls>. The release candidate is the pull
request from the newest `stage-*` branch. Confirm:

- Its checks are green.
- Its base branch. The stage pull requests chain onto each other, so the
  frontend one targets `stage-8-psnawp`, not `master`. **Retarget it to
  `master` before merging**, or merge the chain in order.

To retarget in the GitHub UI: *Edit* next to the title, then change the base
branch dropdown to `master`.

### 4.2 Verify it really is a fast-forward

From your machine, in a clone of the repository:

```bash
git fetch origin
git rev-list --count origin/master..origin/stage-11-parallel-run   # the release
git rev-list --count origin/stage-11-parallel-run..origin/master   # expect 0
```

If the second number is not 0, someone has committed to `master` since the
stage chain started, and this is a real merge. Stop and resolve it deliberately
rather than during a deploy.

### 4.3 Merge

In the GitHub UI, take the pull request out of draft (*Ready for review*), then
merge it. **Choose "Rebase and merge" or "Create a merge commit" — not
"Squash and merge".** The stage commits are the unit of rollback; squashing
them into one means a bad stage can only be reverted by reverting all of
them.

Or from the command line:

```bash
git checkout master
git merge --ff-only origin/stage-11-parallel-run
git push origin master
```

`--ff-only` is the point: it refuses rather than silently creating a merge
commit if the assumption in 4.2 was wrong.

### 4.4 Tag the release

So that "what was running before" is a name, not a commit hash you have to go
looking for:

```bash
git checkout master && git pull
git tag -a pre-stage10 <SHA-OF-OLD-MASTER> -m 'Last commit before the Python 3.12 / Django 6.1 / HTMX upgrade'
git tag -a stage10 -m 'Python 3.12, Django 6.1, gunicorn, HTMX frontend'
git push origin pre-stage10 stage10
```

Get `<SHA-OF-OLD-MASTER>` before you merge:

```bash
git rev-parse origin/master
```

### 4.5 Close what this obsoletes

This release deletes `kukan/static/js/node_modules/` (505 files, 12 MB) along
with the `package.json` and lockfile beside it. The directory itself remains,
holding one small first-party script. The open Dependabot pull requests
against `/kukan/static/js` no longer apply —
close them, and expect most of the repository's Dependabot alerts to clear on
the next scan.

---

## 5. Back up

The database and the Anki collections go to Dropbox every night; check that last
night's are there. Nothing else on the server is backed up, so also copy these to
a PC, from the PC. They contain passwords: keep them off GitHub.

```bash
S=fred@kukanjiten.com
for d in letsencrypt kukan db apache pyenv3.11 Python-3.11.6; do
    ssh $S "nice tar -C /home/fred --exclude='*.sock' -cf - $d" | gzip > $d.tar.gz
done
ssh $S 'crontab -l' > crontab.txt
ssh $S 'cat /usr/lib/systemd/system/Apache.service' > Apache.service
```

`tar` copies the live database while it is in use, so do not restore from that
copy. `live.sh switch` takes a proper one, after the old site has stopped, and
leaves it in `/home/fred/kukan-before/`.

`pyenv3.11` and `Python-3.11.6` are both needed: `mod_wsgi` is compiled against
that Python, which was built in place.

---

## 6. Build and copy the release

On a PC with podman, from a clean checkout of `master`, with the staging image of
`deploy/REHEARSAL.md` present:

```bash
deploy/build-release.sh kukan-release.tar.gz
scp kukan-release.tar.gz fred@kukanjiten.com:
```

That is the code, its own Python 3.12 (the system one has too old an SQLite for
Django 6.1), every dependency at its locked version, compiled bytecode and the
static files. **Nothing is installed or compiled on the server**, whose 451 MB
of RAM are not enough for it.

---

## 7. Install it beside the old site

None of this affects the running site.

```bash
ssh fred@kukanjiten.com

tar -xzf kukan-release.tar.gz          # creates ~/kukan-app
cat kukan-app/RELEASE                  # the commit you built

# Carries every secret over from the old settings; prints names, not values.
~/pyenv3.11/bin/python kukan-app/deploy/make_env.py ~/kukan ~/kukan.env

# The only step that needs root. Must end with "Syntax OK" and "Root setup done".
sudo bash kukan-app/deploy/root-setup.sh

# Runs the new site on a copy of the database, on another port.
bash kukan-app/deploy/live.sh check
```

`kukansite/settings/prod.py` refuses to load when a variable is missing, rather
than serving a debug page to the internet. What ends up in `/etc/kukan/kukan.env`:

| Variable | |
|---|---|
| `DJANGO_SECRET_KEY` | The old one. It was never in git, unlike the development key, so sessions stay valid |
| `DJANGO_SECRET_KEY_FALLBACKS` | Empty. For a later change of the key |
| `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS` | `kukanjiten.com` and `www.kukanjiten.com` |
| `KUKAN_DB_PATH` | `/home/fred/db/db.sqlite3` |
| `DROPBOX_TOKEN`, `ANKI_*_USER`, `ANKI_*_PASSWORD` | The old ones |
| `TEMPMON_API_KEY` | The old one. See the warning below |
| `BRUNCH_SYNC_KEY` | **New**, generated. The PC that sends the restaurant data needs the same one in `~/.kukan/brunch_sync_key` |
| `DJANGO_ADMINS`, `DJANGO_SERVER_EMAIL` | Who gets error reports and the Anki summary, and the sender. The old `ADMINS` and `SERVER_EMAIL` |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS` | Only if the old settings had them; the default is the mail server on this machine |
| `LETSENCRYPT_ROOT` | `/home/fred/letsencrypt` |
| `KUKAN_WEBROOT` | `/home/fred/kukan-app/` |

> **`TEMPMON_API_KEY` is a hardware contract.** The temperature sensor puts it
> in the JSON body as `API_KEY`. Its firmware is not in this repository and has
> **no retry buffer**, so any reading it fails to deliver is lost forever. Only
> ever change it in step with reflashing the device.

To edit the file later, note that sh and systemd both read it: a value with
anything but plain characters goes in single quotes. Then
`sudo systemctl restart kukan`; a `reload` does not read it again.

---

## 8. Switch

This is the moment the live site changes.

```bash
bash ~/kukan-app/deploy/live.sh switch
```

It saves and removes the crontab, stops `Apache.service`, copies the database to
`/home/fred/kukan-before/`, migrates, starts `kukan.service` and `httpd.service`,
and checks the login page, the redirect to it, the static files, the sensor's
address and the certificate challenge. **If any of that fails it goes back
to the old site by itself** and says why.

At the end it installs the new crontab, with `sync_anki` commented out:

| When | What |
|---|---|
| 01:23 daily | `certbot renew --quiet`, with a post-hook restarting httpd |
| 03:03 daily | `backup_db`: SQLite `.backup`, bz2, upload to Dropbox |
| 04:04 daily | `sync_anki`, off until section 11 |

---

## 9. Verify from outside

From your own machine, not the box.

```bash
# 302 to /login
curl -sI https://kukanjiten.com/ | head -1

# The redirect must land on https, not http. http:// here is the redirect loop.
curl -sI -o /dev/null -w '%{redirect_url}\n' https://kukanjiten.com/

# Served by httpd, not proxied. 200.
curl -sI https://kukanjiten.com/static/vendor/htmx/htmx.min.js | head -1

# 403 or 404 from *Apache*. A Django 404 page means the proxy is shadowing the
# alias and certificate renewal will fail.
curl -s http://kukanjiten.com/.well-known/acme-challenge/ | head -5

# Public, no login, 200.
curl -sI https://kukanjiten.com/bustime/main | head -1
```

**Then the certificate renewal dry run.** This is the one check worth not
skipping: it is the difference between finding a problem now and finding it
when the certificate expires. Both options at the end matter, because the saved
renewal settings still name the old folder and the old service.

```bash
ssh fred@kukanjiten.com
certbot renew --dry-run --webroot -w /home/fred/kukan-app/ \
     --config-dir /home/fred/letsencrypt/config \
     --work-dir /home/fred/letsencrypt/work \
     --logs-dir /home/fred/letsencrypt/logs \
     --post-hook 'sudo systemctl restart httpd.service'
```

**The backup job**, whose silent failure is the worst, because you only discover
it when you need the backup. Run it once by hand and look for today's file in
Dropbox. It replaces the one from last night if that has the same date:

```bash
cd /home/fred/kukan-app
set -a; . /etc/kukan/kukan.env; set +a
.venv/bin/python manage.py backup_db
```

**And the sensor endpoint**, which is the thing that loses data silently:

```bash
curl -s -X POST https://kukanjiten.com/tempmon/add_temp_point/ \
     -H 'Content-Type: application/json' \
     -d '{"API_KEY":"WRONG"}'
```

Expect `{"result": "Failure - wrong API_KEY"}` with **HTTP 200**. That endpoint
always returns 200, even on error, by design. Getting a 404, a 500 or a redirect
means the sensor is losing readings right now.

Then confirm real readings are arriving:

```bash
journalctl -u kukan -f | grep add_temp_point
```

The sensor posts roughly every 32 seconds. If nothing appears within two
minutes, stop and investigate before doing anything else.

---

## 10. Verify in a browser

The entire frontend was rewritten. Automated tests assert the rendered markup,
but the JavaScript is only exercised by a real browser — this is the same list
as the rehearsal, and it is worth walking again on real data.

Keep the browser console open. An Alpine component that throws leaves the page
inert with no server-side sign of it.

- **Every page: the background is white.** If it is black, `data-theme="light"`
  is not reaching `<html>`; Bulma 1.x has an automatic dark mode that Bulma
  0.9.4 did not, so it only shows on a machine set to dark.
- **List pages** (`/kanji/list/`, `/yoji/list/`, `/kotowaza/list/`,
  `/example/list/`, `/test_result/list/`, both tempmon lists): the page opens
  with no filters showing, just `ﾌｨﾙﾀｰ追加 ⊕`. Adding one puts up a chip;
  clicking the chip opens its widget; **nothing applies until 適用**; `✕`
  removes the filter and drops it from the URL. Sorting must survive applying
  a filter. On `/kanji/list/` the pager reads `1 2 … 310`, not 310 links. The
  count and `Q:` sit top right, with `S:`/`T:` appearing after a swap.
  **Press Back after paging** — it should return to the previous page.
- **`/kanji/<kanji>/`**: tabs switch, tabs with more than five rows paginate,
  the 属性 chevron opens the table, variant glyphs switch. No row labelled
  `None`; no literal `&lt;a href=` text.
- **`/example/update/<id>/`**: the 意味 and 読み buttons, the candidate modal,
  furigana insertion at the caret, the 分離線/項目/例文の意味 buttons, changing
  種類, and the delete confirmation. Save a real edit.
- **`/kotowaza/update/<id>/`**: the 振り仮名 button, and a validation error on a
  bad reading.
- **`/bustime/main`** and `?station=花園町`: the countdown ticks without the
  digits jittering; the realtime panel refreshes every ten seconds.
- **Charts**: `/tempmon/playtime_monthly/`, `/tempmon/playtime_yearly/`, and a
  session graph. Resize the window and confirm the coloured bands stay aligned
  with the legend.
- **Japanese text everywhere**, looking for mojibake.

In the Network tab, every asset should come from `/static/vendor/` or
`/static/images/`. A request to `node_modules` or to a CDN means something was
missed.

Watch the journal throughout:

```bash
journalctl -u kukan -f
```

`database is locked` would mean WAL, `busy_timeout` and
`transaction_mode=IMMEDIATE` are not enough for four threads, and the fix is
fewer threads, not more.

---

## 11. The first Anki sync

`sync_anki` deletes notes. It is never exercised by the test suite, and **this
release changes the content of a field on kanji notes**, so the first run will
want to update a lot of them.

### Why this release in particular

Model methods that build HTML links were changed to escape their inputs, their
`href` attributes are now quoted, and the links go to コトバンク because goo辞書
has closed. `Example.dictionary_link` and `Kanji.get_jukuji` both feed the `anki_Reading_Table`
field, so **every kanji note that has examples will show as modified**.

Only the links change and no note is deleted, but it is
a bulk field update and it should be watched rather than discovered.

### The procedure

**1. Sync every device to AnkiWeb by hand, first.** Anything unsynced is at
risk.

**2. Copy the local collections**, so there is something to go back to:

```bash
cp -a ~/db/Anki2 ~/kukan-before/Anki2
```

**3. Run it with deletion disabled, and watch:**

```bash
cd /home/fred/kukan-app
set -a; . /etc/kukan/kukan.env; set +a
export DJANGO_SETTINGS_MODULE=kukansite.settings.prod

.venv/bin/python manage.py sync_anki --max_delete_count 0
```

`--max_delete_count 0` makes it refuse rather than delete. The default is 5.

Read the added/updated/deleted counts it reports. Expect a large **updated**
count on the kanji profile — that is the field change above. Expect **added**
and **deleted** to be near zero. A large deleted count means it wants to remove
notes, and that is the thing to stop and understand.

**4. Open Anki and look at a few kanji notes.** The reading table should render
as it did before: the links work and no raw `<a href=...>` text is visible.

**5. Only then, restore the cron line:**

```bash
crontab -e          # uncomment sync_anki
crontab -l
```

Leave the copied collection directory in place for a week.

---

## 12. Going back

```bash
bash ~/kukan-app/deploy/live.sh back
```

It stops the new site, turns the database's WAL mode off so that the old site can
write to it again, starts `Apache.service` and restores the crontab. Everything
entered since the switch is kept.

If `live.sh` itself is the problem, the same by hand:

```bash
sudo systemctl disable --now httpd.service kukan.service
sqlite3 /home/fred/db/db.sqlite3 'PRAGMA journal_mode=DELETE'     # must print: delete
sudo systemctl enable --now Apache.service
crontab /home/fred/kukan-before/crontab
```

**The database**, only if a migration did damage. This loses everything entered
since the switch:

```bash
sudo systemctl stop Apache.service
cat /home/fred/kukan-before/db-<TIME>.sqlite3 > /home/fred/db/db.sqlite3
sudo systemctl start Apache.service
```

`cat >` rather than `cp`, to keep the file's owner and group.

**Keep `/home/fred/kukan`, `/home/fred/apache`, `/home/fred/pyenv3.11` and
`/home/fred/Python-3.11.6` until you are sure.** Together they are the old site.

**On GitHub**, if the release has to come out: `git revert` rather than
force-pushing `master`.

---

## 13. The week after

**Check the certificate renewed.** The dry run in section 9 proved the path
works; this proves the real thing did. Renewal runs at 01:23:

```bash
ssh fred@kukanjiten.com
sudo certbot certificates --config-dir /home/fred/letsencrypt/config
```

**Check the nightly backup landed** in Dropbox, with today's date, every
morning for the first few days.

**Check the sensor never stopped:**

```bash
sqlite3 /home/fred/db/db.sqlite3 \
  'select max(end_time) from tempmon_playsession'
```

Readings are not rows: `DataPoint` is a dataclass and the readings live pickled
inside `PlaySession.data_points`, so the freshest session's `end_time` is the
signal. It should be within a few minutes of now while the PlayStation is on,
and otherwise from the last time it was.

A gap that starts at the upgrade is the failure mode this whole document is
most careful about.

**Watch memory.** One gunicorn worker with four threads, about 80 MB:

```bash
systemctl status kukan | grep Memory
```

Sustained growth in a process that never restarts is the one argument for
adding `max_requests` to `deploy/gunicorn.conf.py`, which is deliberately
absent for now.

**Stop any stray Janome daemon.** There was a resident tokenizer process that
Apache's many mod_wsgi instances talked to over `multiprocessing.connection`.
The script is gone and `prod.py` does not define `JANOME_PORT`, so the
application now tokenizes in-process. Check nothing is still listening and kill
it if so.

---

## 14. Routine deploys from here on

On the PC, then on the server:

```bash
deploy/build-release.sh kukan-release.tar.gz
scp kukan-release.tar.gz fred@kukanjiten.com:

ssh fred@kukanjiten.com
bash ~/kukan-app/deploy/live.sh update kukan-release.tar.gz
```

It copies the database, replaces the folder, migrates, restarts and runs the same
checks as the switch. If they fail it puts the previous release back, which stays
in `/home/fred/kukan-app.previous`. If it says that the service or the Apache
file changed, run `sudo bash ~/kukan-app/deploy/root-setup.sh` as well and restart
that service.

Things to watch for afterwards:

- **`database is locked`** in the journal: WAL, `busy_timeout` and
  `transaction_mode=IMMEDIATE` are not doing enough for four threads. The fix
  is fewer threads, not more.
- **`502` from Apache**: gunicorn is down. `systemctl status kukan`.
- **Sustained RSS growth**: see section 13.

After a dependency change, run `uv lock` and commit the result; CI and the release
build use `--locked`, so a forgotten lock fails instead of installing something
else.

After any dependency or template change, the cheapest breadth-first check is
`smoke_urls`, in development or in the staging container. It GETs every no-arg URL
as a superuser, proving each view imports, its template compiles and its queries
run:

```bash
uv run manage.py smoke_urls
```
