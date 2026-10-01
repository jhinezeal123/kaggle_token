"""Concrete local process adapter. Callers see only opaque handles/receipts."""
from __future__ import annotations
from datetime import datetime, timezone
import json, math, os, signal, subprocess, sys, threading, time, uuid
from pathlib import Path
from agent_platform.execution.bundle import load_verified, sha256
from agent_platform.execution.runner import install_bundle_dependencies, validate_result
from agent_platform.ports.notebook_env import CancellationReceipt, LaunchReceipt, LogDelta, OutputManifest, RunObservation, MonitorPolicy

def _now(): return datetime.now(timezone.utc)

class LocalNotebookEnv:
    def __init__(self, project_root:Path, artifact_root:Path, *, timeout_seconds=1800, max_output_bytes=8_000_000):
        self.project_root=project_root.resolve(); self.artifact_root=artifact_root.resolve()
        self.timeout_seconds=timeout_seconds; self.max_output_bytes=max_output_bytes; self._active={}; self._lock=threading.RLock(); self._attempt_locks={}

    def _attempt_lock(self,execution_id):
        with self._lock:
            lock=self._attempt_locks.get(execution_id)
            if lock is None:
                lock=threading.RLock();self._attempt_locks[execution_id]=lock
            return lock

    def monitor_policy(self,handle:str)->MonitorPolicy:
        self._decode(handle)
        return MonitorPolicy()

    def _decode(self,handle):
        try: value=json.loads(handle)
        except (TypeError,ValueError) as exc: raise ValueError("Invalid opaque local execution handle") from exc
        if value.get("adapter")!="local-v1" or not isinstance(value.get("execution_id"),str): raise ValueError("Unsupported execution handle")
        bundle=Path(value["bundle_ref"]).resolve()
        if bundle.parent!=self.artifact_root: raise ValueError("Execution handle escapes local artifact root")
        return value,bundle

    def prepare(self,bundle_ref:str,run_id:str,manifest_sha256:str,context=None)->str:
        bundle=Path(bundle_ref).resolve()
        if bundle.parent!=self.artifact_root: raise ValueError("Bundle must be a generated direct child of artifact root")
        manifest=load_verified(bundle,manifest_sha256)
        if manifest.get("run_id")!=run_id: raise ValueError("Bundle run ID differs from queued intent")
        declared_timeout=int(manifest["resource_limits"]["timeout_seconds"])
        effective_timeout=min(self.timeout_seconds,declared_timeout)
        output_limit=min(self.max_output_bytes,int(manifest["resource_limits"]["max_output_bytes"]))
        value={"adapter":"local-v1","execution_id":uuid.uuid4().hex,"run_id":run_id,"bundle_ref":str(bundle),"manifest_sha256":manifest_sha256,"timeout_seconds":effective_timeout,"max_output_bytes":output_limit,"deadline_epoch":time.time()+effective_timeout}
        # Offline dependency resolution/installation can be slow. Finish it
        # before application code persists STARTING, then let the application
        # renew/fence the submit claim and recheck cancellation immediately
        # before this adapter crosses the process-launch boundary.
        value["python_executable"]=install_bundle_dependencies(bundle,manifest_sha256,self.artifact_root.parent/"venvs")
        return json.dumps(value,sort_keys=True,separators=(",",":"))

    def _child_environment(self,execution_id,manifest_sha256,bundle):
        env={key:os.environ[key] for key in ("PATH","SystemRoot","WINDIR","TEMP","TMP","SystemDrive") if key in os.environ}
        env.update({"PYTHONPATH":str(bundle/"harness"),"PYTHONNOUSERSITE":"1","AILAB_EXPECTED_MANIFEST_SHA256":manifest_sha256,"AILAB_EXECUTION_ID":execution_id,"AILAB_BUNDLE_PATH":str(bundle)})
        return env

    def submit(self,handle:str,*,before_submit=None)->LaunchReceipt:
        value,bundle=self._decode(handle)
        # Preparation is intentionally outside this lock. Once the application
        # has passed its final cancellation/claim guard, hold the attempt lock
        # until the exact process identity and launch receipt are durable so a
        # concurrent cancel cannot mistake the short spawn window for loss.
        with self._attempt_lock(value["execution_id"]):
            return self._submit_locked(handle,value,bundle,before_submit)

    def _submit_locked(self,handle,value,bundle,before_submit):
        manifest=load_verified(bundle,value["manifest_sha256"]); token=value["execution_id"]
        python=value.get("python_executable")
        if not isinstance(python,str) or not Path(python).is_file():raise RuntimeError("Prepared local Python environment is missing; prepare the exact bundle before launch")
        args=[python,"-m","agent_platform.execution.supervisor","--bundle",str(bundle),"--manifest-sha256",value["manifest_sha256"],"--execution-id",token,
            "--timeout-seconds",str(value["timeout_seconds"]),"--max-output-bytes",str(value["max_output_bytes"])]
        child_env=self._child_environment(token,value["manifest_sha256"],bundle)
        child_env["AILAB_MAX_OUTPUT_BYTES"]=str(value["max_output_bytes"])
        if os.name=="nt":child_env["AILAB_LOCAL_JOB_NAME"]="Local\\AILAB_"+token
        kwargs={"cwd":bundle,"env":child_env,"stdin":subprocess.DEVNULL,"stdout":subprocess.DEVNULL,"stderr":subprocess.STDOUT}
        if os.name=="nt":kwargs["creationflags"]=subprocess.CREATE_NEW_PROCESS_GROUP|0x00000004  # CREATE_SUSPENDED
        else:kwargs["start_new_session"]=True
        if before_submit is not None:before_submit()
        process=subprocess.Popen(args,**kwargs)
        active={"process":process,"bundle":bundle,"handle":value}
        if os.name=="nt":
            try:
                active["job_handle"]=self._assign_windows_job(process,token)
                created=self._windows_creation_time(process._handle)
                if created is None:raise RuntimeError("Could not persist exact Windows process identity")
                launch={"execution_id":token,"manifest_sha256":value["manifest_sha256"],"run_id":value["run_id"],"pid":process.pid,"creation_filetime":created,"created_epoch":created/10_000_000-11_644_473_600,"job_name":"Local\\AILAB_"+token}
                self._write_receipt(bundle/"output"/"launch.json",launch)
                self._resume_windows_process(process)
            except BaseException:
                try:subprocess.run(["taskkill","/PID",str(process.pid),"/T","/F"],capture_output=True,timeout=10)
                except (OSError,subprocess.SubprocessError):pass
                raise
        else:
            start=self._linux_start_time(process.pid)
            if start is None:
                try:os.killpg(process.pid,signal.SIGKILL)
                except OSError:pass
                raise RuntimeError("Could not persist exact local process identity")
            active.update(process_group=process.pid,leader_start=start)
            launch={"execution_id":token,"manifest_sha256":value["manifest_sha256"],"run_id":value["run_id"],"pid":process.pid,"process_group":process.pid,"leader_start":start}
            temp=bundle/"output"/"launch.json.tmp";temp.write_text(json.dumps(launch,sort_keys=True),encoding="utf-8");os.replace(temp,bundle/"output"/"launch.json")
        with self._lock:self._active[token]=active
        return LaunchReceipt(value["run_id"],handle,_now())

    @staticmethod
    def _linux_start_time(pid):
        try:
            raw=Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
            return int(raw[raw.rfind(")")+2:].split()[19])
        except (OSError,ValueError,IndexError):return None

    @staticmethod
    def _write_receipt(path,value):
        temporary=path.with_suffix(path.suffix+".tmp")
        temporary.write_text(json.dumps(value,sort_keys=True,separators=(",",":")),encoding="utf-8")
        os.replace(temporary,path)

    def _cancel_confirmed(self,value,bundle):
        try:
            record=json.loads((bundle/"output"/"cancellation.json").read_text(encoding="utf-8"))
            return record.get("execution_id")==value["execution_id"] and record.get("manifest_sha256")==value["manifest_sha256"] and record.get("terminal_confirmed") is True
        except (OSError,ValueError,TypeError):return False

    def _release_active(self,execution_id):
        active=self._active.pop(execution_id,None)
        handle=active.get("job_handle") if active else None
        if handle:
            import ctypes
            from ctypes import wintypes
            kernel=ctypes.WinDLL("kernel32",use_last_error=True);kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
            kernel.CloseHandle(handle)

    def _record_cancelled(self,value,bundle):
        self._write_receipt(bundle/"output"/"cancellation.json",{"execution_id":value["execution_id"],"manifest_sha256":value["manifest_sha256"],"terminal_confirmed":True,"observed_at":_now().isoformat()})

    @staticmethod
    def _assign_windows_job(process,token):
        import ctypes
        from ctypes import wintypes
        kernel=ctypes.WinDLL("kernel32",use_last_error=True)
        kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,wintypes.LPCWSTR];kernel.CreateJobObjectW.restype=wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes=[wintypes.HANDLE,wintypes.HANDLE];kernel.AssignProcessToJobObject.restype=wintypes.BOOL
        kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
        handle=kernel.CreateJobObjectW(None,"Local\\AILAB_"+token)
        if not handle:raise OSError(ctypes.get_last_error(),"CreateJobObjectW failed")
        if not kernel.AssignProcessToJobObject(handle,wintypes.HANDLE(int(process._handle))):
            error=ctypes.get_last_error();kernel.CloseHandle(handle);raise OSError(error,"AssignProcessToJobObject failed")
        return handle.value if hasattr(handle,"value") else int(handle)

    @staticmethod
    def _resume_windows_process(process):
        """Resume the suspended primary thread only after job assignment/receipt."""
        import ctypes
        from ctypes import wintypes
        class THREADENTRY32(ctypes.Structure):
            _fields_=[("dwSize",wintypes.DWORD),("cntUsage",wintypes.DWORD),("th32ThreadID",wintypes.DWORD),
                      ("th32OwnerProcessID",wintypes.DWORD),("tpBasePri",wintypes.LONG),("tpDeltaPri",wintypes.LONG),("dwFlags",wintypes.DWORD)]
        kernel=ctypes.WinDLL("kernel32",use_last_error=True)
        kernel.CreateToolhelp32Snapshot.argtypes=[wintypes.DWORD,wintypes.DWORD];kernel.CreateToolhelp32Snapshot.restype=wintypes.HANDLE
        kernel.Thread32First.argtypes=[wintypes.HANDLE,ctypes.POINTER(THREADENTRY32)];kernel.Thread32First.restype=wintypes.BOOL
        kernel.Thread32Next.argtypes=[wintypes.HANDLE,ctypes.POINTER(THREADENTRY32)];kernel.Thread32Next.restype=wintypes.BOOL
        kernel.OpenThread.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];kernel.OpenThread.restype=wintypes.HANDLE
        kernel.ResumeThread.argtypes=[wintypes.HANDLE];kernel.ResumeThread.restype=wintypes.DWORD
        kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
        snapshot=kernel.CreateToolhelp32Snapshot(0x00000004,0)
        if not snapshot:raise OSError(ctypes.get_last_error(),"Could not enumerate suspended local process thread")
        try:
            entry=THREADENTRY32();entry.dwSize=ctypes.sizeof(THREADENTRY32)
            found=[]
            ok=kernel.Thread32First(snapshot,ctypes.byref(entry))
            while ok:
                if entry.th32OwnerProcessID==process.pid:found.append(int(entry.th32ThreadID))
                ok=kernel.Thread32Next(snapshot,ctypes.byref(entry))
        finally:kernel.CloseHandle(snapshot)
        if len(found)!=1:raise RuntimeError("Could not identify exactly one suspended local launcher thread")
        thread=kernel.OpenThread(0x0002,False,found[0])
        if not thread:raise OSError(ctypes.get_last_error(),"Could not open suspended local launcher thread")
        try:
            if kernel.ResumeThread(thread)==0xFFFFFFFF:raise OSError(ctypes.get_last_error(),"Could not resume local launcher after process-tree assignment")
        finally:kernel.CloseHandle(thread)

    @staticmethod
    def _windows_job_pids(job_handle):
        import ctypes
        from ctypes import wintypes
        kernel=ctypes.WinDLL("kernel32",use_last_error=True)
        kernel.QueryInformationJobObject.argtypes=[wintypes.HANDLE,wintypes.INT,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(wintypes.DWORD)]
        kernel.QueryInformationJobObject.restype=wintypes.BOOL
        size=8+ctypes.sizeof(ctypes.c_size_t)*4096;buffer=ctypes.create_string_buffer(size);returned=wintypes.DWORD()
        if not kernel.QueryInformationJobObject(job_handle,3,buffer,size,ctypes.byref(returned)):
            raise OSError(ctypes.get_last_error(),"QueryInformationJobObject failed")
        count=int.from_bytes(buffer.raw[4:8],"little");width=ctypes.sizeof(ctypes.c_size_t)
        return [int.from_bytes(buffer.raw[8+i*width:8+(i+1)*width],"little") for i in range(count)]

    @staticmethod
    def _windows_creation_time(handle):
        import ctypes
        from ctypes import wintypes
        class FILETIME(ctypes.Structure):_fields_=[("low",wintypes.DWORD),("high",wintypes.DWORD)]
        kernel=ctypes.WinDLL("kernel32",use_last_error=True);kernel.GetProcessTimes.argtypes=[wintypes.HANDLE,ctypes.POINTER(FILETIME),ctypes.POINTER(FILETIME),ctypes.POINTER(FILETIME),ctypes.POINTER(FILETIME)];kernel.GetProcessTimes.restype=wintypes.BOOL
        created,exited,kernel_time,user_time=FILETIME(),FILETIME(),FILETIME(),FILETIME()
        if not kernel.GetProcessTimes(wintypes.HANDLE(handle),ctypes.byref(created),ctypes.byref(exited),ctypes.byref(kernel_time),ctypes.byref(user_time)):return None
        return (int(created.high)<<32)|int(created.low)

    def _windows_tree(self,value,bundle):
        try:
            launch=json.loads((bundle/"output"/"launch.json").read_text(encoding="utf-8"))
            if launch.get("execution_id")!=value["execution_id"] or launch.get("manifest_sha256")!=value["manifest_sha256"]:return None
        except (OSError,ValueError,TypeError):return None
        # A named Job Object is the authoritative process-tree identity while
        # the app is running and can be reopened after an app restart. Avoid
        # walking parent PIDs here: PID reuse and a fast-exited leader make
        # that inference ambiguous.
        import ctypes
        from ctypes import wintypes
        kernel=ctypes.WinDLL("kernel32",use_last_error=True)
        kernel.OpenJobObjectW.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.LPCWSTR]
        kernel.OpenJobObjectW.restype=wintypes.HANDLE
        kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
        kernel.OpenProcess.restype=wintypes.HANDLE
        kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
        cached=self._active.get(value["execution_id"],{}).get("job_handle")
        job_handle=cached
        owns_handle=False;open_error=None
        if not job_handle:
            name=launch.get("job_name")
            if not isinstance(name,str):return None
            job_handle=kernel.OpenJobObjectW(0x0004,False,name)
            if not job_handle:open_error=ctypes.get_last_error()
            owns_handle=bool(job_handle)
        if job_handle:
            try:
                for _ in range(3):
                    pids=self._windows_job_pids(job_handle)
                    rows=[];retry=False
                    for pid in pids:
                        process=kernel.OpenProcess(0x1000,False,pid)
                        if not process:
                            # A member can exit between the authoritative job
                            # query and OpenProcess. Re-query membership before
                            # treating an access failure as an identity error.
                            latest=self._windows_job_pids(job_handle)
                            if pid not in latest:retry=True;break
                            return None
                        try:
                            created=self._windows_creation_time(process)
                            if created is None:return None
                            rows.append((pid,created))
                        finally:kernel.CloseHandle(process)
                    if not retry:return rows
                return None
            except (OSError,ValueError,OverflowError):return None
            finally:
                if owns_handle:kernel.CloseHandle(job_handle)
        # Only ERROR_FILE_NOT_FOUND proves that the named Job Object no longer
        # exists. Access denied and query failures stay UNKNOWN; never infer an
        # empty process tree from a PID walk or coarse creation-time match.
        if open_error!=2:return None
        for receipt_name in ("completion.json","cancellation.json"):
            try:record=json.loads((bundle/"output"/receipt_name).read_text(encoding="utf-8"))
            except (OSError,ValueError,TypeError):continue
            if record.get("execution_id")!=value["execution_id"] or record.get("manifest_sha256")!=value["manifest_sha256"]:continue
            if receipt_name=="completion.json" and record.get("schema_version")==1 and record.get("outcome") in {"SUCCEEDED","FAILED","TIMED_OUT"}:return []
            if receipt_name=="cancellation.json" and record.get("terminal_confirmed") is True:return []
        return None

    @staticmethod
    def _terminate_windows_process(pid,creation_filetime):
        import ctypes
        from ctypes import wintypes
        kernel=ctypes.WinDLL("kernel32",use_last_error=True)
        kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];kernel.OpenProcess.restype=wintypes.HANDLE
        kernel.TerminateProcess.argtypes=[wintypes.HANDLE,wintypes.UINT];kernel.TerminateProcess.restype=wintypes.BOOL
        kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
        handle=kernel.OpenProcess(0x0001|0x1000,False,pid)
        if not handle:return False
        try:
            if LocalNotebookEnv._windows_creation_time(handle)!=creation_filetime:return False
            return bool(kernel.TerminateProcess(handle,1))
        finally:kernel.CloseHandle(handle)

    def _owned_pids(self,value):
        token=value["execution_id"]
        cached=self._active.get(token)
        if os.name=="nt":
            return self._windows_tree(value,Path(value["bundle_ref"]))
        found=[]
        proc=Path("/proc")
        if proc.is_dir():
            try:
                launch=json.loads((Path(value["bundle_ref"])/"output"/"launch.json").read_text(encoding="utf-8"))
                if launch.get("execution_id")!=token or launch.get("manifest_sha256")!=value["manifest_sha256"]:return None
                process_group=int(launch["process_group"]);leader_start=int(launch["leader_start"])
            except (OSError,ValueError,KeyError,TypeError):process_group=None;leader_start=None
            for entry in proc.iterdir():
                if not entry.name.isdigit():continue
                try:
                    pid=int(entry.name);raw=(entry/"stat").read_text(encoding="ascii");fields=raw[raw.rfind(")")+2:].split();state=fields[0];pgid=int(fields[2]);start=int(fields[19])
                    if state in {"Z","X"}:continue
                    if process_group is not None and pgid==process_group:
                        if pid==process_group and start!=leader_start:return None
                        found.append(pid)
                    elif process_group is None and token.encode() in (entry/"cmdline").read_bytes().split(b"\0"):found.append(pid)
                except (OSError,PermissionError,ValueError,IndexError):pass
            if process_group is None and not found:return None
            return found
        if cached and cached["process"].poll() is None:return [cached["process"].pid]
        return None

    @staticmethod
    def _read_telemetry(value,bundle):
        path=bundle/"output"/"telemetry.jsonl"
        try:
            size=path.stat().st_size
            if not size:return None,None,None
            with path.open("rb") as stream:
                stream.seek(max(0,size-4096));tail=stream.read(4096)
            lines=tail.splitlines()
            if not lines:return None,None,None
            if len(lines[-1])>2048:return None,None,None
            record=json.loads(lines[-1])
            manifest=load_verified(bundle,value["manifest_sha256"])
            progress=record.get("progress");metrics=record.get("metrics");observed=float(record.get("observed_at"))
            if record.get("schema_version")!=1 or record.get("run_id")!=value["run_id"] or record.get("source_sha256")!=manifest["source"]["sha256"]:
                return None,None,None
            if type(progress) not in (int,float) or not math.isfinite(progress) or not 0<=progress<=1 or not math.isfinite(observed) or observed<=0 or observed>time.time()+5:return None,None,None
            if not isinstance(metrics,dict):return None,None,None
            allowed=manifest["evaluation"].get("metrics",[manifest["evaluation"].get("metric")])
            if manifest["notebook_type"]!="TRAINING" and metrics:return None,None,None
            if not isinstance(allowed,list) or any(not isinstance(name,str) or name not in allowed or type(number) not in (int,float) or not math.isfinite(number) for name,number in metrics.items()):return None,None,None
            return float(progress),{name:float(number) for name,number in metrics.items()},datetime.fromtimestamp(observed,timezone.utc)
        except (OSError,ValueError,TypeError,KeyError,OverflowError):return None,None,None

    def inspect(self,handle:str)->RunObservation:
        value,bundle=self._decode(handle)
        with self._attempt_lock(value["execution_id"]):
            return self._inspect_locked(handle,value,bundle)

    def _inspect_locked(self,handle,value,bundle)->RunObservation:
        pids=self._owned_pids(value)
        if pids is None:return RunObservation("UNKNOWN",_now(),detail="Could not verify the exact local process-tree identity")
        if pids:
            if time.time()>value["deadline_epoch"]:
                stopped=self.request_cancel(handle)
                return RunObservation("TIMED_OUT" if stopped.terminal_confirmed else "UNKNOWN",_now(),detail="Local process exceeded its recorded deadline; termination "+("confirmed" if stopped.terminal_confirmed else "unconfirmed"))
            progress,metrics,measurement_at=self._read_telemetry(value,bundle)
            return RunObservation("RUNNING",_now(),progress=progress,metrics=metrics,measurement_at=measurement_at,detail="Exact execution identity is still present")
        completion=bundle/"output"/"completion.json"
        if completion.is_file():
            try: record=json.loads(completion.read_text(encoding="utf-8"))
            except (OSError,ValueError):record={}
            if record.get("schema_version")==1 and record.get("execution_id")==value["execution_id"] and record.get("manifest_sha256")==value["manifest_sha256"] and record.get("outcome")=="FAILED":
                self._release_active(value["execution_id"])
                return RunObservation("FAILED",_now(),detail=str(record.get("error") or "Local workload returned a known failure")[:1000])
            if record.get("schema_version")==1 and record.get("execution_id")==value["execution_id"] and record.get("manifest_sha256")==value["manifest_sha256"] and record.get("outcome")=="TIMED_OUT":
                self._release_active(value["execution_id"])
                return RunObservation("TIMED_OUT",_now(),detail=str(record.get("error") or "Local workload exceeded its pinned time limit")[:1000])
            if record.get("execution_id")==value["execution_id"] and record.get("manifest_sha256")==value["manifest_sha256"] and record.get("outcome")=="SUCCEEDED":
                try:
                    result_path=bundle/"output"/"result.json"
                    if sha256(result_path.read_bytes())!=record.get("result_sha256"):raise ValueError("Completion receipt result hash mismatch")
                    validate_result(result_path,value["manifest_sha256"])
                except (OSError,ValueError):
                    self._release_active(value["execution_id"])
                    return RunObservation("FAILED",_now(),detail="Completion receipt exists but result validation failed")
                return RunObservation("SUCCEEDED",_now(),detail="Pinned completion receipt and outputs verified")
        if self._cancel_confirmed(value,bundle):return RunObservation("CANCELLED",_now(),detail="Exact process-tree termination was confirmed for the recorded cancellation intent")
        if time.time()>value["deadline_epoch"] and (bundle/"output"/"result.json").is_file():
            self._release_active(value["execution_id"])
            return RunObservation("FAILED",_now(),detail="Local process exceeded its recorded deadline")
        return RunObservation("UNKNOWN",_now(),detail="Exact process is absent without a valid completion receipt; outcome is uncertain")

    def pull_logs(self,handle:str,cursor:str|int,limit:int,*,final:bool=False)->LogDelta:
        value,bundle=self._decode(handle); path=bundle/"output"/"runner.log";generation=value["execution_id"]
        try:start=max(0,int(cursor or 0))
        except (TypeError,ValueError):raise ValueError("Opaque local log cursor is invalid") from None
        if not path.is_file():return LogDelta(generation,str(start),(),False,_now())
        size=path.stat().st_size;gap=start>size
        if gap:start=0
        amount=min(256_000,max(1,min(limit,100))*4096,self.max_output_bytes)
        with path.open("rb") as f:f.seek(start);data=f.read(amount)
        # Do not advance beyond an incomplete UTF-8 tail. Lines are sliced in
        # bytes first, so a multibyte code point can never be split between
        # persisted cursor generations.
        valid_len=len(data)
        while valid_len and not final:
            try:data[:valid_len].decode("utf-8");break
            except UnicodeDecodeError as exc:
                if exc.reason=="unexpected end of data" and exc.end==valid_len:valid_len=exc.start;continue
                break
        usable=data[:valid_len];entries=[];consumed=0
        while consumed<valid_len and len(entries)<max(1,min(limit,100)):
            newline=usable.find(b"\n",consumed)
            if newline>=0:
                raw=usable[consumed:newline].removesuffix(b"\r");next_position=newline+1
            elif final or size>start+len(data) or len(data)>=amount:
                raw=usable[consumed:];next_position=valid_len
            else:break # retain a short partial line until newline or terminal
            text=raw.decode("utf-8",errors="replace")
            if len(text)>4000:text=text[:3980]+"… [line truncated]"
            entries.append({"text":text,"observed_at":_now().isoformat()});consumed=next_position
            if newline<0:break
        next_offset=start+consumed
        has_more=next_offset<size
        return LogDelta(generation,str(next_offset),tuple(entries),has_more,_now(),gap=gap)

    def request_cancel(self,handle:str)->CancellationReceipt:
        value,bundle=self._decode(handle)
        with self._attempt_lock(value["execution_id"]):
            return self._request_cancel_locked(handle,value,bundle)

    def _request_cancel_locked(self,handle,value,bundle)->CancellationReceipt:
        pids=self._owned_pids(value)
        if pids is None:return CancellationReceipt(False,False)
        if not pids:
            if self._cancel_confirmed(value,bundle):return CancellationReceipt(True,True)
            # The exact owned process tree can exit between the initial query
            # and cancellation. Honor the cancel intent only when no valid
            # successful result is already present; otherwise let monitor
            # collect the completion race normally.
            try:
                if (bundle/"output"/"result.json").is_file():
                    validate_result(bundle/"output"/"result.json",value["manifest_sha256"])
                    return CancellationReceipt(True,False)
            except (OSError,ValueError):pass
            self._record_cancelled(value,bundle)
            return CancellationReceipt(True,True)
        if os.name=="nt":
            deadline=time.monotonic()+5
            try:
                launch=json.loads((bundle/"output"/"launch.json").read_text(encoding="utf-8"));root_pid=int(launch["pid"])
            except (OSError,ValueError,KeyError,TypeError):return CancellationReceipt(False,False)
            while time.monotonic()<deadline:
                members=self._windows_tree(value,bundle)
                if members is None:return CancellationReceipt(False,False)
                if not members:
                    self._record_cancelled(value,bundle)
                    return CancellationReceipt(True,True)
                members.sort(key=lambda item:(item[0]!=root_pid,-item[1]))
                for pid,created in members:self._terminate_windows_process(pid,created)
                time.sleep(.05)
            return CancellationReceipt(True,False)
        # Each attempt owns one isolated process group; descendants remain
        # visible by process-group ID even after the Python leader exits.
        try:
            launch=json.loads((bundle/"output"/"launch.json").read_text(encoding="utf-8"));group=int(launch["process_group"])
            if launch.get("execution_id")!=value["execution_id"] or launch.get("manifest_sha256")!=value["manifest_sha256"]:return CancellationReceipt(False,False)
        except (OSError,ValueError,KeyError,TypeError):return CancellationReceipt(False,False)
        try:os.killpg(group,signal.SIGTERM)
        except ProcessLookupError:return CancellationReceipt(True,False)
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            remaining=self._owned_pids(value)
            if remaining==[]:
                self._record_cancelled(value,bundle)
                return CancellationReceipt(True,True)
            if remaining is None:return CancellationReceipt(True,False)
            try:os.killpg(group,0)
            except ProcessLookupError:
                self._record_cancelled(value,bundle)
                return CancellationReceipt(True,True)
            time.sleep(.05)
        try:os.killpg(group,signal.SIGKILL)
        except ProcessLookupError:
            self._record_cancelled(value,bundle)
            return CancellationReceipt(True,True)
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            remaining=self._owned_pids(value)
            if remaining==[]:
                self._record_cancelled(value,bundle)
                return CancellationReceipt(True,True)
            if remaining is None:return CancellationReceipt(True,False)
            try:os.killpg(group,0)
            except ProcessLookupError:
                self._record_cancelled(value,bundle)
                return CancellationReceipt(True,True)
            time.sleep(.05)
        return CancellationReceipt(True,False)

    def collect(self,handle:str)->OutputManifest:
        value,bundle=self._decode(handle)
        observation=self.inspect(handle)
        if observation.state!="SUCCEEDED":raise RuntimeError("Exact terminal success is not verified; output collection is not available")
        result=validate_result(bundle/"output"/"result.json",value["manifest_sha256"])
        manifest=OutputManifest(value["run_id"],result,tuple(result["artifacts"]))
        self._release_active(value["execution_id"])
        return manifest

    def collect_checkpoint(self,handle:str):
        value,bundle=self._decode(handle)
        if self._owned_pids(value) is None or self._owned_pids(value):
            raise RuntimeError("Checkpoint cannot be collected before exact process-tree termination")
        cancellation_confirmed=self._cancel_confirmed(value,bundle)
        terminal_confirmed=False
        try:
            completion=json.loads((bundle/"output"/"completion.json").read_text(encoding="utf-8"))
            terminal_confirmed=(completion.get("schema_version")==1
                and completion.get("execution_id")==value["execution_id"]
                and completion.get("manifest_sha256")==value["manifest_sha256"]
                and completion.get("outcome") in {"FAILED","TIMED_OUT"})
        except (OSError,ValueError,TypeError):
            pass
        if not cancellation_confirmed and not terminal_confirmed:
            raise RuntimeError("Checkpoint collection requires a verified cancellation, failure, or timeout receipt")
        manifest=load_verified(bundle,value["manifest_sha256"])
        if manifest.get("notebook_type")!="TRAINING":return None
        path=bundle/"output"/"checkpoint.json"
        if not path.is_file():self._release_active(value["execution_id"]);return None
        raw=path.read_bytes()
        if len(raw)>20_000_000:raise RuntimeError("Training checkpoint exceeds the 20 MB local limit")
        try:record=json.loads(raw.decode("utf-8"));state=record["state"]
        except (UnicodeDecodeError,ValueError,KeyError,TypeError) as exc:raise RuntimeError("Training checkpoint is malformed") from exc
        state_bytes=json.dumps(state,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")
        if not isinstance(state,dict) or sha256(state_bytes)!=record.get("sha256"):
            raise RuntimeError("Training checkpoint state hash is invalid")
        expected={"code_sha256":manifest["source"]["sha256"],"data_sha256":manifest["data_sha256"],"evaluation_sha256":manifest["evaluation_sha256"],"compatibility_sha256":manifest["compatibility_sha256"]}
        if any(state.get(key)!=digest for key,digest in expected.items()):raise RuntimeError("Training checkpoint differs from its pinned source, data or evaluation")
        artifact={"kind":"checkpoint","path":"output/checkpoint.json","sha256":sha256(raw),"size_bytes":len(raw)}
        self._release_active(value["execution_id"])
        return artifact
