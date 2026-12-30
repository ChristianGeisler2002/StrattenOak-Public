from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import tkinter as tk
import unittest

from stratten_oak.interactive_farm import OFFICES,Presence,FarmView,office_at
from stratten_oak.office_reports import OfficeReports,periods
from stratten_oak.ledger import UsageLedger
from stratten_oak.social import validate_presence

ROOT=Path(__file__).resolve().parent.parent


class FarmLogicTests(unittest.TestCase):
    def test_original_office_regions_are_distinct_and_no_room_is_invented(self):
        for role,(x0,y0,x1,y1) in OFFICES.items():self.assertEqual(office_at((x0+x1)/2,(y0+y1)/2),role)
        self.assertIsNone(office_at(.1,.1));self.assertIsNone(office_at(float('nan'),.3))

    def test_local_pointer_greeting_is_per_mascot_and_fades_after_departure(self):
        presence=Presence();self.assertEqual(sum(presence.levels(now=0).values()),0)
        presence.update(True,'A3',now=1)
        self.assertEqual(presence.levels(now=2)['A3'],1)
        self.assertLess(presence.levels(now=2)['A1'],1)
        presence.update(False,now=10)
        self.assertGreater(presence.levels(now=11)['A3'],0)
        self.assertEqual(sum(presence.levels(now=13).values()),0)

    def test_presence_cannot_carry_actions_credentials_or_production_state(self):
        now=datetime(2026,10,26,12,tzinfo=timezone.utc)
        payload={'schema_version':1,'epoch':'a'*32,'seq':1,'at':now.isoformat(),'source':'APP_POINTER_ONLY',
                 'visitors_present':True,'hover_role':'A1','excitement':{r:.5 for r in OFFICES}}
        validate_presence(payload,now=now)
        for change in ({'source':'CAMERA'},{'hover_role':'A9'},{'action':'submit'},
                       {'visitors_present':False},{'excitement':{r:float('nan') for r in OFFICES}}):
            with self.subTest(change=change),self.assertRaises(ValueError):validate_presence(payload|change,now=now)
        with self.assertRaises(ValueError):validate_presence(payload,now=now+timedelta(seconds=6))


class OfficeReportTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.book=OfficeReports(self.root)
        self.now=datetime(2026,10,28,16,tzinfo=timezone.utc)

    def test_daily_weekly_role_reports_distinguish_real_token_usage_and_demo_checks(self):
        self.book.record('A1','offline_check',now=self.now-timedelta(days=1))
        self.book.record('A1','offline_check',now=self.now)
        self.book.record('A2','local_model_pass',now=self.now)
        ledger=UsageLedger(self.root/'usage.sqlite3')
        ident=ledger.reserve('A1',100,50,now=self.now);ledger.settle(ident,80,20,now=self.now)
        held=ledger.reserve('A1',100,50,now=self.now);ledger.mark_unknown(held)
        report=self.book.summary('A1',now=self.now)
        self.assertEqual(report['daily']['offline_check'],1);self.assertEqual(report['weekly']['offline_check'],2)
        self.assertEqual(report['daily']['local_model_pass'],0)
        self.assertEqual(report['daily']['input_tokens'],80);self.assertEqual(report['daily']['input_held'],100)
        self.assertFalse(report['production_connected'])
        text=self.book.text('A1',now=self.now)
        self.assertIn('Today',text);self.assertIn('This week',text);self.assertIn('not connected',text)

    def test_new_york_report_boundaries_handle_25_hour_dst_day(self):
        report=periods(datetime(2026,11,1,18,tzinfo=timezone.utc))
        self.assertEqual((report['day'][1]-report['day'][0]).total_seconds(),25*3600)
        self.assertEqual(report['week_label'],'2026-10-26')

    def test_social_activity_never_changes_work_events_or_ledger(self):
        presence=Presence()
        for second in range(20):presence.update(True,'A1',now=second);presence.levels(now=second)
        self.assertFalse((self.root/'usage.sqlite3').exists())
        self.assertEqual(self.book.summary('A1',now=self.now)['daily']['offline_check'],0)
        with self.assertRaises(ValueError):self.book.record('A1','verified_submission',now=self.now)

    def test_missing_or_corrupted_storage_does_not_claim_successful_work(self):
        blocked=OfficeReports(self.root,storage_guard=lambda:False)
        self.assertIn('unavailable',blocked.text('A1',now=self.now))
        (self.root/'ui-activity.sqlite3').write_bytes(b'not a database')
        self.assertIn('unavailable',self.book.text('A1',now=self.now))


class FarmWidgetTests(unittest.TestCase):
    def test_zoom_pan_room_focus_hover_and_report_use_the_original_art(self):
        root=tk.Tk();root.geometry('850x650')
        view=FarmView(root,ROOT/'presentation/previews/Agent_Farm_v2_Overview.png',lambda role:role+' daily and weekly report')
        view.pack(fill='both',expand=True)
        try:
            root.update();view.fit()
            self.assertGreater(view.canvas.winfo_width(),600)
            original_point=view.point(100,120)
            view.zoom(1,100,120)
            self.assertAlmostEqual(view.point(100,120)[0],original_point[0])
            self.assertAlmostEqual(view.point(100,120)[1],original_point[1])
            view.focus_office('A2')
            self.assertEqual(office_at(*view.point(view.canvas.winfo_width()/2,view.canvas.winfo_height()/2)),'A2')
            point=view.screen_point(.597,.34)
            view.motion(SimpleNamespace(x=point[0],y=point[1],x_root=100,y_root=100))
            self.assertEqual(view.hover_role,'A2')
            view.hide_tooltip();view.show_report('A2',100,100)
            self.assertIsNotNone(view.tooltip);view.tooltip.withdraw()
            old_offset=list(view.offset)
            view.press(SimpleNamespace(x=10,y=10));view.pan(SimpleNamespace(x=40,y=60))
            self.assertEqual(view.offset,[old_offset[0]+30,old_offset[1]+50])
            view.leave();self.assertIsNone(view.hover_role)
        finally:view.leave();root.destroy()

    def test_single_original_image_covers_viewport_without_distortion_or_backing_layer(self):
        root=tk.Tk();root.geometry('980x740')
        view=FarmView(root,ROOT/'presentation/previews/Agent_Farm_v2_Overview.png',lambda role:role)
        view.pack(fill='both',expand=True)
        def check_image():
            width,height=view.canvas.winfo_width(),view.canvas.winfo_height()
            images=[item for item in view.canvas.find_all() if view.canvas.type(item)=='image']
            self.assertEqual(len(images),1)
            self.assertFalse(view.canvas.find_withtag('brick-wall'))
            self.assertEqual((view.scaled.width(),view.scaled.height()),(width,height))
            # One uniform source transform applies to bricks and rooms alike.
            for x,y in ((0,0),(width-1,0),(0,height-1),(width-1,height-1),(width//2,height//2)):
                u,v=view.point(x,y)
                self.assertTrue(0<=u<=1 and 0<=v<=1)
                sx=max(0,min(view.base.width()-1,int((x-view.offset[0])/view.scale)))
                sy=max(0,min(view.base.height()-1,int((y-view.offset[1])/view.scale)))
                self.assertEqual(view.scaled.get(x,y),view.base.get(sx,sy))
        try:
            for geometry in ('980x740','1500x650','600x900'):
                root.geometry(geometry);root.update();view.fit();check_image()
                self.assertGreater(view.canvas.winfo_width(),500)
                minimum=view.scale;view.zoom(-1)
                self.assertEqual(view.scale,minimum)
                view.zoom(1);check_image()
                for delta in (100000,-100000):
                    view.press(SimpleNamespace(x=0,y=0))
                    view.pan(SimpleNamespace(x=delta,y=delta));check_image()
                view.focus_office('A2');check_image()
        finally:view.leave();root.destroy()
