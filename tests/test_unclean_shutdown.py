"""dev98: a power cut during a database write no longer stops the bridge from starting.

The Pi lost power while the bridge was writing; SQLite left `bridge.sqlite3-journal`. Only a
read-write connection can replay that journal, so the read-only startup check failed with
"attempt to write a readonly database" and the bridge refused to start on every restart.
Synthetic files only; no radio, broker or live state.
"""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from unittest.mock import patch

from avionmesh_pi import quickstart as q
import test_quickstart as base


class UncleanShutdown(base.InstallationTests):
    """Reuses the synthetic installation fixture; only the tests below run here."""

    def setUp(self):
        super().setUp()
        with redirect_stdout(io.StringIO()):
            self.initialize()
        store = self.store()
        try:
            self.sequence = store.allocate_sequence()
            self.state_id = store.get('state_id')
        finally:
            store.close()
        self.db = self.root / 'bridge/state/bridge.sqlite3'
        self.journal = self.db.with_name(self.db.name + '-journal')

    def crash_mid_write(self):
        """Leave the database and journal exactly as a power cut in mid-transaction would."""
        scratch = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, scratch)
        live = scratch / 'live.sqlite3'
        shutil.copyfile(self.db, live)
        db = sqlite3.connect(live, isolation_level=None)
        try:
            db.execute('PRAGMA cache_size=10')
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE metadata SET value=? WHERE key='sequence'", (json.dumps(self.sequence + 5000),))
            db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('tx_retirement', ?)", (json.dumps({'synthetic': True}),))
            db.execute('CREATE TABLE unfinished(x)')
            db.executemany('INSERT INTO unfinished VALUES (?)', [(os.urandom(4000),) for _ in range(200)])
            shutil.copyfile(live, self.db)  # changed pages already spilled into the database file
            shutil.copyfile(live.with_name(live.name + '-journal'), self.journal)
            db.execute('ROLLBACK')
        finally:
            db.close()
        for path in (self.db, self.journal):
            path.chmod(0o600)
        with self.assertRaises(sqlite3.OperationalError):  # the dev97 failure
            ro = sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True)
            try:
                ro.execute('SELECT count(*) FROM metadata').fetchone()
            finally:
                ro.close()

    def start(self):
        out = io.StringIO()
        with redirect_stdout(out):
            config = q.existing_config(self.root, base.HOST, base.PORT, 'hci0')
        return config, out.getvalue()

    def test_interrupted_write_is_rolled_back_and_the_bridge_starts(self):
        self.crash_mid_write()
        config, out = self.start()
        self.assertEqual(config['http_port'], base.PORT)
        self.assertIn('unfinished database write', out)
        self.assertFalse(self.journal.exists())
        store = self.store()
        try:
            self.assertEqual(store.get('state_id'), self.state_id)
            self.assertEqual(store.get('sequence'), self.sequence)  # the unfinished change is gone
            self.assertIsNone(store.get('tx_retirement'))
            self.assertGreater(store.allocate_sequence(), self.sequence)
        finally:
            store.close()
        db = sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True)
        try:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='unfinished'").fetchone())
        finally:
            db.close()
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)

    def test_second_start_is_quiet(self):
        self.crash_mid_write()
        self.start()
        _, out = self.start()
        self.assertNotIn('unfinished database write', out)

    def test_clean_start_only_reads(self):
        opened = []
        real = sqlite3.connect
        def spy(target, *args, **kwargs):
            opened.append(str(target))
            return real(target, *args, **kwargs)
        with patch.object(q.sqlite3, 'connect', spy):
            _, out = self.start()
        self.assertEqual([u.rsplit('?', 1)[-1] for u in opened], ['mode=ro'])
        self.assertNotIn('unfinished database write', out)

    def test_empty_leftover_journal_blocks_nothing(self):
        self.journal.write_bytes(b'')
        self.journal.chmod(0o600)
        _, out = self.start()
        self.assertNotIn('unfinished database write', out)

    def test_symlinked_journal_is_refused_and_untouched(self):
        self.crash_mid_write()
        target = Path(self.temp.name) / 'elsewhere-journal'
        os.replace(self.journal, target)
        self.journal.symlink_to(target)
        before = (self.db.read_bytes(), target.read_bytes())
        with self.assertRaises(q.SetupError):
            self.start()
        self.assertTrue(self.journal.is_symlink())
        self.assertEqual((self.db.read_bytes(), target.read_bytes()), before)

    def test_shared_journal_is_refused_and_preserved(self):
        self.crash_mid_write()
        self.journal.chmod(0o644)
        before = (self.db.read_bytes(), self.journal.read_bytes())
        with self.assertRaises(q.SetupError):
            self.start()
        self.assertEqual((self.db.read_bytes(), self.journal.read_bytes()), before)

    def test_committed_retirement_is_still_refused_after_rollback(self):
        db = sqlite3.connect(self.db)
        try:
            with db:
                db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('tx_retirement', ?)", (json.dumps({'synthetic': True}),))
        finally:
            db.close()
        self.crash_mid_write()
        with self.assertRaises(q.SetupError):
            self.start()
        self.assertFalse(self.journal.exists())

    # Inherited tests run in their own module.
    for _name in [n for n in dir(base.InstallationTests) if n.startswith('test_')]:
        locals()[_name] = None
    del _name


if __name__ == '__main__':
    import unittest
    unittest.main()
