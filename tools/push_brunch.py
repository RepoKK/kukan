"""Send GDash's restaurant tables to kukan. Runs on the PC, not on the server.

    python tools/push_brunch.py https://kukanjiten.com

Standard library only, so any Python will do. It sends when the files differ
from the last successful send and otherwise does nothing, so it can run every
few minutes from the Task Scheduler. Anything that goes wrong exits non-zero
and is tried again on the next run.

The key is the server's BRUNCH_SYNC_KEY, read from the environment variable of
that name or from ~/.kukan/brunch_sync_key.
"""
import argparse
import hashlib
import json
import os
import pathlib
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

CONFIG_DIR = pathlib.Path.home() / '.kukan'
DATA_DIR = pathlib.Path('D:/Docs/ZZ_Budget/Data')
LOCAL_HOSTS = ('localhost', '127.0.0.1')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('site', help='for example https://kukanjiten.com')
    parser.add_argument('--data-dir', type=pathlib.Path, default=DATA_DIR)
    parser.add_argument('--config-dir', type=pathlib.Path, default=CONFIG_DIR)
    parser.add_argument('--force', action='store_true', help='send even if nothing changed')
    parser.add_argument('--insecure', action='store_true',
                        help='accept any certificate; localhost only, for the staging tunnel')
    args = parser.parse_args(argv)

    site = urllib.parse.urlsplit(args.site)
    local = site.hostname in LOCAL_HOSTS
    if site.scheme != 'https' and not local:
        parser.error('the site must be https, or the key travels in clear')
    if args.insecure and not local:
        parser.error('--insecure is only for localhost')

    try:
        # Parsed, not just copied: GDash may be halfway through writing one.
        payload = {name: json.loads((args.data_dir / f'{name}.json').read_text(encoding='utf-8'))
                   for name in ('restaurants', 'visits')}
    except (OSError, ValueError) as e:
        return fail(f'cannot read the data: {e}')

    body = json.dumps(payload, ensure_ascii=False).encode()
    digest = hashlib.sha256(body).hexdigest()
    state_file = args.config_dir / 'brunch_sent.json'
    sent = read_state(state_file)
    if sent.get(args.site) == digest and not args.force:
        print('Nothing changed since the last send.')
        return 0

    key = os.environ.get('BRUNCH_SYNC_KEY')
    if not key:
        try:
            key = (args.config_dir / 'brunch_sync_key').read_text(encoding='utf-8').strip()
        except OSError as e:
            return fail(f'no key: {e}')

    request = urllib.request.Request(
        args.site.rstrip('/') + '/brunch/sync/', data=body, method='POST',
        headers={'Content-Type': 'application/json', 'X-Api-Key': key})
    context = ssl._create_unverified_context() if args.insecure else None
    try:
        with urllib.request.urlopen(request, timeout=30, context=context) as response:
            result = json.load(response)
        print(f'Sent {result["restaurants"]} restaurants and {result["visits"]} visits.')
    except urllib.error.HTTPError as e:
        return fail(f'the server answered {e.code}: {e.read(300).decode(errors="replace")}')
    except (OSError, ValueError, KeyError) as e:
        return fail(f'sending failed: {e!r}')
    for row in result.get('skipped', []):
        print(f'Left out {row}')

    args.config_dir.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({**sent, args.site: digest}), encoding='utf-8')
    return 0


def read_state(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def fail(message):
    print(message, file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
