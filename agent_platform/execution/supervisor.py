"""Detached per-attempt supervisor with a bounded aggregate stdout/stderr pump."""
from __future__ import annotations
import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import tempfile
import time
from pathlib import Path
from .runner import verify_dependencies

_TRUNCATION=b"\n[runner output truncated at configured byte limit]\n"

def supervise(bundle:Path,manifest_sha256:str,execution_id:str,*,max_output_bytes:int|None=None,timeout_seconds:int|None=None,python_executable:str|None=None)->int:
    bundle=bundle.resolve();manifest=verify_dependencies(bundle,manifest_sha256)
    limit=min(int(manifest["resource_limits"]["max_output_bytes"]),int(max_output_bytes)) if max_output_bytes is not None else int(manifest["resource_limits"]["max_output_bytes"])
    timeout=min(int(manifest["resource_limits"]["timeout_seconds"]),int(timeout_seconds)) if timeout_seconds is not None else int(manifest["resource_limits"]["timeout_seconds"])
    if limit<1 or timeout<1:raise ValueError("Supervisor resource limits must be positive")
    content_limit=max(0,limit-len(_TRUNCATION));written=0;marked=False
    log_path=bundle/"output"/"runner.log";log_path.parent.mkdir(parents=True,exist_ok=True)
    args=[python_executable or sys.executable,"-m","agent_platform.execution.runner","--bundle",str(bundle),"--manifest-sha256",manifest_sha256,"--execution-id",execution_id]
    popen_options={"cwd":bundle,"env":os.environ.copy(),"stdin":subprocess.DEVNULL,"stdout":subprocess.PIPE,"stderr":subprocess.STDOUT,"bufsize":0}
    direct_job=None
    if os.name=="nt":
        if os.environ.get("AILAB_LOCAL_JOB_NAME"):
            # LocalNotebookEnv already launched this supervisor suspended in
            # the exact attempt Job Object; children inherit that containment.
            popen_options["creationflags"]=getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0)
            child=subprocess.Popen(args,**popen_options)
        else:
            # Standalone/generated-notebook use owns a separate exact Job
            # Object. Start suspended so no workload child can escape before
            # assignment, then resume only after containment is established.
            direct_job="Local\\AILAB_SUPERVISOR_"+execution_id
            popen_options["creationflags"]=getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0)|getattr(subprocess,"CREATE_SUSPENDED",0x00000004)
            child=subprocess.Popen(args,**popen_options)
            try:
                _assign_suspended_to_job(child,direct_job)
                _resume_primary_thread(child)
                os.environ["AILAB_LOCAL_JOB_NAME"]=direct_job
            except BaseException:
                try:child.kill();child.wait(timeout=3)
                except (OSError,subprocess.SubprocessError):pass
                raise
    else:child=subprocess.Popen(args,**popen_options)
    started=time.monotonic();chunks=queue.Queue(maxsize=8);sentinel=object()
    def pump():
        try:
            while True:
                part=child.stdout.read(8192)
                if not part:break
                chunks.put(part)
        finally:chunks.put(sentinel)
    reader=threading.Thread(target=pump,name="bundle-output-pump",daemon=True);reader.start()
    timed_out=False;reader_done=False
    with log_path.open("ab",buffering=0) as log:
        while child.poll() is None or not reader_done:
            if not timed_out and time.monotonic()-started>timeout and (child.poll() is None or not reader_done):
                _write_timeout_receipt(bundle/"output"/"completion.json",execution_id,manifest_sha256,"Bundle process exceeded its recorded time limit")
                timed_out=_terminate_tree(child)
            try:chunk=chunks.get(timeout=0.1)
            except queue.Empty:
                continue
            if chunk is sentinel:
                reader_done=True
                continue
            remaining=max(0,content_limit-written)
            if remaining:
                payload=chunk[:remaining];log.write(payload);written+=len(payload)
            if len(chunk)>remaining and not marked:
                marker=_TRUNCATION[:max(0,limit-written)]
                if marker:log.write(marker);written+=len(marker)
                marked=True
    result=child.wait();reader.join(timeout=2)
    if direct_job:
        try:os.environ.pop("AILAB_LOCAL_JOB_NAME",None)
        except OSError:pass
    if result!=0:
        receipt=bundle/"output"/"completion.json"
        try:record=json.loads(receipt.read_text(encoding="utf-8"))
        except (OSError,ValueError):record={}
        if record.get("execution_id")!=execution_id or record.get("manifest_sha256")!=manifest_sha256 or record.get("outcome") not in {"FAILED","TIMED_OUT"}:
            _write_failure_receipt(receipt,execution_id,manifest_sha256,"Pinned runner exited with status "+str(result))
    if timed_out:return 124
    return result

def _terminate_tree(child):
    if os.name=="nt":
        # The Local adapter creates this uniquely named Job Object before the
        # suspended supervisor resumes. Terminating it also kills orphaned
        # descendants after the runner leader has exited. The timeout receipt
        # is written before this call because it terminates this supervisor.
        name=os.environ.get("AILAB_LOCAL_JOB_NAME")
        if not name:return False
        import ctypes
        from ctypes import wintypes
        kernel=ctypes.WinDLL("kernel32",use_last_error=True)
        kernel.OpenJobObjectW.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.LPCWSTR];kernel.OpenJobObjectW.restype=wintypes.HANDLE
        kernel.TerminateJobObject.argtypes=[wintypes.HANDLE,wintypes.UINT];kernel.TerminateJobObject.restype=wintypes.BOOL
        kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
        job=kernel.OpenJobObjectW(0x0008,False,name)
        if not job:return False
        try:return bool(kernel.TerminateJobObject(job,124))
        finally:kernel.CloseHandle(job)
    try:
        import signal
        group=os.getpgrp()
        for _ in range(20):
            members=[]
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():continue
                try:
                    fields=(entry/"stat").read_text(encoding="ascii");fields=fields[fields.rfind(")")+2:].split()
                    if int(fields[2])==group and int(entry.name)!=os.getpid():members.append(int(entry.name))
                except (OSError,ValueError,IndexError):pass
            if not members:break
            for pid in members:
                try:os.kill(pid,signal.SIGKILL)
                except ProcessLookupError:pass
    except (OSError,subprocess.TimeoutExpired):
        try:child.kill()
        except OSError:pass
    try:child.wait(timeout=8)
    except subprocess.TimeoutExpired:child.kill();child.wait(timeout=3)
    return True

def _assign_suspended_to_job(process,name,*,return_handle=False,memory_limit_bytes=None):
    import ctypes
    from ctypes import wintypes
    kernel=ctypes.WinDLL("kernel32",use_last_error=True)
    kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,wintypes.LPCWSTR];kernel.CreateJobObjectW.restype=wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes=[wintypes.HANDLE,wintypes.HANDLE];kernel.AssignProcessToJobObject.restype=wintypes.BOOL
    kernel.SetInformationJobObject.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD];kernel.SetInformationJobObject.restype=wintypes.BOOL
    kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
    handle=kernel.CreateJobObjectW(None,name)
    if not handle:raise OSError(ctypes.get_last_error(),"Could not create standalone notebook Job Object")
    class BASIC(ctypes.Structure):
        _fields_=[("PerProcessUserTimeLimit",ctypes.c_longlong),("PerJobUserTimeLimit",ctypes.c_longlong),("LimitFlags",wintypes.DWORD),("MinimumWorkingSetSize",ctypes.c_size_t),("MaximumWorkingSetSize",ctypes.c_size_t),("ActiveProcessLimit",wintypes.DWORD),("Affinity",ctypes.c_size_t),("PriorityClass",wintypes.DWORD),("SchedulingClass",wintypes.DWORD)]
    class IO(ctypes.Structure):_fields_=[("ReadOperationCount",ctypes.c_ulonglong),("WriteOperationCount",ctypes.c_ulonglong),("OtherOperationCount",ctypes.c_ulonglong),("ReadTransferCount",ctypes.c_ulonglong),("WriteTransferCount",ctypes.c_ulonglong),("OtherTransferCount",ctypes.c_ulonglong)]
    class EXTENDED(ctypes.Structure):
        _fields_=[("BasicLimitInformation",BASIC),("IoInfo",IO),("ProcessMemoryLimit",ctypes.c_size_t),("JobMemoryLimit",ctypes.c_size_t),("PeakProcessMemoryUsed",ctypes.c_size_t),("PeakJobMemoryUsed",ctypes.c_size_t)]
    limits=EXTENDED();limits.BasicLimitInformation.LimitFlags=0x00002000
    if memory_limit_bytes is not None:
        if type(memory_limit_bytes) is not int or memory_limit_bytes < 16 * 1024 * 1024:
            kernel.CloseHandle(handle)
            raise ValueError("Job Object memory limit must be at least 16 MiB")
        limits.BasicLimitInformation.LimitFlags |= 0x00000200
        limits.JobMemoryLimit=memory_limit_bytes
    if not kernel.SetInformationJobObject(handle,9,ctypes.byref(limits),ctypes.sizeof(limits)):
        error=ctypes.get_last_error();kernel.CloseHandle(handle);raise OSError(error,"Could not enable kill-on-close for standalone notebook Job Object")
    if not kernel.AssignProcessToJobObject(handle,wintypes.HANDLE(int(process._handle))):
        error=ctypes.get_last_error();kernel.CloseHandle(handle);raise OSError(error,"Could not contain standalone notebook runner")
    # Existing notebook callers rely on the original None return. A bounded
    # infrastructure child may opt in to retaining the exact Job handle so it
    # can terminate descendants even after the primary process exits.
    if return_handle:
        return handle
    # Preserve existing behavior: named Job Objects stay open for this
    # supervisor's lifetime so KILL_ON_JOB_CLOSE does not fire prematurely.
    return None


def _terminate_job_handle(handle, exit_code=1):
    """Terminate and close an exact retained Job Object handle (Windows only)."""
    import ctypes
    from ctypes import wintypes
    kernel=ctypes.WinDLL("kernel32",use_last_error=True)
    kernel.TerminateJobObject.argtypes=[wintypes.HANDLE,wintypes.UINT];kernel.TerminateJobObject.restype=wintypes.BOOL
    kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
    try:
        if not kernel.TerminateJobObject(handle,exit_code):
            error=ctypes.get_last_error()
            # An already-empty/terminated Job can report failure; closing it
            # still enforces KILL_ON_JOB_CLOSE for any remaining descendants.
            if error not in (0, 5, 87):
                raise OSError(error,"Could not terminate contained child Job Object")
    finally:
        kernel.CloseHandle(handle)

def _resume_primary_thread(process):
    import ctypes
    from ctypes import wintypes
    class THREADENTRY32(ctypes.Structure):
        _fields_=[("dwSize",wintypes.DWORD),("cntUsage",wintypes.DWORD),("th32ThreadID",wintypes.DWORD),("th32OwnerProcessID",wintypes.DWORD),("tpBasePri",wintypes.LONG),("tpDeltaPri",wintypes.LONG),("dwFlags",wintypes.DWORD)]
    kernel=ctypes.WinDLL("kernel32",use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes=[wintypes.DWORD,wintypes.DWORD];kernel.CreateToolhelp32Snapshot.restype=wintypes.HANDLE
    kernel.Thread32First.argtypes=[wintypes.HANDLE,ctypes.POINTER(THREADENTRY32)];kernel.Thread32First.restype=wintypes.BOOL
    kernel.Thread32Next.argtypes=[wintypes.HANDLE,ctypes.POINTER(THREADENTRY32)];kernel.Thread32Next.restype=wintypes.BOOL
    kernel.OpenThread.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];kernel.OpenThread.restype=wintypes.HANDLE
    kernel.ResumeThread.argtypes=[wintypes.HANDLE];kernel.ResumeThread.restype=wintypes.DWORD
    kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
    snapshot=kernel.CreateToolhelp32Snapshot(0x00000004,0)
    if not snapshot:raise OSError(ctypes.get_last_error(),"Could not enumerate suspended notebook runner thread")
    try:
        entry=THREADENTRY32();entry.dwSize=ctypes.sizeof(THREADENTRY32);threads=[]
        if kernel.Thread32First(snapshot,ctypes.byref(entry)):
            while True:
                if entry.th32OwnerProcessID==process.pid:threads.append(int(entry.th32ThreadID))
                if not kernel.Thread32Next(snapshot,ctypes.byref(entry)):break
    finally:kernel.CloseHandle(snapshot)
    if len(threads)!=1:raise RuntimeError("Could not identify exactly one suspended notebook runner thread")
    thread=kernel.OpenThread(0x0002,False,threads[0])
    if not thread:raise OSError(ctypes.get_last_error(),"Could not open suspended notebook runner thread")
    try:
        if kernel.ResumeThread(thread)==0xFFFFFFFF:raise OSError(ctypes.get_last_error(),"Could not resume contained notebook runner")
    finally:kernel.CloseHandle(thread)

def _write_failure_receipt(path:Path,execution_id:str,manifest_sha256:str,reason:str)->None:
    record={"schema_version":1,"execution_id":execution_id,"manifest_sha256":manifest_sha256,"outcome":"FAILED","error":reason,"finished_epoch":time.time()}
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix=path.name,suffix=".tmp")
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as stream:json.dump(record,stream,sort_keys=True);stream.flush();os.fsync(stream.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def _write_timeout_receipt(path:Path,execution_id:str,manifest_sha256:str,reason:str)->None:
    record={"schema_version":1,"execution_id":execution_id,"manifest_sha256":manifest_sha256,"outcome":"TIMED_OUT","error":reason,"finished_epoch":time.time()}
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix=path.name,suffix=".tmp")
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as stream:json.dump(record,stream,sort_keys=True);stream.flush();os.fsync(stream.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def main(argv=None):
    parser=argparse.ArgumentParser();parser.add_argument("--bundle",required=True,type=Path);parser.add_argument("--manifest-sha256",required=True);parser.add_argument("--execution-id",required=True);parser.add_argument("--max-output-bytes",type=int);parser.add_argument("--timeout-seconds",type=int);parser.add_argument("--python-executable")
    args=parser.parse_args(argv)
    try:return supervise(args.bundle,args.manifest_sha256,args.execution_id,max_output_bytes=args.max_output_bytes,timeout_seconds=args.timeout_seconds,python_executable=args.python_executable)
    except BaseException as exc:
        # Preserve a small bounded diagnostic if the supervisor itself cannot
        # start the pinned runner. Never echo environment or credentials.
        try:
            path=args.bundle/"output"/"runner.log";path.parent.mkdir(parents=True,exist_ok=True)
            with path.open("ab") as log:log.write(("Supervisor failed: "+type(exc).__name__+"\n").encode("utf-8")[:2048])
            _write_failure_receipt(path.parent/"completion.json",args.execution_id,args.manifest_sha256,"Supervisor failed before workload completion: "+type(exc).__name__)
        except OSError:pass
        return 1

if __name__=="__main__":raise SystemExit(main())
