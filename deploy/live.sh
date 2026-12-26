#!/bin/bash
# Move the live site between the old stack and the new one. Runs on the server
# as fred, and needs no password: fred may run systemctl through sudo.
#
#   bash ~/kukan-app/deploy/live.sh check     try the new site on a copy of the
#                                             database; the live site is not touched
#   bash ~/kukan-app/deploy/live.sh switch    old site off, new site on
#   bash ~/kukan-app/deploy/live.sh back      new site off, old site on
#   bash ~/kukan-app/deploy/live.sh update RELEASE.tar.gz
#                                             later on: replace the running release
#
# The new code must never open the live database while the old site runs. It
# turns on SQLite's WAL mode, whose side files belong to whichever account made
# them, and the old site (account apache) and the new one (fred) would lock each
# other out. So `switch` stops the one before it migrates and starts the other,
# and `back` turns WAL off again.
set -euo pipefail

APP=/home/fred/kukan-app
DB=/home/fred/db/db.sqlite3
SAVED=/home/fred/kukan-before       # what `back` needs, and database copies
STAMP=$(date +%F-%H%M%S)

say() { echo "==> $*"; }
die() { echo "FAILED: $*" >&2; exit 1; }
sctl() { sudo -n systemctl "$@"; }

manage() {
    (
        cd "$APP"
        set -a; . /etc/kukan/kukan.env; set +a
        export DJANGO_SETTINGS_MODULE=kukansite.settings.prod KUKAN_DB_PATH=${USE_DB:-$DB}
        .venv/bin/python manage.py "$@"
    )
}

wait_for_gunicorn() {   # port
    for _ in $(seq 60); do
        [ "$(curl -s -o /dev/null -m 20 -w '%{http_code}' -H 'Host: kukanjiten.com' \
            -H 'X-Forwarded-Proto: https' "http://127.0.0.1:$1/login/")" = 200 ] && return
        sleep 1
    done
    return 1
}

expect() {   # what, wanted, curl arguments
    local got
    got=$(curl -s -m 30 --resolve kukanjiten.com:443:127.0.0.1 --resolve kukanjiten.com:80:127.0.0.1 "${@:3}") || true
    [[ "$got" == *"$2"* ]] || { echo "FAILED: $1: expected '$2', got '${got:0:200}'" >&2; return 1; }
    echo "    ok  $1"
}

# Nothing here may depend on another website, or its bad day undoes the switch.
check_site() {
    local code=(-o /dev/null -w '%{http_code} %{redirect_url}') marker=$APP/.well-known/acme-challenge/marker
    expect 'the login page' 200 "${code[@]}" https://kukanjiten.com/login/ &&
    expect 'pages need a login' '302 https://kukanjiten.com/login' "${code[@]}" https://kukanjiten.com/ &&
    expect 'static files' 200 "${code[@]}" https://kukanjiten.com/static/vendor/htmx/htmx.min.js &&
    expect 'the sensor address' 'wrong API_KEY' -H 'Content-Type: application/json' \
        -d '{"API_KEY":"WRONG"}' https://kukanjiten.com/tempmon/add_temp_point/ &&
    mkdir -p "${marker%/*}" && echo kukan-marker > "$marker" &&
    expect 'certificate renewal' kukan-marker http://kukanjiten.com/.well-known/acme-challenge/marker &&
    rm "$marker"
}

copy_db() {   # target
    sqlite3 "$DB" ".timeout 10000" ".backup '$1'"
    [ "$(sqlite3 "$1" 'PRAGMA integrity_check')" = ok ] || die "the copy $1 is damaged"
}

setup_is_complete() {
    [ -r /etc/kukan/kukan.env ] &&
        cmp -s "$APP/deploy/kukan.service" /etc/systemd/system/kukan.service &&
        cmp -s "$APP/deploy/kukanjiten-httpd.conf" /etc/httpd/conf.d/kukan.conf ||
        die 'root setup is missing or older than this release: sudo bash ~/kukan-app/deploy/root-setup.sh'
}

do_check() {
    setup_is_complete
    local dir pid
    dir=$(mktemp -d)
    say 'Copying the database'
    copy_db "$dir/db.sqlite3"
    export USE_DB=$dir/db.sqlite3
    say 'Migrating the copy'
    manage check --deploy
    manage migrate --no-input
    say 'Starting the new site on the copy, on port 8001'
    (
        cd "$APP"
        set -a; . /etc/kukan/kukan.env; set +a
        export DJANGO_SETTINGS_MODULE=kukansite.settings.prod KUKAN_DB_PATH=$USE_DB
        exec .venv/bin/gunicorn --config deploy/gunicorn.conf.py --bind 127.0.0.1:8001 \
            kukansite.wsgi:application > "$dir/gunicorn.log" 2>&1
    ) &
    pid=$!
    local ok=0 from=$SECONDS
    wait_for_gunicorn 8001 && ok=1
    kill "$pid" 2> /dev/null; wait "$pid" 2> /dev/null || true
    [ $ok = 1 ] || { tail -30 "$dir/gunicorn.log"; rm -r "$dir"; die 'the new site did not start'; }
    rm -r "$dir"
    say "The new site works. It answered after $((SECONDS - from)) seconds."
}

start_new() {
    manage migrate --no-input && sctl enable --now kukan.service && wait_for_gunicorn 8000 &&
        sctl enable --now httpd.service && check_site
}

do_switch() {
    setup_is_complete
    systemctl is-active -q Apache.service || die 'the old site is not running'
    [ ! -e "$SAVED/crontab" ] || die "$SAVED/crontab exists: a switch was already made. Move that folder away first."
    mkdir -p -m 0700 "$SAVED"
    crontab -l > "$SAVED/crontab"
    say 'Stopping the nightly jobs and the old site'
    crontab -r
    sctl disable --now Apache.service || { crontab "$SAVED/crontab"; rm "$SAVED/crontab"; die 'could not stop the old site'; }
    if ! copy_db "$SAVED/db-$STAMP.sqlite3" || ! { say 'Starting the new site'; start_new; }; then
        echo 'The new site did not pass. Going back to the old one.' >&2
        do_back
        exit 1
    fi
    # After the switch, not part of it: the site is up whatever happens here.
    say 'Installing the nightly jobs, with the Anki sync off'
    manage set_cron --exec > /dev/null
    crontab -l | sed '/sync_anki/s/^/#/' | crontab -
    crontab -l
    say "The new site is live. Database from just before: $SAVED/db-$STAMP.sqlite3"
}

do_back() {
    [ -s "$SAVED/crontab" ] || die "no $SAVED/crontab, so no switch to undo"
    say 'Stopping the new site'
    crontab -r 2> /dev/null || true
    sctl disable --now httpd.service kukan.service
    [ "$(sqlite3 "$DB" '.timeout 10000' 'PRAGMA journal_mode=DELETE')" = delete ] ||
        echo 'WARNING: the database is still in WAL mode; the old site may not be able to write.' >&2
    say 'Starting the old site'
    sctl enable --now Apache.service
    crontab "$SAVED/crontab"
    mv "$SAVED/crontab" "$SAVED/crontab-$STAMP"
    sleep 2
    expect 'the old site' 200 -o /dev/null -w '%{http_code}' https://kukanjiten.com/login/
    say 'The old site is live again, with everything entered since the switch.'
}

do_update() {
    local release=${1:?usage: live.sh update RELEASE.tar.gz} work
    systemctl is-active -q kukan.service || die 'the new site is not running; this is for later releases'
    work=$(mktemp -d /home/fred/kukan-unpack.XXXXXX)
    tar -C "$work" -xzf "$release"
    for f in kukan.service kukanjiten-httpd.conf; do
        cmp -s "$work/kukan-app/deploy/$f" "$APP/deploy/$f" ||
            echo "NOTE: deploy/$f changed. Run root-setup.sh and restart its service afterwards." >&2
    done
    mkdir -p -m 0700 "$SAVED"
    copy_db "$SAVED/db-$STAMP.sqlite3"
    say 'Replacing the release'
    sctl stop kukan.service
    if [ -d "$APP/logs" ]; then cp -a "$APP/logs" "$work/kukan-app/"; fi
    rm -rf "$APP.previous"
    mv "$APP" "$APP.previous"
    mv "$work/kukan-app" "$APP"
    rmdir "$work"
    if ! { manage migrate --no-input && sctl start kukan.service && wait_for_gunicorn 8000 && check_site; }; then
        echo 'The new release did not pass. Putting the previous one back.' >&2
        sctl stop kukan.service
        mv "$APP" "$APP.failed-$STAMP"
        mv "$APP.previous" "$APP"
        sctl start kukan.service
        wait_for_gunicorn 8000 || die 'the previous release does not start either: journalctl -u kukan'
        die "previous release restored. Database from just before: $SAVED/db-$STAMP.sqlite3"
    fi
    say "Release $(cut -c1-7 "$APP/RELEASE") is live."
}

# Read whole before running: `update` replaces this very file.
main() {
    case "${1:-}" in
        check|switch|back) "do_$1" ;;
        update) do_update "${2:-}" ;;
        *) sed -n '2,12p' "$0"; exit 2 ;;
    esac
    exit
}
main "$@"
