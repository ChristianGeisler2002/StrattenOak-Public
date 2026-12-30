import ast
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from stratten_oak.office_viewer import viewer_arguments,ORIGINAL_SCENE_SHA256,ExistingOffice
from stratten_oak.local_model import LocalModelDenied
from stratten_oak.scene import projection,validate

ROOT=Path(__file__).resolve().parent.parent


class ExistingOfficeTests(unittest.TestCase):
    def test_launcher_uses_exact_original_scene_with_autoexec_disabled(self):
        command=viewer_arguments(ROOT,r'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe')
        self.assertIn('--disable-autoexec',command);self.assertIn('--factory-startup',command)
        self.assertIn(str(ROOT/'presentation/scenes/Agent_Ant_Farm_v2.blend'),command)
        self.assertEqual(command[-1],str(ROOT/'blender/office_bridge.py'))
        self.assertNotIn('--background',command)

    def test_modified_scene_is_not_silently_opened_or_replaced(self):
        with tempfile.TemporaryDirectory() as scratch:
            root=Path(scratch);(root/'presentation/scenes').mkdir(parents=True)
            scene=root/'presentation/scenes/Agent_Ant_Farm_v2.blend';scene.write_bytes(b'synthetic changed file')
            with self.assertRaisesRegex(LocalModelDenied,'SCENE_CHANGED'):viewer_arguments(root,'blender.exe')
            self.assertEqual(scene.read_bytes(),b'synthetic changed file')

    def test_existing_mascots_cameras_and_original_viewer_are_bound_without_new_geometry(self):
        binding=json.loads((ROOT/'config/office_scene.json').read_text())
        self.assertEqual(binding['scene_sha256'],ORIGINAL_SCENE_SHA256)
        self.assertFalse(binding['new_environment_created']);self.assertEqual(binding['geometry_or_materials_created'],0)
        self.assertEqual(binding['mascot_roots']['A1'],'AGENT_A1_Default')
        self.assertEqual(binding['leisure_cameras']['arcade'],'CAM_ARCADE')
        viewer=ROOT/'blender/original/FARM_VIEWER.py'
        self.assertEqual(hashlib.sha256(viewer.read_bytes()).hexdigest(),binding['reviewed_viewer_sha256'])

    def test_original_media_and_overview_are_included_and_hashed(self):
        provenance=json.loads((ROOT/'reports/office-assets-provenance.json').read_text())
        self.assertGreaterEqual(len(provenance['assets']),48)
        for row in provenance['assets']:
            self.assertEqual(hashlib.sha256((ROOT/row['path']).read_bytes()).hexdigest(),row['sha256'])
        self.assertFalse(provenance['embedded_script_executed'])

    def test_bridge_uses_timers_no_threads_network_or_geometry_creation(self):
        tree=ast.parse((ROOT/'blender/office_bridge.py').read_text())
        imports=[]
        for node in ast.walk(tree):
            if isinstance(node,ast.Import):imports.extend(a.name for a in node.names)
            elif isinstance(node,ast.ImportFrom):imports.append(node.module or '')
        self.assertFalse(any(name.startswith(('threading','socket','http','subprocess','requests')) for name in imports))
        code=(ROOT/'blender/office_bridge.py').read_text()
        self.assertIn('bpy.app.timers.register',code)
        self.assertNotIn('primitive_',code);self.assertNotIn('save_as_mainfile',code)

    def test_local_development_snapshot_is_strict_and_cannot_be_an_external_mode(self):
        snap=projection({},seq=1,mode='LOCAL_DEV');validate(snap)
        with self.assertRaises(ValueError):projection({},seq=1,mode='LIVE_EXTERNAL')

    def test_existing_viewer_health_gate_blocks_before_any_blender_process(self):
        dev=type('FixtureDevelopment',(),{'health_reasons':lambda self:(['SYSTEM_DISK_BELOW_15_GIB'],{})})()
        office=ExistingOffice(dev)
        with self.assertRaises(LocalModelDenied):office.open()
        self.assertIsNone(office.process)
