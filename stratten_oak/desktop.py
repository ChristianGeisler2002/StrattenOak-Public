"""Native desktop status app. Model output never becomes commands or permissions."""
from datetime import datetime,timezone
import json
from pathlib import Path
import queue
import threading
import math
import uuid
import hashlib
import os
import sqlite3
import tkinter as tk
from tkinter import messagebox

from . import __version__
from .ledger import ROLE_TOKEN_CAPS
from .local_model import LocalDevelopment,LocalModelDenied,MODEL
from .roles import demo_contexts,run_role
from .windows_job import JobResources,ResourceDenied
from .office_viewer import ExistingOffice
from .scene import projection
from .interactive_farm import FarmView
from .office_reports import OfficeReports
from .backend_status import RuntimeStatus
from .credential_store import CredentialStore,CredentialError
from .foundation import initialize_foundation

ROOT=Path(__file__).resolve().parent.parent
NAMES={'A1':'Career Hunter','A2':'Funding Scout','A3':'Opportunity Radar','A4':'Supervisor'}
COLORS={'A1':'#5aa7ff','A2':'#57d3a1','A3':'#ff9565','A4':'#b29bff'}
BG='#10141f';PANEL='#1a2130';FG='#edf2fc';MUTED='#a5b2c9'
HEALTH_LABELS={'SYSTEM_DISK_BELOW_15_GIB':'Windows drive needs more free space',
 'HOST_MEMORY_BELOW_2_GIB':'Not enough available memory','ARCHIVE_VOLUME_CHANGED':'Expected D: drive is unavailable',
 'SOURCE_VOLUME_CHANGED':'Backend on D: is unavailable','BATTERY_PAUSE':'Battery saving pause',
 'ARCHIVE_SPACE_RESERVE':'D: needs more free space','ARCHIVE_USB_UNVERIFIED':'D: drive identity needs review'}


class Dashboard:
    def __init__(self,window,*,development=None,resources=None):
        self.window=window;self.events=queue.Queue();self.busy=False;self.closed=False
        self.resources=resources
        self.dev=development or LocalDevelopment(ROOT,resources=resources)
        self.office=ExistingOffice(self.dev)
        self.reports=OfficeReports(getattr(self.dev,'state',None),storage_guard=getattr(self.dev,'report_storage_ready',None))
        state=getattr(self.dev,'state',None)
        self.backend_status=RuntimeStatus(state,storage_guard=getattr(self.dev,'report_storage_ready',None)) if state is not None else None
        self.backend_synced=False
        self.current_kind=None;self.active_role=None
        self.scene_phases={role:'IDLE' for role in NAMES}
        self.epoch=uuid.uuid4().hex;self.sequence=0
        self.cards={};self.history=[];self.last_health=None;self.resource_status=''
        window.title('Stratten Oak — Agent Office')
        window.configure(bg=BG);window.geometry('1280x900');window.minsize(1080,790)
        try:window.iconbitmap(str(ROOT/'assets/stratten-oak.ico'))
        except tk.TclError:pass
        window.protocol('WM_DELETE_WINDOW',self.close)
        self._build()
        self.sync_backend()
        self.refresh()
        self.poll_id=window.after(150,self.poll)
        self.health_id=window.after(15000,self.periodic_health)
        self.snapshot_id=window.after(1000,self.publish_scene_status)
        window.bind('<FocusOut>',lambda event:self.farm.leave(),add='+')

    def label(self,parent,text,*,color=FG,size=12,bold=False):
        return tk.Label(parent,text=text,bg=parent['bg'],fg=color,font=('Segoe UI',size,'bold' if bold else 'normal'),anchor='w')

    def button(self,parent,text,command,*,accent=False):
        return tk.Button(parent,text=text,command=command,bg='#3c70d8' if accent else '#2a354b',fg=FG,
            activebackground='#41608a',activeforeground=FG,font=('Segoe UI',10,'bold'),relief='flat',bd=0,padx=16,pady=10,cursor='hand2')

    def _build(self):
        top=tk.Frame(self.window,bg=BG);top.pack(fill='x',padx=28,pady=(22,12))
        self.label(top,'STRATTEN OAK',size=23,bold=True).pack(side='left')
        self.label(top,'LOCAL DEVELOPMENT',color='#b7caff',size=10,bold=True).pack(side='right')
        self.label(self.window,'Your existing Agent Ant Farm  /  Local development controls',color=MUTED,size=12).pack(anchor='w',padx=29)
        toolbar=tk.Frame(self.window,bg=BG);toolbar.pack(fill='x',padx=28,pady=18)
        self.test_button=self.button(toolbar,'Test four roles with Ollama',lambda:self.work('probe'),accent=True);self.test_button.pack(side='left',padx=(0,8))
        self.button(toolbar,'Check offline workflows',lambda:self.work('fixture')).pack(side='left',padx=(0,8))
        self.button(toolbar,'Pause all',self.pause).pack(side='left')
        self.button(toolbar,'Open original Blender office',self.open_office).pack(side='left',padx=8)
        self.button(toolbar,'Setup',self.setup).pack(side='right')
        self.health_text=tk.StringVar(value='Checking laptop health…')
        banner=tk.Frame(self.window,bg='#292335');banner.pack(fill='x',padx=28,pady=(0,16))
        tk.Label(banner,textvariable=self.health_text,bg='#292335',fg='#ffd7a3',font=('Segoe UI',10),anchor='w',justify='left',padx=13,pady=11).pack(fill='x')
        body=tk.Frame(self.window,bg=BG);body.pack(fill='both',padx=28)
        artwork=tk.Frame(body,bg=PANEL);artwork.pack(side='left',fill='both',expand=True,padx=(0,14))
        self.label(artwork,'YOUR ORIGINAL BLENDER ENVIRONMENT',color=MUTED,size=10,bold=True).pack(padx=12,pady=(10,4))
        preview=ROOT/'presentation/previews/Agent_Farm_v2_Overview.png'
        if preview.is_file():
            self.farm=FarmView(artwork,preview,self.reports.text)
            self.farm.pack(fill='both',expand=True)
        else:self.label(artwork,'Original scene preview unavailable',color=MUTED).pack(padx=20,pady=30)
        self.label(artwork,'Your original farm • hover an office for reports • greetings use no AI calls',color=MUTED,size=9).pack(padx=12,pady=(0,10))
        grid=tk.Frame(body,bg=BG);grid.pack(side='right',fill='y')
        for index,role in enumerate(NAMES):
            grid.grid_columnconfigure(0,weight=1)
            card=tk.Frame(grid,bg=PANEL,highlightthickness=1,highlightbackground='#2a354a')
            card.grid(row=index,column=0,sticky='nsew',padx=0,pady=4)
            heading=tk.Frame(card,bg=PANEL);heading.pack(fill='x',padx=16,pady=(14,5))
            self.label(heading,role,color=COLORS[role],size=12,bold=True).pack(side='left',padx=(0,10))
            self.label(heading,NAMES[role],size=15,bold=True).pack(side='left')
            tk.Button(heading,text='Visit room',command=lambda r=role:self.farm.focus_office(r),
                bg='#2a354b',fg=FG,relief='flat',font=('Segoe UI',9),padx=6).pack(side='right',padx=(8,0))
            phase=tk.StringVar(value='Waiting for a development test')
            tokens=tk.StringVar(value='')
            tk.Label(card,textvariable=phase,bg=PANEL,fg=MUTED,font=('Segoe UI',10),anchor='w').pack(fill='x',padx=16,pady=5)
            tk.Label(card,textvariable=tokens,bg=PANEL,fg=COLORS[role],font=('Segoe UI',10),anchor='w').pack(fill='x',padx=16,pady=(2,14))
            self.cards[role]={'phase':phase,'tokens':tokens}
        details=tk.Frame(self.window,bg=BG);details.pack(fill='both',expand=True,padx=28,pady=(16,8))
        self.label(details,'Recent activity',size=13,bold=True).pack(anchor='w',pady=(0,8))
        self.activity=tk.Listbox(details,bg=PANEL,fg=MUTED,selectbackground='#344566',relief='flat',bd=0,
            font=('Segoe UI',10),height=7,highlightthickness=0)
        self.activity.pack(fill='both',expand=True)
        self.connection_text=tk.StringVar(value='Backend, artwork, models, state and backups: D:')
        tk.Label(self.window,textvariable=self.connection_text,bg=BG,fg=MUTED,font=('Segoe UI',9),anchor='w').pack(anchor='w',padx=28,pady=(2,7))
        self.label(self.window,'Development data only. Production agents, submissions and Blender scene execution remain disabled.',color=MUTED,size=9).pack(anchor='w',padx=28,pady=(0,14))

    def record(self,message):
        # Every caller supplies a bounded template or locally validated enum.
        stamp=datetime.now().strftime('%H:%M:%S')
        self.activity.insert(0,f'{stamp}   {message}')
        if self.activity.size()>100:self.activity.delete(100,tk.END)
        self.history.append({'at':datetime.now(timezone.utc).isoformat(),'event':message})
        self.history=self.history[-100:]

    def refresh(self):
        try:
            reasons,observed=self.dev.health_reasons();self.last_health=(reasons,observed)
            free=observed.get('host_free_bytes',0)/1024**3
            available=observed.get('available_memory_bytes',0)/1024**3
            if reasons:self.health_text.set(f'Model tests paused  •  {HEALTH_LABELS.get(reasons[0],"Health check needs review")}  •  C: {free:.1f} / 15 GiB free  •  available RAM {available:.1f} GiB')
            else:self.health_text.set(f'Health preflight ready  •  C: {free:.1f} GiB free  •  available RAM {available:.1f} GiB  •  model {MODEL}')
        except Exception:self.health_text.set('Model tests paused  •  HEALTH_TELEMETRY_UNAVAILABLE')
        try:usage=self.dev.usage()
        except Exception:usage=None
        for role,(input_cap,output_cap) in ROLE_TOKEN_CAPS.items():
            row=usage['roles'][role] if usage else {}
            i=row.get('input_used',0)+row.get('input_reserved',0)
            o=row.get('output_used',0)+row.get('output_reserved',0)
            self.cards[role]['tokens'].set(f'Input {i:,} / {input_cap:,}    |    Output {o:,} / {output_cap:,}    ·    UTC day')

    def periodic_health(self):
        if self.closed:return
        self.refresh()
        model_active=bool(self.dev.process and self.dev.process.poll() is None)
        office_active=bool(self.office.process and self.office.process.poll() is None)
        if self.last_health and self.last_health[0] and (self.busy or model_active or office_active):
            self.pause();self.office.close()
        self.health_id=self.window.after(15000,self.periodic_health)

    def set_backend_phase(self,role,phase):
        self.scene_phases[role]=phase
        if self.backend_status is None:return
        try:self.backend_status.set_phase(role,phase)
        except (OSError,ValueError,sqlite3.DatabaseError):
            self.backend_synced=False
            self.connection_text.set('Backend on D: unavailable • waiting to reconnect')

    def sync_backend(self):
        if self.backend_status is None:return
        labels={'IDLE':'Ready • backend synced','WORKING':'Working • backend synced',
                'NEEDS_INPUT':'Needs review • backend synced','PAUSED':'Paused • backend synced'}
        try:
            phases=self.backend_status.snapshot()
            for role,phase in phases.items():
                if not self.backend_synced or self.scene_phases[role]!=phase:
                    self.cards[role]['phase'].set(labels[phase])
            self.scene_phases=phases
            self.backend_synced=True
            self.connection_text.set('Backend synced on D: • artwork, models, state and backups: D: • Telegram: not connected')
        except (OSError,ValueError,sqlite3.DatabaseError):
            self.backend_synced=False
            self.scene_phases={role:'PAUSED' for role in NAMES}
            for card in self.cards.values():card['phase'].set('Backend on D: unavailable')
            self.connection_text.set('Backend on D: unavailable • waiting to reconnect')

    def publish_scene_status(self):
        if self.closed:return
        if self.busy and self.active_role and self.scene_phases[self.active_role]=='WORKING':
            self.set_backend_phase(self.active_role,'WORKING')
        self.sync_backend()
        self.sequence+=1
        try:
            guard=getattr(self.dev,'source_export_ready',None)
            if guard and not guard():raise OSError('Source USB unavailable')
            snapshot=projection({r:{'display_phase':p} for r,p in self.scene_phases.items()},
                seq=self.sequence,epoch=self.epoch,mode='LOCAL_DEV')
            export=ROOT/'presentation/export'
            target=export/'scene_snapshot.json';temporary=export/'scene_snapshot.next.json'
            temporary.write_text(json.dumps(snapshot,allow_nan=False),encoding='utf-8')
            temporary.replace(target)
            social={'schema_version':1,'epoch':self.epoch,'seq':self.sequence,
                'at':datetime.now(timezone.utc).isoformat(),'source':'APP_POINTER_ONLY',
                'visitors_present':self.farm.presence.inside,'hover_role':self.farm.presence.hover,
                'excitement':self.farm.presence.levels()}
            social_temporary=export/'social_snapshot.next.json'
            social_temporary.write_text(json.dumps(social,allow_nan=False),encoding='utf-8')
            social_temporary.replace(export/'social_snapshot.json')
            if self.sequence==1 or self.sequence%15==0:
                reports={'schema_version':1,'at':datetime.now(timezone.utc).isoformat(),'roles':{}}
                for role in NAMES:
                    summary=self.reports.summary(role)
                    reports['roles'][role]={key:summary[key] for key in ('daily','weekly','day_label','week_label','production_connected')}
                report_next=export/'office_reports.next.json'
                report_next.write_text(json.dumps(reports,allow_nan=False),encoding='utf-8')
                report_next.replace(export/'office_reports.json')
        except (OSError,ValueError,sqlite3.DatabaseError):pass  # Never move a scene from an incomplete feed.
        self.snapshot_id=self.window.after(1000,self.publish_scene_status)

    def open_office(self):
        try:self.office.open();self.record('Opened the existing Blender office; original scene preserved')
        except LocalModelDenied as error:
            messagebox.showinfo('Original Blender office',
                'Your original office is ready to open when its health checks pass.\n\n'+str(error)+
                '\n\nNo replacement environment has been created.',parent=self.window)

    def work(self,kind):
        if self.busy:return
        self.dev.resume_local();self.busy=True;self.current_kind=kind
        self.record('Starting offline workflow checks' if kind=='fixture' else 'Preparing bounded local model tests')
        def run():
            try:
                if kind=='prepare':
                    result=self.dev.prepare_model();self.events.put(('prepared',result));return
                for role in NAMES:
                    if self.dev.cancelled.is_set():break
                    self.events.put(('phase',(role,'Checking offline workflow' if kind=='fixture' else 'Local model test in progress')))
                    if kind=='fixture':
                        result=run_role(role,demo_contexts()[role])
                        if result['external_actions'] or result['production_quota_credit']!=0:raise ValueError('FIXTURE_BOUNDARY_INVALID')
                        self.events.put(('result',(role,{'passed':True,'scope':'OFFLINE_WORKFLOW','decisions':len(result['decisions'])})))
                    else:self.events.put(('result',(role,self.dev.probe(role))))
            except Exception as error:
                code=str(error) if isinstance(error,LocalModelDenied) else 'DEVELOPMENT_CHECK_FAILED'
                self.events.put(('error',code))
            finally:self.events.put(('done',None))
        threading.Thread(target=run,daemon=True,name='StrattenOakBoundedDevelopment').start()

    def poll(self):
        if self.closed:return
        while True:
            try:kind,value=self.events.get_nowait()
            except queue.Empty:break
            if kind=='phase':
                self.cards[value[0]]['phase'].set(value[1]);self.set_backend_phase(value[0],'WORKING');self.active_role=value[0]
            elif kind=='result':
                role,result=value
                label='Development check passed' if result['passed'] else 'Model result needs review'
                self.cards[role]['phase'].set(label)
                self.set_backend_phase(role,'IDLE' if result['passed'] else 'NEEDS_INPUT')
                kind='offline_check' if result.get('scope')=='OFFLINE_WORKFLOW' else ('local_model_pass' if result['passed'] else 'local_model_review')
                try:self.reports.record(role,kind)
                except (OSError,ValueError,sqlite3.DatabaseError):pass
                self.record(f'{NAMES[role]} — {label}')
            elif kind=='prepared':self.record('Approved local development model is ready on D:')
            elif kind=='error':
                allowed={'SYSTEM_DISK_BELOW_15_GIB','HOST_MEMORY_BELOW_2_GIB','LOCAL_MODEL_NOT_PREPARED','PROJECT_RESOURCE_LIMITS_UNAVAILABLE',
                    'LOCAL_REQUEST_OR_UNKNOWN_PENDING','LOCAL_TESTS_PAUSED','ARCHIVE_VOLUME_CHANGED','SOURCE_VOLUME_CHANGED'}
                safe=value if value in allowed else 'LOCAL_TEST_BLOCKED_OR_REVIEW_REQUIRED'
                self.record('Local model check paused — '+safe)
                for card in self.cards.values():card['phase'].set('Paused; review setup and health')
                for role in NAMES:self.set_backend_phase(role,'PAUSED')
                if self.active_role and self.current_kind=='probe':
                    try:self.reports.record(self.active_role,'local_model_blocked')
                    except (OSError,ValueError,sqlite3.DatabaseError):pass
            elif kind=='done':self.busy=False;self.active_role=None;self.refresh()
        self.poll_id=self.window.after(150,self.poll)

    def pause(self):
        self.dev.stop()
        for card in self.cards.values():card['phase'].set('Paused by owner')
        for role in NAMES:self.set_backend_phase(role,'PAUSED')
        self.record('Local development paused; project model process stopped')

    def setup(self):
        dialog=tk.Toplevel(self.window);dialog.title('Stratten Oak setup');dialog.configure(bg=BG);dialog.geometry('690x490');dialog.transient(self.window)
        self.label(dialog,'Local development and connections',size=17,bold=True).pack(anchor='w',padx=22,pady=18)
        text=('Ollama model: '+MODEL+' (about398MB)\nModels, cache, profile and temp: D:\\StrattenOak\\ollama\n'
              'One project-owned local model process; two CPU cores maximum.\n'
              'System disk requires15GiB free. No cloud models or web tools.\n\n'
              'Store credentials with Manage API keys below.\n'
              'Keys are encrypted for this Windows account; Telegram is not active.\n'
              'Credential presence alone will not activate Telegram or actions.\n\n'
              'Backend and original office: D:\\StrattenOak\\backend.\n'
              'Its existing rooms, mascots, cameras and tube-tour controls are reused.')
        tk.Label(dialog,text=text,bg=BG,fg=MUTED,font=('Segoe UI',10),justify='left',anchor='w').pack(fill='x',padx=22)
        self.button(dialog,'Prepare approved local model on D:',lambda:(dialog.destroy(),self.work('prepare')),accent=True).pack(anchor='w',padx=22,pady=18)
        self.button(dialog,'Manage API keys',self.manage_credentials).pack(anchor='w',padx=22)

    def manage_credentials(self):
        config=getattr(self.dev,'config',None)
        if config is None:return
        dialog=tk.Toplevel(self.window);dialog.title('Stratten Oak API keys');dialog.configure(bg=BG)
        dialog.geometry('590x300');dialog.transient(self.window)
        self.label(dialog,'Encrypted API key storage',size=17,bold=True).pack(anchor='w',padx=22,pady=(18,8))
        self.label(dialog,'Keys stay encrypted on D: for this Windows account.',color=MUTED,size=10).pack(anchor='w',padx=22)
        self.label(dialog,'Saving a key does not activate a provider or spending.',color=MUTED,size=10).pack(anchor='w',padx=22,pady=(0,12))
        vault=CredentialStore(config.secrets_root)
        provider=tk.StringVar(value='openai');status=tk.StringVar()
        row=tk.Frame(dialog,bg=BG);row.pack(fill='x',padx=22)
        tk.OptionMenu(row,provider,'openai','anthropic','telegram').pack(side='left')
        tk.Label(row,textvariable=status,bg=BG,fg=MUTED,font=('Segoe UI',10)).pack(side='left',padx=12)
        entry=tk.Entry(dialog,show='*',font=('Segoe UI',11),width=52)
        entry.pack(fill='x',padx=22,pady=12)
        def state(*args):
            entry.delete(0,tk.END)
            try:
                if not self.dev.report_storage_ready():raise CredentialError('CREDENTIAL_STORAGE_UNAVAILABLE')
                status.set('Key configured' if vault.configured(provider.get()) else 'No key saved')
            except CredentialError:status.set('Credential store unavailable')
        def save():
            try:
                if not self.dev.report_storage_ready():raise CredentialError('CREDENTIAL_STORAGE_UNAVAILABLE')
                vault.set(provider.get(),entry.get());entry.delete(0,tk.END);status.set('Key saved securely')
            except (CredentialError,OSError):
                entry.delete(0,tk.END);status.set('Key could not be saved')
        provider.trace_add('write',state);state()
        actions=tk.Frame(dialog,bg=BG);actions.pack(fill='x',padx=22)
        self.button(actions,'Save key',save,accent=True).pack(side='left')
        self.button(actions,'Close',dialog.destroy).pack(side='right')

    def close(self):
        self.closed=True;self.dev.stop();self.office.close()
        if self.busy:
            for role,phase in self.scene_phases.copy().items():
                if phase=='WORKING':self.set_backend_phase(role,'PAUSED')
        self.farm.leave()
        try:
            guard=getattr(self.dev,'source_export_ready',None)
            if guard is None or guard():
                clear={'schema_version':1,'epoch':self.epoch,'seq':self.sequence+1,
                    'at':datetime.now(timezone.utc).isoformat(),'source':'APP_POINTER_ONLY',
                    'visitors_present':False,'hover_role':None,'excitement':{r:0.0 for r in NAMES}}
                (ROOT/'presentation/export/social_snapshot.json').write_text(json.dumps(clear),encoding='utf-8')
        except OSError:pass
        for identifier in (self.poll_id,self.health_id,self.snapshot_id):
            try:self.window.after_cancel(identifier)
            except tk.TclError:pass
        self.window.destroy()


def main():
    resources=JobResources();resource_error=None;resource_info={}
    try:resource_info=resources.attach_current()
    except ResourceDenied as error:resource_error=str(error)
    window=tk.Tk()
    app=Dashboard(window,resources=resources)
    if app.dev.report_storage_ready():
        initialize_foundation(app.dev.config)
    app.record('Original Blender office launcher ready — development mode')
    if resource_error:app.record('Model execution paused — resource enforcement unavailable')
    try:
        reasons,observed=app.dev.health_reasons()
        if 'ARCHIVE_VOLUME_CHANGED' not in reasons and 'ARCHIVE_USB_UNVERIFIED' not in reasons:
            output=Path(app.dev.layout['agent_output_archive'])
            report={'version':__version__,'pid':os.getpid(),'environment':'OWNER_ORIGINAL_BLENDER_OFFICE',
                'backend_root':str(ROOT),'runtime_root':str(app.dev.state),
                'desktop_backend_sync':'SHARED_RUNTIME_SQLITE','export_root':str(ROOT/'presentation/export'),
                'scene_sha256':hashlib.sha256((ROOT/'presentation/scenes/Agent_Ant_Farm_v2.blend').read_bytes()).hexdigest(),
                'preview':'presentation/previews/Agent_Farm_v2_Overview.png',
                'resource_attachment':resource_info,'resource_error':resource_error,
                'health_blocks':reasons,'host_free_bytes':observed.get('host_free_bytes'),
                'available_memory_bytes':observed.get('available_memory_bytes'),
                'model_inference_started':False,'blender_process_started':False,'telegram_enabled':False}
            with (output/('desktop-startup-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')+'.json')).open('x',encoding='utf-8') as file:
                json.dump(report,file,indent=2)
    except (OSError,ValueError):pass
    window.deiconify()
    window.mainloop()


if __name__=='__main__':main()
