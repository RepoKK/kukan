import csv
import logging
import os
import weakref
from collections import namedtuple

from django.conf import settings

# `anki` is imported where it is used. The web application imports this module
# for its list of profiles, and should not carry 30 MB of library for that.

Deck = namedtuple('Deck', ['name', 'model', 'file_name'])
logger = logging.getLogger(__name__)

# Notes can be longer than the csv module's default limit of 128 kB.
csv.field_size_limit(2 ** 31 - 1)


class AnkiProfile:
    def __init__(self, profile, max_delete_count=0):
        self.name = profile
        self.profile = settings.ANKI_ACCOUNTS[profile]
        self.profile['decks'] = [
            Deck(x, m, y + '.csv') for x, m, y in [
                ('四字熟語', 'Cloze Yoji', 'dj_anki_yoji'),
                ('書き取り', 'Kakitori', 'dj_anki_kaki'),
                # ('漢字', 'Japanese Kanji', 'dj_anki_kanji'),
                ('読み', 'Yomi', 'dj_anki_yomi'),
                ('諺', 'Kotowaza', 'dj_anki_kotowaza'),
            ]]
        self.max_delete_count = max_delete_count
        self.col = None
        self._finalizer = weakref.finalize(self, self.close_collection)

    def open_collection(self):
        from anki.collection import Collection

        self.col = Collection(os.path.join(settings.ANKI_DB_DIR,
                                           self.name,
                                           r'collection.anki2'))

    def close_collection(self):
        if self.col:
            self.col.close()

    @classmethod
    def profile_list(cls):
        return settings.ANKI_ACCOUNTS.keys()

    @property
    def kind_list(self):
        return [d.file_name[3:-4] for d in self.profile['decks']]

    @staticmethod
    def get_deck_import_file(deck):
        file_name = os.path.join(settings.ANKI_IMPORT_DIR, deck.file_name)
        assert os.path.exists(file_name)
        return file_name

    def import_file(self, deck):
        from anki.collection import ImportCsvRequest

        file_name = self.get_deck_import_file(deck)
        metadata = self.col.get_csv_metadata(path=file_name, delimiter=None)
        request = ImportCsvRequest(path=file_name, metadata=metadata)
        response = self.col.import_csv(request)

        return (len(response.log.new),
                len(response.log.first_field_match),
                len(response.log.duplicate))

    def delete_missing_notes(self, deck, anki_rows):
        """Delete the deck's notes which the site no longer exports.

        :param anki_rows: every note in the collection, as read_anki_csv
            returns them with the GUID: (guid, notetype, deck, first field)
        """
        web_notes = self.read_anki_csv(self.get_deck_import_file(deck))
        assert len(web_notes) == len(set(web_notes))
        web_notes = set(web_notes)

        anki_notes = [(guid, tuple(note)) for guid, *note in anki_rows
                      if note[1] == deck.name]
        # The import ran first, so a note only the site has means it failed.
        assert web_notes <= {note for _, note in anki_notes}

        missing = {guid for guid, note in anki_notes if note not in web_notes}
        list_to_delete = [
            note_id for guid, note_id
            in self.col.db.all("select guid, id from notes") if guid in missing]

        if (len_del := len(list_to_delete)) == 0:
            pass
        if len_del > self.max_delete_count:
            print(f'Too many cards to delete ({len_del})')
            logger.error(f'{self.name}: Too many cards to delete '
                         f'({len_del}, max: {self.max_delete_count})')
        elif len_del > 0:
            print(f'Delete {len_del} card(s)')
            logger.info(f'{self.name}: Delete {len_del} cards')
            self.col.remove_notes(list_to_delete)

        return len_del

    @staticmethod
    def read_anki_csv(file_name, with_guid=False):
        comments = [
               '#separator:tab',
               '#html:true'
                   ] + (['#guid column:1'] if with_guid else []) + [
                f'#notetype column:{with_guid+1}',
                f'#deck column:{with_guid+2}'
        ]
        with open(file_name, encoding='utf-8', newline='') as input_file:
            head = [next(input_file).strip() for _ in range(len(comments))]
            assert head == comments, 'Expected comments not found'
            return [tuple(row[:3 + with_guid])
                    for row in csv.reader(input_file, delimiter='\t') if row]

    def apply_to_anki(self):
        decks = [d.name for d in self.profile['decks']]
        assert not len(set(decks) -
                       {e.name for e in self.col.decks.all_names_and_ids()})

        result = {}

        for deck in self.profile['decks']:
            file_name = os.path.join(settings.ANKI_IMPORT_DIR, deck.file_name)
            assert os.path.exists(file_name)

            # Import the additions/changes
            added, updated, unchanged = self.import_file(deck)
            result[deck.name] = {'added': added, 'updated': updated,
                                 'deleted': 0, 'unchanged': unchanged}

        # Export the current Anki note in file with below format
        # CC[7j9a$Y`<tab>Japanese Kanji<tab>漢字<tab>一<tab>one...
        anki_export_file = os.path.join(settings.ANKI_IMPORT_DIR,
                                        'anki_export.csv')
        self.col.export_note_csv(
            out_path=anki_export_file, limit=100000,
            with_html=True, with_notetype=True, with_deck=True,
            with_tags=False, with_guid=True)
        anki_rows = self.read_anki_csv(anki_export_file, True)
        assert len(anki_rows) == len(set(anki_rows))

        for deck in self.profile['decks']:
            # Remove notes deleted from the web
            result[deck.name]['deleted'] = self.delete_missing_notes(
                deck, anki_rows)

        return result

    def sync_server(self, *, initial_sync):
        from anki.sync_pb2 import SyncStatusResponse

        logger.info(f'{"Initial" if initial_sync else "Final"} sync')
        auth = self.col.sync_login(self.profile['user'],
                                   self.profile['password'], None)

        full_sync = False

        if (sync_status := self.col.sync_status(auth).required) == \
                SyncStatusResponse.NORMAL_SYNC:
            logger.info('Sync with server: Need normal sync')
            sync_res = self.col.sync_collection(auth, False)
            logger.info(sync_res)
            full_sync = (sync_res.required == SyncStatusResponse.FULL_SYNC)
        elif sync_status == SyncStatusResponse.NO_CHANGES:
            logger.info('Sync with server: No change')
        elif sync_status == SyncStatusResponse.FULL_SYNC:
            full_sync = True
        else:
            raise Exception('Return value not expected')

        if full_sync:
            logger.info('Sync from server: Need Full sync')
            if initial_sync:
                logger.info(self.col.full_upload_or_download(
                    auth=auth, server_usn=None, upload=False))
            else:
                raise Exception('Full sync not allowed on final sync')

    def sync(self):
        self.open_collection()
        self.sync_server(initial_sync=True)
        result = self.apply_to_anki()
        self.sync_server(initial_sync=False)
        for deck, counts in result.items():
            logger.info(f'{self.name} {deck}: {counts}')

        return result
