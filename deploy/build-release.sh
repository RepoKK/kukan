#!/bin/bash
# Build a release for the live server. Run it on a PC with podman, never on the
# server: that has 451 MB of RAM, and building there has taken the site down.
#
#   deploy/build-release.sh kukan-release.tar.gz
#
# The result is one folder, kukan-app, holding the committed code (HEAD), its
# own Python, every dependency, compiled bytecode and the collected static
# files. It only works at /home/fred/kukan-app, because a virtualenv contains
# its own path. It holds no secrets and no database.
#
# It is built inside the staging image, which has the server's glibc.
#   IMAGE=...    another image (default kukan-staging)
#   PODMAN=...   another way to call podman
set -euo pipefail

APP=/home/fred/kukan-app

if [ "${1:-}" = --inside ]; then
    # In the container: stdout is the finished archive, so keep it clean.
    exec 3>&1 1>&2
    cd "$APP"
    export UV_PYTHON_INSTALL_DIR=$APP/.python UV_PROJECT_ENVIRONMENT=$APP/.venv \
           UV_PYTHON_PREFERENCE=only-managed UV_LINK_MODE=copy
    uv sync --locked --no-dev
    # A glibc that is too old shows when anki is imported, not when installed.
    .venv/bin/python -c 'import anki.collection, sqlite3; print("SQLite", sqlite3.sqlite_version)'
    .venv/bin/python -m compileall -q -j 1 .venv/lib/python3.12/site-packages \
        brunch bustime kukan kukansite passkeys tempmon utils_django
    .venv/bin/python manage.py collectstatic --no-input
    rm -rf logs
    tar -C "$(dirname "$APP")" --owner=fred:1000 --group=fred:1000 -cf - "$(basename "$APP")" | gzip >&3
    exit
fi

out=${1:?usage: deploy/build-release.sh OUTPUT.tar.gz}
cd "$(dirname "$0")/.."
commit=$(git rev-parse HEAD)
echo "Building $commit"
# autocrlf off: on Windows the archive would otherwise get CRLF line ends.
git -c core.autocrlf=false archive --prefix=kukan-app/ HEAD |
    ${PODMAN:-podman} run -i --rm --entrypoint bash "${IMAGE:-kukan-staging}" -c \
        "mkdir -p /home/fred && tar -C /home/fred -xf - && echo $commit > $APP/RELEASE && bash $APP/deploy/build-release.sh --inside" \
    > "$out"
gzip -t "$out"
ls -l "$out"
