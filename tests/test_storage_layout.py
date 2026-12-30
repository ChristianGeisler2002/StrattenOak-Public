import hashlib
import json
from pathlib import Path
import unittest

from stratten_oak.__main__ import status
from stratten_oak.ledger import ROLE_TOKEN_CAPS


ROOT = Path(__file__).resolve().parent.parent


class StorageLayoutTests(unittest.TestCase):
    def test_backend_scene_and_archives_use_bound_expansion_volume(self):
        layout = json.loads((ROOT / 'config/storage_layout.json').read_text())
        self.assertEqual(layout['project_root'], r'D:\StrattenOak\backend')
        self.assertEqual(layout['archive_root'], r'D:\StrattenOak')
        self.assertEqual(Path(layout['office_scene']).parent, Path(r'D:\StrattenOak\backend\presentation\scenes'))
        self.assertEqual(Path(layout['agent_output_archive']).parent, Path(r'D:\StrattenOak'))
        self.assertEqual(Path(layout['backup_archive']).parent, Path(r'D:\StrattenOak'))
        self.assertEqual(layout['volumes']['source'], layout['volumes']['archive'])
        self.assertIs(layout['vm_setup_enabled'], False)
        self.assertIs(layout['runtime_enabled'], False)
        self.assertEqual(layout['volumes']['source']['filesystem'], 'exFAT')

    def test_scene_copy_preserves_original_hash_and_is_not_activated(self):
        scene = ROOT / 'presentation/scenes/Agent_Ant_Farm_v2.blend'
        expected = 'fe6d922c2dc21425e2fcaa8b6744668a1b2622915779270106b67bf031b94d24'
        self.assertEqual(hashlib.sha256(scene.read_bytes()).hexdigest(), expected)
        result = status()
        self.assertEqual(result['target'], r'D:\StrattenOak\backend')
        self.assertEqual(result['archive_target'], r'D:\StrattenOak')
        self.assertFalse(result['deployment_enabled'])
        self.assertFalse(result['scene_enabled'])
        self.assertFalse(result['live_enabled'])
        self.assertEqual(sum(c[0] for c in ROLE_TOKEN_CAPS.values()), 100000)
        self.assertEqual(sum(c[1] for c in ROLE_TOKEN_CAPS.values()), 17000)
