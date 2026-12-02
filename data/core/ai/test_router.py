"""Router preset persistence and validation (no real user settings touched)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
import settings_store as store


class RouterPresetTests(unittest.TestCase):
    def test_create_preserves_settings_and_rejects_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            path.write_text('{"other": "kept"}', encoding='utf8')
            with patch.object(store, 'SETTINGS_PATH', path), patch.object(
                store, 'router_model_levels', return_value={'a/model': ['low', 'high']}
            ):
                store.add_router_preset('pair', 'Моя пара', 'a/model', 'high', 'a/model', 'low')
                before = path.read_text(encoding='utf8')
                data = json.loads(before)
                self.assertEqual(data['other'], 'kept')
                self.assertEqual(data['router_presets'][0]['thinker']['level'], 'high')
                with self.assertRaises(ValueError):
                    store.add_router_preset('pair', 'Other', 'a/model', 'high', 'a/model', 'low')
                with self.assertRaises(ValueError):
                    store.add_router_preset('bad id', 'Other', 'a/model', 'high', 'a/model', 'low')
                with self.assertRaises(ValueError):
                    store.add_router_preset('second', 'Other', 'a/model', 'max', 'a/model', 'low')
                self.assertEqual(path.read_text(encoding='utf8'), before)


    def test_delete_preserves_other_presets_and_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            original = {'other': 'kept', 'router_presets': [
                {'id': 'first', 'name': 'First'}, {'id': 'second', 'name': 'Second'}]}
            path.write_text(json.dumps(original), encoding='utf8')
            with patch.object(store, 'SETTINGS_PATH', path):
                store.delete_router_preset('first')
                data = json.loads(path.read_text(encoding='utf8'))
                self.assertEqual(data['other'], 'kept')
                self.assertEqual(data['router_presets'], [original['router_presets'][1]])
                before = path.read_text(encoding='utf8')
                with self.assertRaises(ValueError):
                    store.delete_router_preset('missing')
                self.assertEqual(path.read_text(encoding='utf8'), before)


if __name__ == '__main__':
    unittest.main()
