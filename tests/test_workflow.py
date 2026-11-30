"""Workflow regression checks; every vault is temporary, never the user's vault."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest
from labnote.core import Vault, VaultError

ROOT = Path(__file__).resolve().parents[1]


class PortabilityTests(unittest.TestCase):
    def test_saved_vault_moves_with_app_from_unrelated_working_directory(self):
        scratch = ROOT / '.test_tmp'
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as tmp:
            base = Path(tmp)
            original = base / 'first PC' / 'Lab note'
            shutil.copytree(ROOT / 'labnote', original / 'labnote',
                            ignore=shutil.ignore_patterns('__pycache__'))
            (original / 'labnote.config.json').write_text('{"vault": "vault"}', encoding='utf-8')
            env = dict(os.environ)
            env.pop('LABNOTE_VAULT', None)
            env['PYTHONPATH'] = str(original)

            def cli(*args):
                result = subprocess.run([sys.executable, '-X', 'utf8', '-m', 'labnote.cli', *args],
                                        cwd=base, env=env, capture_output=True, text=True, encoding='utf-8')
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout

            cli('init')
            source = base / 'sample.csv'
            source.write_text('sample,value\nWT,1\n', encoding='utf-8')
            cli('import', str(source))
            cli('derive', '--type', 'figure', '--title', 'Portable figure', '--inputs', 'R0001')
            moved = base / 'second PC' / 'renamed app'
            moved.parent.mkdir()
            original.rename(moved)
            source.unlink()
            env['PYTHONPATH'] = str(moved)
            cli('verify')
            self.assertIn('R0001', cli('lineage', 'F0001'))
            self.assertTrue((moved / 'vault' / '.git').is_dir())
            self.assertFalse((base / 'vault').exists())


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / '.test_tmp'
        scratch.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.env = patch.dict(os.environ, LABNOTE_VAULT=str(self.base / 'vault'))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.v = Vault(self.base / 'vault')
        self.v.init()
        self.v.set_config(ai_backend='none')
        self.src = self.base / 'raw.csv'
        self.src.write_text('sample,value\nWT,1\nKO,2\n', encoding='utf-8')
        self.raw, _ = self.v.import_raw(self.src, experiment='test')

    def app(self, page=None):
        if page is None:
            app = AppTest.from_file(str(ROOT / 'app.py'), default_timeout=30)
        else:
            source = (ROOT / 'app.py').read_text(encoding='utf-8')
            app = AppTest.from_string(source.replace('pg.run()', f'page_{page}()'), default_timeout=30)
        app.run()
        self.assertFalse(list(app.exception))
        return app

    @staticmethod
    def widget(items, label):
        return next(w for w in items if w.label == label)

    def test_board_note_and_fix_inputs_shortcuts(self):
        note = self.v.derive('note', 'Lab memo', [self.raw.id], text='Fixture memo')
        missing = self.v.derive('figure', 'Missing inputs', [], experiment='test')
        app = self.app()
        app.button(key=f'note_card_{note.id}').click().run()
        self.assertEqual(app.session_state['board_node'], note.id)
        app.button(key=f'fix_inputs_{missing.id}').click().run()
        self.assertEqual(app.session_state['board_edit'], missing.id)
        self.assertFalse(list(app.exception))
        self.widget(app.button, 'All experiments').click().run()
        self.assertEqual(app.session_state['experiment'], '')

    def test_ui_result_keeps_source(self):
        result = self.base / 'result.csv'
        result.write_text('normalized\n2\n', encoding='utf-8')
        app = self.app('derive')
        self.widget(app.text_input, 'Title *').set_value('Normalized')
        app.multiselect[0].select(app.multiselect[0].options[0])
        self.widget(app.text_area, '…or paths on disk (one per line)').set_value(str(result))
        self.widget(app.button, '➕ Create').click().run()
        self.assertFalse(list(app.exception))
        self.v.reload()
        self.assertEqual(len(self.v.nodes()), 2)
        self.assertTrue(result.exists(), 'Adding a result must preserve its source file')
        self.assertEqual(self.v.verify(), [])

    def test_duplicate_attachment_names(self):
        a = self.base / 'a' / 'plot.csv'
        b = self.base / 'b' / 'plot.csv'
        for path, body in [(a, 'first'), (b, 'second')]:
            path.parent.mkdir()
            path.write_text(body, encoding='utf-8')
        n = self.v.derive('figure', 'Plot', [self.raw.id], files=[a, b])
        self.assertEqual(self.v.verify(), [])
        self.assertEqual(len({f.path for f in n.files}), 2)
        self.v.add_file(n.id, a)
        self.assertEqual(self.v.verify(), [])
        self.assertEqual(len({f.path for f in n.files}), 3)

    def test_cycle_rejected_without_partial_edit(self):
        p = self.v.derive('processed', 'P', [self.raw.id])
        f = self.v.derive('figure', 'F', [p.id])
        with self.assertRaises(VaultError):
            self.v.update(p.id, title='Should not save', inputs=[f.id])
        self.assertEqual(self.v.get(p.id).title, 'P')
        self.assertEqual(self.v.get(p.id).inputs, [self.raw.id])

    def test_raw_report_includes_itself(self):
        self.assertEqual([n.id for n in self.v.root_sources(self.raw.id)], [self.raw.id])
        self.assertIn(self.raw.files[0].sha256, self.v.provenance_report(self.raw.id))

    def test_ui_import_edit_and_inbox(self):
        source = self.base / 'new.csv'
        source.write_text('sample,value\nnew,3\n', encoding='utf-8')
        app = self.app('import')
        self.widget(app.text_area, 'Paths').set_value(str(source)).run()
        self.widget(app.button, 'Import from paths').click().run()
        self.assertFalse(list(app.exception))
        self.assertTrue(source.exists())
        self.widget(app.text_input, 'Title').set_value('Edited raw title')
        self.widget(app.button, '💾 Save').click().run()
        self.assertFalse(list(app.exception))
        self.v.reload()
        self.assertEqual(self.v.get('R0002').title, 'Edited raw title')
        folder = self.v.inbox_dir / 'inbox-experiment'
        folder.mkdir()
        (folder / 'new.txt').write_text('unique inbox content', encoding='utf-8')
        (folder / 'duplicate.csv').write_bytes(self.src.read_bytes())
        self.widget(app.button, '⚙ Process inbox').click().run()
        self.assertFalse(list(app.exception))
        self.v.reload()
        self.assertEqual(len(self.v.nodes()), 3)
        self.assertEqual(self.v.get('R0003').experiment, 'inbox-experiment')
        self.assertEqual(self.v.verify(), [])

    def test_cli_create_edit_attach_and_verify_failure(self):
        def cli(*args):
            return subprocess.run([sys.executable, '-m', 'labnote.cli', '--vault', str(self.v.root), *args],
                                  cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
        for args in [('import', str(self.src)),
                     ('derive', '--type', 'processed', '--title', 'CLI result', '--inputs', self.raw.id),
                     ('edit', 'P0001', '--method', 'Normalization'),
                     ('attach', 'P0001', str(self.src))]:
            result = cli(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.v.reload()
        n = self.v.get('P0001')
        self.assertEqual(n.method, 'Normalization')
        self.v.abs_path(n.files[0].path).write_text('damaged', encoding='utf-8')
        result = cli('verify')
        self.assertEqual(result.returncode, 1)
        self.assertIn('PROBLEM P0001', result.stdout)

    def test_main_pages_and_cli(self):
        self.app()
        for page in ['import', 'derive', 'explore', 'trace', 'history', 'settings']:
            with self.subTest(page=page):
                a = self.app(page)
                if page == 'history':
                    a.button[0].click().run()
                    self.assertFalse(list(a.exception))
                    self.assertTrue(list(a.success))
        dup, created = self.v.import_raw(self.src)
        self.assertFalse(created)
        self.assertEqual(dup.id, self.raw.id)
        p = self.v.derive('processed', 'Normalized', [self.raw.id])
        f = self.v.derive('figure', 'Plot', [p.id])
        c = self.v.derive('conclusion', 'Claim', [f.id], text='Supported claim')
        for args in [['list'], ['lineage', c.id], ['report', c.id], ['verify'], ['audit'], ['history']]:
            r = subprocess.run([sys.executable, '-m', 'labnote.cli', '--vault', str(self.v.root), *args],
                               cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.v.root_sources(c.id)[0].id, self.raw.id)
        self.assertTrue(self.v.history())


if __name__ == '__main__':
    unittest.main()
