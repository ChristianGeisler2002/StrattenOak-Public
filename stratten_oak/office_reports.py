"""Bounded per-role reports. Social effects and demo checks are not real work."""
from contextlib import closing
from datetime import datetime,time,timedelta,timezone
from pathlib import Path
import sqlite3

from .scheduler import new_york_zone
from .ledger import ROLE_TOKEN_CAPS

NAMES={'A1':'Career Hunter','A2':'Funding Scout','A3':'Opportunity Radar','A4':'Supervisor'}
KINDS={'offline_check','local_model_pass','local_model_review','local_model_blocked','pause'}


def periods(now=None):
    now=now or datetime.now(timezone.utc)
    if not isinstance(now,datetime) or now.tzinfo is None:raise ValueError('AWARE_REPORT_CLOCK_REQUIRED')
    zone=new_york_zone();local=now.astimezone(zone)
    day=local.date();monday=day-timedelta(days=day.weekday())
    def window(start,days):
        return (datetime.combine(start,time.min,zone).astimezone(timezone.utc),
                datetime.combine(start+timedelta(days=days),time.min,zone).astimezone(timezone.utc))
    return {'day':window(day,1),'week':window(monday,7),'day_label':day.isoformat(),
            'week_label':monday.isoformat(),'timezone':'America/New_York'}


class OfficeReports:
    def __init__(self,state_root=None,*,storage_guard=None):
        self.root=Path(state_root) if state_root else None
        self.storage_guard=storage_guard

    def record(self,role,kind,*,now=None):
        if type(role) is not str or role not in NAMES or type(kind) is not str or kind not in KINDS:raise ValueError('UNAPPROVED_REPORT_EVENT')
        if self.root is None:return
        if self.storage_guard and not self.storage_guard():raise ValueError('REPORT_VOLUME_UNAVAILABLE')
        now=now or datetime.now(timezone.utc)
        if now.tzinfo is None:raise ValueError('AWARE_REPORT_CLOCK_REQUIRED')
        self.root.mkdir(parents=True,exist_ok=True)
        with closing(sqlite3.connect(self.root/'ui-activity.sqlite3',timeout=2)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS activity(id INTEGER PRIMARY KEY, role TEXT NOT NULL, kind TEXT NOT NULL, at TEXT NOT NULL)')
            db.execute('INSERT INTO activity(role,kind,at) VALUES(?,?,?)',(role,kind,now.astimezone(timezone.utc).isoformat()))
            # Sanitized local development activity follows the90day audit ceiling.
            db.execute('DELETE FROM activity WHERE at<?',((now-timedelta(days=90)).astimezone(timezone.utc).isoformat(),))
            db.commit()

    def _window(self,role,start,end):
        result={kind:0 for kind in KINDS}|{'input_tokens':0,'output_tokens':0,'input_held':0,'output_held':0}
        if self.root is None:return result
        if self.storage_guard and not self.storage_guard():raise ValueError('REPORT_VOLUME_UNAVAILABLE')
        activity=self.root/'ui-activity.sqlite3'
        if activity.exists():
            with closing(sqlite3.connect(activity.as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
                db.execute('PRAGMA query_only=ON');db.execute('PRAGMA trusted_schema=OFF')
                rows=db.execute('SELECT kind,COUNT(*) FROM activity WHERE role=? AND at>=? AND at<? GROUP BY kind',
                    (role,start.isoformat(),end.isoformat())).fetchall()
                for kind,count in rows:
                    if kind in KINDS:result[kind]=count
        usage=self.root/'usage.sqlite3'
        if usage.exists():
            with closing(sqlite3.connect(usage.as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
                db.execute('PRAGMA query_only=ON');db.execute('PRAGMA trusted_schema=OFF')
                for row in db.execute('SELECT state,reserved_input,reserved_output,actual_input,actual_output FROM usage_reservations WHERE role_id=? AND created_utc>=? AND created_utc<?',
                                     (role,start.isoformat(),end.isoformat())):
                    state,ri,ro,ai,ao=row
                    if state=='settled':result['input_tokens']+=ai;result['output_tokens']+=ao
                    else:result['input_held']+=max(ri,ai or 0);result['output_held']+=max(ro,ao or 0)
        return result

    def summary(self,role,*,now=None):
        if type(role) is not str or role not in NAMES:raise ValueError('UNKNOWN_ROLE')
        window=periods(now)
        return {'role_id':role,'name':NAMES[role],**window,
            'daily':self._window(role,*window['day']),'weekly':self._window(role,*window['week']),
            'production_connected':False,'caps_utc':ROLE_TOKEN_CAPS[role]}

    def text(self,role,*,now=None):
        try:
            report=self.summary(role,now=now)
        except (OSError,ValueError,sqlite3.DatabaseError):return f'{NAMES.get(role,"Office")}\nReports temporarily unavailable'
        lines=[f'{role} · {report["name"]}',f'Today · {report["day_label"]}']
        def section(row):
            return [f'  Offline checks: {row["offline_check"]}',
                f'  Local model tests: {row["local_model_pass"]} passed / {row["local_model_review"]} review',
                f'  Input / output: {row["input_tokens"]:,} / {row["output_tokens"]:,}',
                f'  Tokens held: {row["input_held"]:,} / {row["output_held"]:,}',
                f'  Health / setup blocks: {row["local_model_blocked"]}']
        lines+=section(report['daily'])+[f'This week · since {report["week_label"]}']+section(report['weekly'])
        lines+=['Reports: New York day / Mon–Sun week','Daily token caps still reset at UTC midnight.',
                'Real jobs / leads / submissions: not connected.','Greetings never count as work or model calls.']
        return '\n'.join(lines)
