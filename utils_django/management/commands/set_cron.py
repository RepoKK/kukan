import os
import subprocess
import sys

from django.conf import settings

from utils_django.management_command import FBaseCommand


class Command(FBaseCommand):
    """
    Settings format:
    CRON_CFG = [
        {
            'schedule': '10 12  * * 0-6',
            'command': 'django_management_command',
            'arguments': {
                'arg_1': 'value',
                'arg_2': 'value',
                'arg_flag': None,           # For flag-type arguments, without value
            }
        },
        ...
    ]
    """

    help = 'Set crontab for Django'

    def add_arguments(self, parser):
        parser.add_argument(
            '--exec',
            dest='exec',
            action='store_true',
            help='Replace the existing cron with generated one.'
        )

    # cron runs with a near-empty environment: it does not read the shell
    # profile, and it does not load /etc/kukan/kukan.env. Without this prefix
    # the nightly jobs start with no DJANGO_SECRET_KEY and no DROPBOX_TOKEN,
    # so `kukansite.settings.prod` raises ImproperlyConfigured and backup_db
    # never runs. `set -a` exports everything the file defines; `set +a`
    # restores the default so nothing later is exported by accident.
    #
    # The settings module is pinned to the one generating the crontab, and
    # after the env file so that it wins. manage.py falls back to the dev
    # settings when nothing names a module, which is how the nightly jobs
    # would otherwise run: DEBUG on, and dummy AnkiWeb accounts.
    ENV_FILE = '/etc/kukan/kukan.env'

    def __init__(self):
        super().__init__()
        virtual_env = os.path.join(sys.exec_prefix, 'bin', 'activate')
        env_file = getattr(settings, 'CRON_ENV_FILE', self.ENV_FILE)
        load_env = f'set -a; . {env_file}; set +a; ' if env_file else ''
        self.env_prefix = (
            f'{load_env}export DJANGO_SETTINGS_MODULE='
            f'{os.environ["DJANGO_SETTINGS_MODULE"]};')
        self.base_string = (
            f'{{}} {self.env_prefix} source {virtual_env}; '
            f'python {{}}/manage.py {{}}')
        self.cron_cfg = getattr(settings, 'CRON_CFG', [])

    def _cron_cmd(self, cfg):
        if cfg.get('non_django', False):
            base = '{} {}'.format(cfg['schedule'], cfg['command'])
        else:
            base = self.base_string.format(cfg['schedule'], settings.BASE_DIR, cfg['command'])

        return ' '.join([base] + [f'--{k}{" " + str(v) if v else ""}' for k, v in cfg.get('arguments', {}).items()])

    def get_all_configs(self):
        list_cfg_string = []
        for cfg in self.cron_cfg:
            try:
                list_cfg_string.append(self._cron_cmd(cfg))
            except KeyError as e:
                self.stdout.write(f'Key {e} not found in config: {cfg}')
                return ''
        return '\n'.join(list_cfg_string) + '\n'

    def handle_cmd(self, *args, **options):
        cron_content = self.get_all_configs()
        if cron_content:
            if options['exec']:
                cron = subprocess.Popen("crontab", stdin=subprocess.PIPE)
                cron.communicate(cron_content.encode())

                self.stdout.write(f'Set cron as:\n{cron_content}')
            else:
                self.stdout.write(
                    f'Generated cron:\n{cron_content}\nUse the --exec flag to replace existing cron'
                )
