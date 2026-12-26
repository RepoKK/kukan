#!/bin/bash
# The steps that need root, once:
#
#   sudo bash /home/fred/kukan-app/deploy/root-setup.sh
#
# Installs the environment file, the kukan service and the Apache site. It
# starts and stops nothing: the old site keeps running, from its own Apache
# with its own configuration, until `deploy/live.sh switch`.
set -euo pipefail

APP=/home/fred/kukan-app
[ "$EUID" = 0 ] || { echo 'Run this with sudo.' >&2; exit 1; }

# Readable by fred, for the nightly jobs. Not by the kukan group, which the
# apache user is in: Apache has no use for the application's secrets any more.
install -d -o root -g fred -m 0750 /etc/kukan
if [ -e /home/fred/kukan.env ]; then
    install -o root -g fred -m 0640 /home/fred/kukan.env /etc/kukan/kukan.env
    rm /home/fred/kukan.env
fi
[ -s /etc/kukan/kukan.env ] || { echo 'No kukan.env. Run deploy/make_env.py first.' >&2; exit 1; }

install -o root -g root -m 0644 "$APP/deploy/kukan.service" /etc/systemd/system/kukan.service
install -o root -g root -m 0644 "$APP/deploy/kukanjiten-httpd.conf" /etc/httpd/conf.d/kukan.conf
systemctl daemon-reload

# mod_ssl's own ssl.conf names a certificate that is only generated the first
# time httpd.service starts. Until then the check below fails.
systemctl start httpd-init.service
httpd -t

echo 'Root setup done. Nothing on the live site has changed.'
