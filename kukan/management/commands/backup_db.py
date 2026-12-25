import bz2
import datetime
import logging
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import dropbox
from django.conf import settings
from django.db import connection
from dropbox import exceptions, files

from utils_django.management_command import FBaseCommand
from utils_django.models import ManagementCommandRun

logger = logging.getLogger(__name__)


# Backup strategy:
# Keep 90days of daily backup
# Keep all backups from the 01, 11 and 21 of each month
class DbBackup:
    daily_days_to_keep = 45

    def __init__(self, db_path: Path, dbx_base_dir: str,
                 has_command_lock: bool = False):
        """
        :param db_path: the full path of the DB file to back up
        :param dbx_base_dir: the directory under which to back up in Dropbox
        :param has_command_lock: the DB holds the management command lock,
            to be cleared in the backup
        """
        self.db_name = db_path
        self.dbx_base_dir = '/' + dbx_base_dir
        self.has_command_lock = has_command_lock
        self.dbx_daily_folder = self.dbx_base_dir + '/daily'
        self.backup_date = None
        self.filename = None
        self.backup_path = None
        self.compressed_backup = None

        self.dbx = dropbox.Dropbox(settings.DROPBOX_TOKEN)

    def _set_backup_day(self):
        today = datetime.datetime.today()
        self.backup_date = today.strftime('%Y-%m-%d')
        self.filename = f'{self.db_name.name}_{self.backup_date}'
        self.backup_path = Path(settings.DB_BACKUP) / self.filename
        self.compressed_backup = Path(str(self.backup_path) + '.bz2')
        self.string_format = (today - datetime.timedelta(
            days=self.daily_days_to_keep)).strftime('%Y-%m-%d')
        self.daily_keep_cutoff = self.string_format
        logger.info(f'Backup file {self.db_name} for {self.backup_date}, '
                    f'remove daily backup older than {self.daily_keep_cutoff}')

    def _db_backup(self):
        os_cmd = f'sqlite3 {self.db_name} ".backup \'{self.backup_path}\'"'
        try:
            subprocess.run(os_cmd, shell=True, stdout=subprocess.PIPE,
                           check=True)
            if self.has_command_lock:
                self._clear_command_lock()
            tar_bz2_contents = bz2.compress(self.backup_path.read_bytes())
            self.compressed_backup.write_bytes(tar_bz2_contents)
        except subprocess.CalledProcessError as err:
            logger.error('Failed to backup database: %s', err.output)
            raise

    def _clear_command_lock(self):
        """
        This command holds the lock while it takes the backup, so the copy
        contains it. Left in, it would block every nightly job in a database
        restored from that backup.
        """
        table = ManagementCommandRun._meta.db_table
        with closing(sqlite3.connect(self.backup_path)) as conn, conn:
            conn.execute(f'DELETE FROM {table}')

    def _upload_file_to_dropbox(self, source_file, destination_dir):
        logger.info(f'Upload file {source_file} to {destination_dir}')
        with open(source_file, 'rb') as f:
            data = f.read()
        try:
            self.dbx.files_upload(data, destination_dir,
                                  files.WriteMode.overwrite, mute=True)
        except exceptions.ApiError as err:
            logger.error('Dropbox API error: %s', err)
            raise

    def _upload_to_dropbox(self):
        dbx_filename = self.compressed_backup.name
        self._upload_file_to_dropbox(
            self.compressed_backup,
            f'{self.dbx_daily_folder}/{dbx_filename}'
        )
        if self.backup_date[-2:] in ['01', '11', '21']:
            self._upload_file_to_dropbox(
                self.compressed_backup,
                f'{self.dbx_base_dir}'
                f'/{self.backup_date[0:4]}'
                f'/{self.backup_date[5:7]}'
                f'/{dbx_filename}')
        os.remove(self.backup_path)
        os.remove(self.compressed_backup)

        for e in ([e for e
                   in self.dbx.files_list_folder(self.dbx_daily_folder).entries
                   if e.name[-14:-4] < self.daily_keep_cutoff]):
            self.dbx.files_delete_v2(e.path_lower)
            logger.info('Remove file: %s', e.path_lower)

        for e in self.dbx.files_list_folder(self.dbx_base_dir).entries:
            year = re.match('(20[0-9][0-9])', e.name)
            if year and datetime.datetime.today().year - int(year[1]) > 2:
                self.dbx.files_delete_v2(e.path_lower)

    def backup_and_upload(self):
        self._set_backup_day()
        self._db_backup()
        self._upload_to_dropbox()


class Command(FBaseCommand):
    help = 'Backup SQLite file to Dropbox'

    def add_arguments(self, parser):
        pass

    def handle_cmd(self, *args, **options):
        DbBackup(Path(connection.settings_dict['NAME']),
                 'DjangoDB', has_command_lock=True).backup_and_upload()

        anki_db_name = 'collection.anki2'
        for account, acc_details in settings.ANKI_ACCOUNTS.items():
            if acc_details['backup']:
                DbBackup(Path(settings.ANKI_DB_DIR) / account / anki_db_name,
                         'Anki/' + account).backup_and_upload()
