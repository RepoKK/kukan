"""Write kukan.env from the settings of the old site, so nobody retypes a secret.

    ~/pyenv3.11/bin/python ~/kukan-app/deploy/make_env.py ~/kukan ~/kukan.env

Runs on the server with the old site's Python. It reads the old
kukansite/settings_prod.py, fills in deploy/kukan.env.example and writes the
result readable by its owner only. It prints names, never values.
"""
import os
import pathlib
import re
import secrets
import sys

EXAMPLE = pathlib.Path(__file__).with_name('kukan.env.example')


def quote(value):
    """The file is read by both sh and systemd. They agree on plain words and
    on single quotes, and on nothing else."""
    value = str(value)
    if re.fullmatch(r'[\w./:@+,%=-]*', value, re.ASCII):
        return value
    if "'" in value or '\n' in value:
        raise ValueError('a value contains a quote or a line break')
    return f"'{value}'"


def values_from(old):
    """The new variables, out of the old settings module."""
    values = {
        # The live key was never in git, unlike the development one, so there
        # is nothing to rotate and nobody has to log in again.
        'DJANGO_SECRET_KEY': old.SECRET_KEY,
        'DROPBOX_TOKEN': old.DROPBOX_TOKEN,
        'TEMPMON_API_KEY': old.TEMPMON_API_KEY,
        'BRUNCH_SYNC_KEY': secrets.token_urlsafe(32),
        'KUKAN_DB_PATH': old.DATABASES['default']['NAME'],
        'DJANGO_ADMINS': ','.join(email for _, email in old.ADMINS),
        'DJANGO_SERVER_EMAIL': old.SERVER_EMAIL,
    }
    for account in ('Ayumi', 'Fred', 'Test2'):
        for field in ('user', 'password'):
            values[f'ANKI_{account}_{field}'.upper()] = old.ANKI_ACCOUNTS[account][field]
    for name in ('EMAIL_HOST', 'EMAIL_PORT', 'EMAIL_HOST_USER', 'EMAIL_HOST_PASSWORD', 'EMAIL_USE_TLS'):
        if hasattr(old, name):
            values[name] = getattr(old, name)
    return values


def fill(example, values):
    """Set each variable on its line in the example, commented out or not."""
    for name, value in values.items():
        line = f'{name}={quote(value)}'
        example, count = re.subn(rf'^#?{name}=.*$', lambda _, line=line: line, example, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(f'{name} is not in the example once')
    return example


def main(old_site, target):
    sys.path.insert(0, old_site)
    from kukansite import settings_prod

    values = values_from(settings_prod)
    text = fill(EXAMPLE.read_text(encoding='utf-8'), values)
    # Created private, not made private afterwards, and never overwritten.
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as f:
        f.write(text)
    print(f'Wrote {target}:', ', '.join(values))


if __name__ == '__main__':
    main(*sys.argv[1:])
