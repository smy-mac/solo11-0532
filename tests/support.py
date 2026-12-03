import json
import tempfile
import unittest
from pathlib import Path

from wave_energy.demo import FIXTURES
from wave_energy.service import write
from wave_energy.store import connect, initialize
from wave_energy.values import exact


CASES = json.loads((FIXTURES / 'handover.json').read_text())


class DatabaseCase(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix='wave-test-')
        self.addCleanup(workspace.cleanup)
        self.path = Path(workspace.name) / 'test.sqlite'
        self.db = self.open()
        self.addCleanup(self.db.close)
        initialize(self.db)

    def open(self):
        return connect(self.path)

    def apply(self, fixture):
        return write(self.db, fixture['command'], fixture['input'])

    def run_fixtures(self, fixtures):
        results = []
        for fixture in fixtures:
            result = self.apply(fixture)
            if 'reject' in fixture:
                self.assertFalse(result['ok'], result)
                self.assertEqual(result['code'], fixture['reject'])
            else:
                self.assertTrue(result['ok'], result)
            results.append(result)
        return results

    def energies(self, row, **values):
        for name, value in values.items():
            with self.subTest(energy=name):
                self.assertEqual(exact(row[name]), exact(value))

    def bench(self, kind, branch='normal'):
        return json.loads((FIXTURES / f'{kind}-{branch}.json').read_text())
