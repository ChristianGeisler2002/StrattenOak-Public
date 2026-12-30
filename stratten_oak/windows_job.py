"""Project-owned Windows process limits; never controls the user's Ollama app."""
import ctypes
from ctypes import wintypes as W
import os


class ResourceDenied(ValueError):
    pass


class Basic(ctypes.Structure):
    _fields_=[('process_time',ctypes.c_longlong),('job_time',ctypes.c_longlong),
        ('flags',W.DWORD),('min_ws',ctypes.c_size_t),('max_ws',ctypes.c_size_t),
        ('active',W.DWORD),('affinity',ctypes.c_size_t),('priority',W.DWORD),('scheduling',W.DWORD)]


class IO(ctypes.Structure):
    _fields_=[(name,ctypes.c_ulonglong) for name in ('read_ops','write_ops','other_ops','read_bytes','write_bytes','other_bytes')]


class Extended(ctypes.Structure):
    _fields_=[('basic',Basic),('io',IO),('process_memory',ctypes.c_size_t),('job_memory',ctypes.c_size_t),
              ('peak_process_memory',ctypes.c_size_t),('peak_job_memory',ctypes.c_size_t)]


class CPU(ctypes.Structure):
    _fields_=[('flags',W.DWORD),('rate',W.DWORD)]


class JobResources:
    def __init__(self):
        self.handle=None
        self.kernel=None
        self.attached=False

    def attach_current(self):
        if os.name!='nt':raise ResourceDenied('WINDOWS_JOB_UNAVAILABLE')
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,W.LPCWSTR]
        kernel.CreateJobObjectW.restype=W.HANDLE
        kernel.SetInformationJobObject.argtypes=[W.HANDLE,ctypes.c_int,ctypes.c_void_p,W.DWORD]
        kernel.AssignProcessToJobObject.argtypes=[W.HANDLE,W.HANDLE]
        kernel.GetCurrentProcess.restype=W.HANDLE
        kernel.CloseHandle.argtypes=[W.HANDLE]
        kernel.TerminateJobObject.argtypes=[W.HANDLE,W.UINT]
        handle=kernel.CreateJobObjectW(None,None)
        if not handle:raise ResourceDenied('JOB_CREATE_FAILED')
        limits=Extended()
        limits.basic.flags=0x2000|0x200|0x10|0x8
        limits.basic.affinity=3 if (os.cpu_count() or 1)>=2 else 1
        limits.basic.active=8
        limits.job_memory=4*1024**3
        rate=CPU(1|4,max(1,min(2500,20000//max(1,os.cpu_count() or 1))))
        try:
            if not kernel.SetInformationJobObject(handle,9,ctypes.byref(limits),ctypes.sizeof(limits)):
                raise ResourceDenied('JOB_MEMORY_AFFINITY_LIMIT_FAILED')
            if not kernel.SetInformationJobObject(handle,15,ctypes.byref(rate),ctypes.sizeof(rate)):
                raise ResourceDenied('JOB_CPU_LIMIT_FAILED')
            if not kernel.AssignProcessToJobObject(handle,kernel.GetCurrentProcess()):
                raise ResourceDenied('JOB_ASSIGN_FAILED')
        except BaseException:
            kernel.CloseHandle(handle)
            raise
        self.kernel,self.handle,self.attached=kernel,handle,True
        return {'attached':True,'memory_bytes':limits.job_memory,'affinity_mask':limits.basic.affinity,
                'cpu_rate_percent_of_host':rate.rate/100,'maximum_processes':8,
                'scope':'THIS_APP_AND_INHERITED_CHILDREN_ONLY'}

    def child_job(self, process_handle, *, memory_limit=None):
        if not self.attached:raise ResourceDenied('PROJECT_RESOURCE_LIMITS_REQUIRED')
        handle=self.kernel.CreateJobObjectW(None,None)
        if not handle:raise ResourceDenied('CHILD_JOB_CREATE_FAILED')
        limits=Extended();limits.basic.flags=0x2000
        if memory_limit is not None:
            limits.basic.flags|=0x200;limits.job_memory=memory_limit
        if (not self.kernel.SetInformationJobObject(handle,9,ctypes.byref(limits),ctypes.sizeof(limits))
                or not self.kernel.AssignProcessToJobObject(handle,W.HANDLE(int(process_handle)))):
            self.kernel.CloseHandle(handle)
            raise ResourceDenied('CHILD_JOB_ASSIGN_FAILED')
        return handle

    def stop_child(self, handle):
        if handle:
            self.kernel.TerminateJobObject(handle,1)
            self.kernel.CloseHandle(handle)

    # The outer handle intentionally lives until process exit. Its kill-on-close
    # protects project children if this UI crashes. Do not close it mid-session.
