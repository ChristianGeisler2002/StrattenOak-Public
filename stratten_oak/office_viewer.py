"""Launch only the owner's existing Blender office, never create a scene."""
import hashlib
import json
import os
from pathlib import Path
import subprocess

from .local_model import LocalModelDenied

ORIGINAL_SCENE_SHA256='fe6d922c2dc21425e2fcaa8b6744668a1b2622915779270106b67bf031b94d24'


def viewer_arguments(root,executable):
    root=Path(root)
    scene=root/'presentation/scenes/Agent_Ant_Farm_v2.blend'
    if hashlib.sha256(scene.read_bytes()).hexdigest()!=ORIGINAL_SCENE_SHA256:
        raise LocalModelDenied('ORIGINAL_SCENE_CHANGED_REVIEW_REQUIRED')
    return [str(executable),'--factory-startup','--disable-autoexec','--threads','2',
            str(scene),'--python',str(root/'blender/office_bridge.py')]


class ExistingOffice:
    def __init__(self,development):
        self.dev=development;self.process=None;self.child_handle=None

    def open(self):
        reasons,observed=self.dev.health_reasons()
        if reasons:raise LocalModelDenied(reasons[0])
        if observed.get('available_memory_bytes',0)<4*1024**3:
            raise LocalModelDenied('BLENDER_REQUIRES_4_GIB_AVAILABLE')
        if not self.dev.resources or self.dev.resources.attached is not True:
            raise LocalModelDenied('PROJECT_RESOURCE_LIMITS_UNAVAILABLE')
        if self.process and self.process.poll() is None:return
        settings=json.loads((self.dev.root/'config/local_development.json').read_text())
        executable=Path(settings['blender_executable'])
        if not executable.is_file():raise LocalModelDenied('BLENDER_NOT_INSTALLED_AT_REVIEWED_PATH')
        # The launcher already lives inside the CPU/memory Job Object; children
        # inherit it. A nested child Job makes close/stop affect this viewer only.
        base=Path(settings['viewer_data_root'])
        for name in ('profile','config','scripts','data','local-appdata','temp'):(base/name).mkdir(parents=True,exist_ok=True)
        env={key:os.environ[key] for key in ('SystemRoot','WINDIR','COMSPEC') if key in os.environ}
        env.update(PATH=str(executable.parent)+os.pathsep+os.path.join(env.get('SystemRoot',r'C:\Windows'),'System32'),
            USERPROFILE=str(base/'profile'),APPDATA=str(base/'profile'),LOCALAPPDATA=str(base/'local-appdata'),
            TEMP=str(base/'temp'),TMP=str(base/'temp'),BLENDER_USER_CONFIG=str(base/'config'),
            BLENDER_USER_SCRIPTS=str(base/'scripts'),BLENDER_USER_DATAFILES=str(base/'data'))
        self.process=subprocess.Popen(viewer_arguments(self.dev.root,executable),cwd=self.dev.root,env=env,
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW)
        try:self.child_handle=self.dev.resources.child_job(self.process._handle,memory_limit=2*1024**3)
        except BaseException:self.process.terminate();raise

    def close(self):
        if self.child_handle:self.dev.resources.stop_child(self.child_handle);self.child_handle=None
        if self.process and self.process.poll() is None:self.process.terminate()
