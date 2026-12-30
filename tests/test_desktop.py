import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
import tempfile

from stratten_oak.desktop import Dashboard
from stratten_oak.backend_status import RuntimeStatus


class FixtureDevelopment:
    def __init__(self):self.cancelled=threading.Event();self.process=None
    def health_reasons(self):return [],{'host_free_bytes':20*1024**3,'available_memory_bytes':4*1024**3}
    def usage(self):return None
    def resume_local(self):self.cancelled.clear()
    def stop(self):self.cancelled.set()


class DesktopTests(unittest.TestCase):
    def test_desktop_and_backend_share_authoritative_runtime_status(self):
        with tempfile.TemporaryDirectory() as scratch:
            dev=FixtureDevelopment();dev.state=Path(scratch);dev.ready=True
            dev.report_storage_ready=lambda:dev.ready
            root=tk.Tk();root.withdraw()
            app=Dashboard(root,development=dev)
            backend=RuntimeStatus(dev.state)
            try:
                backend.set_phase('A2','WORKING');app.sync_backend()
                self.assertEqual(app.scene_phases['A2'],'WORKING')
                self.assertIn('Working',app.cards['A2']['phase'].get())
                app.set_backend_phase('A2','PAUSED')
                self.assertEqual(backend.snapshot()['A2'],'PAUSED')
                dev.ready=False;app.sync_backend()
                self.assertFalse(app.backend_synced)
                self.assertIn('unavailable',app.connection_text.get())
                dev.ready=True;app.sync_backend()
                self.assertTrue(app.backend_synced)
                self.assertEqual(app.scene_phases['A2'],'PAUSED')
            finally:app.close()

    def test_window_four_cards_and_bounded_offline_workflow_events(self):
        scratch=tempfile.TemporaryDirectory();self.addCleanup(scratch.cleanup)
        dev=FixtureDevelopment();dev.state=Path(scratch.name)
        dev.report_storage_ready=lambda:True
        root=tk.Tk();root.withdraw()
        app=Dashboard(root,development=dev)
        try:
            self.assertEqual(set(app.cards),{'A1','A2','A3','A4'})
            self.assertIn('15',app.health_text.get()) if 'paused' in app.health_text.get() else self.assertIn('ready',app.health_text.get())
            app.work('fixture')
            until=time.monotonic()+5
            while app.busy and time.monotonic()<until:
                root.update();time.sleep(.02)
            self.assertFalse(app.busy)
            self.assertTrue(all(card['phase'].get()=='Development check passed' for card in app.cards.values()))
            self.assertEqual(sum('Development check passed' in line['event'] for line in app.history),4)
            self.assertEqual(set(RuntimeStatus(dev.state).snapshot().values()),{'IDLE'})
            for i in range(110):app.record('Synthetic bounded event')
            self.assertEqual(app.activity.size(),100);self.assertEqual(len(app.history),100)
            app.pause()
            self.assertTrue(all(card['phase'].get()=='Paused by owner' for card in app.cards.values()))
            self.assertEqual(set(RuntimeStatus(dev.state).snapshot().values()),{'PAUSED'})
        finally:app.close()
