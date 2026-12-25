import os

from django.conf import settings
from django.core.mail import mail_admins
from django.template.loader import render_to_string

from kukan.anki_dj import AnkiProfile
from kukan.exporting import Exporter
from utils_django.management_command import FBaseCommand


class Command(FBaseCommand):
    help = 'Sync Anki'

    def add_arguments(self, parser):
        parser.add_argument(
            '--profile',
            dest='profile',
            default='',
            help='Only sync this profile'
                 ' (all defined profiles are sync by default)',
        )
        parser.add_argument(
            '--max_delete_count',
            dest='max_delete_count',
            type=int,
            default=5,
            help='Maximum number of card which can be deleted',
        )

    def handle_cmd(self, *args, **options):
        results = {}
        for profile in options['profile'].split() or AnkiProfile.profile_list():
            dir_to_clear = settings.ANKI_IMPORT_DIR
            list(map(os.unlink, (os.path.join(dir_to_clear, f)
                                 for f in os.listdir(dir_to_clear))))

            Exporter('all', profile).export()
            results[profile] = AnkiProfile(profile,
                                           options['max_delete_count']).sync()

        # Send email only if there are some changes
        if any(counts[change] for decks in results.values()
               for counts in decks.values()
               for change in ['added', 'updated', 'deleted']):
            mail_admins('Anki sync results', '',
                        fail_silently=False,
                        html_message=render_to_string(
                            'kukan/anki_sync_email.html', {'results': results}))
