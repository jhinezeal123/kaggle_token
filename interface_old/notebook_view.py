"""Exact Kaggle session and output reads retained for legacy tools."""
from __future__ import annotations
import json, os, re
from pathlib import Path, PurePosixPath
from typing import Any


_ACTIVE_STATUSES = frozenset({
    "QUEUED", "STARTING", "RUNNING", "NEW_SCRIPT", "CANCEL_REQUESTED", "CANCEL_ACKNOWLEDGED"})


_TERMINAL_STATUSES = frozenset({
    "COMPLETE", "COMPLETED", "SUCCEEDED", "FAILED", "ERROR", "CANCELLED", "CANCELED", "TIMED_OUT"})


_SUCCESS_STATUSES = frozenset({"COMPLETE", "COMPLETED", "SUCCEEDED"})


_RECOGNIZED_STATUSES = _ACTIVE_STATUSES | _TERMINAL_STATUSES


def _project_exact_output_files(raw_files: Any,kernel_id: int,session_id: int) -> list[dict[str,Any]]:
    if not isinstance(raw_files,list) or len(raw_files)>1000:
        raise RuntimeError("Kaggle exact-session output listing is malformed or exceeds its bound")
    files=[]
    for item in raw_files:
        if not isinstance(item,dict):raise RuntimeError("Kaggle output listing contains a malformed record")
        if item.get("kernelId")!=kernel_id or item.get("kernelSessionId")!=session_id:
            raise RuntimeError("Kaggle output file is not bound to the exact verified session")
        path=item.get("fullPath")
        if not isinstance(path,str) or not path or len(path)>1024:
            raise RuntimeError("Kaggle exact-session output path is invalid")
        path_parts=PurePosixPath(path.replace("\\","/")).parts
        try:output_at=path_parts.index("ailab_bundle")
        except ValueError:continue
        if output_at+1>=len(path_parts) or path_parts[output_at+1]!="output":continue
        output_parts=path_parts[output_at+1:]
        if not output_parts or any(part in {".",".."} for part in output_parts):
            raise RuntimeError("Kaggle exact-session output path traverses outside the output directory")
        name=item.get("name");url=item.get("downloadUrl");size=item.get("contentLength")
        if (not isinstance(name,str) or not name or len(name)>255 or PurePosixPath(path.replace("\\","/")).name!=name
                or not isinstance(url,str) or len(url)>2048 or type(size) is not int or size<0 or size>100_000_000):
            raise RuntimeError("Kaggle exact-session output metadata is invalid")
        files.append({"name":name,"full_path":path,"url":url,"size":size,
                      "file_type":item.get("fileType") if isinstance(item.get("fileType"),str) else ""})
    return files


def _safe_output_path(bundle: Path,relative: str,*,create_parent: bool=False) -> Path:
    def linked(path: Path) -> bool:
        junction=getattr(path,"is_junction",None)
        return path.is_symlink() or (callable(junction) and junction())
    root=bundle.resolve();parts=PurePosixPath(relative).parts
    if not parts or parts[0]!="output" or any(part in {".",".."} for part in parts):
        raise ValueError("Kaggle artifact path is outside the declared output directory")
    output=root/"output"
    if linked(output):raise ValueError("Bundle output directory cannot be a symlink or junction")
    if create_parent:output.mkdir(exist_ok=True)
    if output.exists() and output.resolve().parent!=root:
        raise ValueError("Bundle output directory resolves outside its pinned bundle")
    current=output
    for part in parts[1:-1]:
        current=current/part
        if linked(current):raise ValueError("Nested output directories cannot be symlinks or junctions")
        if create_parent:current.mkdir(exist_ok=True)
        if current.exists() and (not current.is_dir() or output.resolve() not in current.resolve().parents):
            raise ValueError("Nested output directory resolves outside the pinned output root")
    target=current/parts[-1]
    if linked(target):raise ValueError("Output artifact cannot replace or follow a symlink or junction")
    if target.exists() and output.resolve() not in target.resolve().parents:
        raise ValueError("Output artifact resolves outside the pinned output root")
    return target


def _resolve_exact_session(cookie_file, username, slug, version, include_view=False):
    import sys
    for parent in Path(cookie_file).resolve().parents:
        if (parent/"web_session.py").is_file():
            if str(parent) not in sys.path:sys.path.insert(0,str(parent))
            break
    import web_session
    if web_session.identify_user(cookie_file)!=username:
        raise RuntimeError("Selected web-session belongs to a different pinned Kaggle account")
    if not isinstance(slug,str) or slug.split("/",1)[0]!=username or slug.count("/")!=1:
        raise RuntimeError("Exact Kaggle owner/ref is malformed")
    owner,kernel_slug=slug.split("/",1)
    view=_api_i_read(cookie_file,web_session,"kernels.LegacyKernelsService/GetKernelViewModel",
        {"authorUserName":owner,"kernelSlug":kernel_slug,"tab":"output"})
    kernel=view.get("kernel") if isinstance(view,dict) else None
    kernel_id=kernel.get("id") if isinstance(kernel,dict) else None
    if type(kernel_id) is not int or kernel_id<=0:
        raise RuntimeError("Kaggle exact kernel view omitted its owner-bound ID")
    count=view.get("totalVersionCount",1)
    if type(count) is not int or count<1 or count>200:
        raise RuntimeError("Kaggle kernel version history exceeds the bounded exact lookup")
    response=_api_i_read(cookie_file,web_session,"kernels.KernelsService/ListKernelVersions",
        {"kernelId":kernel_id,"sortOption":"VERSION_ID","pageSize":count})
    items=response.get("items") if isinstance(response,dict) else None
    if not isinstance(items,list) or len(items)>200:
        raise RuntimeError("Kaggle exact version history is malformed or exceeds its bound")
    matches=[]
    for item in items:
        ver=item.get("version") if isinstance(item,dict) else None
        run=item.get("run") if isinstance(item,dict) else None
        if isinstance(ver,dict) and ver.get("versionNumber")==version:
            if (type(ver.get("id")) is not int or ver["id"]<=0 or not isinstance(run,dict)
                    or type(run.get("id")) is not int or run["id"]<=0
                    or run.get("kernelId",kernel_id)!=kernel_id):
                raise RuntimeError("Kaggle exact version history lacks its matching kernel session")
            matches.append({"kernel_id":kernel_id,"kernel_version_number":version,
                "script_version_id":ver["id"],"kernel_session_id":run["id"],"status":_status_name(run.get("status"))})
    if len(matches)!=1:raise RuntimeError("Kaggle history did not resolve exactly one requested version")
    if include_view:matches[0]["_view"]=view
    return matches[0]


def _read_exact_remote_view(cookie_file,username,exact_ref,version,expected_kernel_id=None):
    """Read one cookie-authenticated kernel version and its matching session/output metadata."""
    import sys
    for parent in Path(cookie_file).resolve().parents:
        if (parent/"web_session.py").is_file():
            if str(parent) not in sys.path:sys.path.insert(0,str(parent))
            break
    import web_session
    if not isinstance(exact_ref,str) or exact_ref.split("/",1)[0]!=username or exact_ref.count("/")!=1:
        raise RuntimeError("Exact Kaggle owner/ref is malformed")
    owner,slug=exact_ref.split("/",1)
    resolved=_resolve_exact_session(cookie_file,username,exact_ref,version,include_view=True)
    if (not isinstance(resolved,dict) or resolved.get("kernel_version_number")!=version
            or type(resolved.get("kernel_id")) is not int or resolved["kernel_id"]<=0
            or type(resolved.get("script_version_id")) is not int or resolved["script_version_id"]<=0
            or type(resolved.get("kernel_session_id")) is not int or resolved["kernel_session_id"]<=0
            or (expected_kernel_id is not None and resolved["kernel_id"]!=expected_kernel_id)):
        raise RuntimeError("Kaggle history did not resolve the exact pinned kernel version and session")
    view=resolved.pop("_view")
    kernel=view.get("kernel") if isinstance(view,dict) else None
    run=view.get("kernelRun") if isinstance(view,dict) else None
    if (not isinstance(kernel,dict) or not isinstance(run,dict)
            or type(kernel.get("id")) is not int or kernel["id"]!=resolved["kernel_id"]
            or not isinstance(kernel.get("author"),dict) or kernel["author"].get("userName")!=username
            or kernel.get("isPrivate") is not True
            or kernel.get("slug") not in {slug,exact_ref}
            or type(view.get("currentVersionNumber")) is not int or view["currentVersionNumber"]!=version
            or type(run.get("id")) is not int or run["id"]!=resolved["kernel_session_id"]
            or type(run.get("kernelId")) is not int or run["kernelId"]!=resolved["kernel_id"]
            or type(run.get("kernelVersionNumber")) is not int or run["kernelVersionNumber"]!=version):
        raise RuntimeError("Kaggle output view does not match the exact pinned owner, version, kernel, and session")
    view_status=_status_name(run.get("status"))
    history_status=_status_name(resolved.get("status"))
    if not isinstance(view_status,str) or not isinstance(history_status,str):
        raise RuntimeError("Kaggle exact version history is missing its status evidence")
    try:
        status_response=_api_i_read(cookie_file,web_session,"kernels.KernelsService/GetKernelStatus",
            {"kernelSessionId":resolved["kernel_session_id"],"existingStatus":0})
        status=_status_name(status_response.get("status") if isinstance(status_response,dict) else None)
    except RuntimeError as exc:
        # An observed 404 from the exact session endpoint may be replaced only
        # by matching terminal status in the exact current view and version history.
        terminal={"COMPLETE","FAILED","CANCELLED","CANCELED","ERROR","TIMED_OUT"}
        if ("HTTP 404" not in str(exc) or history_status not in terminal
                or view_status!=history_status):
            raise
        status=history_status
    if not isinstance(status,str):
        raise RuntimeError("Kaggle exact session status is unavailable")
    terminal=_TERMINAL_STATUSES
    if ((status in terminal) != (history_status in terminal)
            or (status in terminal and status!=history_status)
            or ((view_status in terminal) != (history_status in terminal))
            or (view_status in terminal and view_status!=history_status)):
        raise RuntimeError("Kaggle exact status, view, and version history disagree")
    files=_project_exact_output_files(view.get("outputFiles") or [],resolved["kernel_id"],resolved["kernel_session_id"])
    return {"kernel_id":resolved["kernel_id"],"script_version_id":resolved["script_version_id"],
            "kernel_session_id":resolved["kernel_session_id"],"version":version,
            "status":status,"history_status":history_status,"files":files}


def _status_name(value):
    if isinstance(value,dict):value=value.get("name")
    return value.upper() if isinstance(value,str) else None


def _api_i_read(cookie_file,web_session,method,body):
    import urllib.request
    import urllib.error
    import urllib.parse
    jar=web_session.cookie_jar(cookie_file)
    class RejectRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*_args,**_kwargs):return None
    opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar),RejectRedirect)
    xsrf=next((cookie.value for name in ("XSRF-TOKEN","CSRF-TOKEN")
               for cookie in jar if cookie.name==name and cookie.value),None)
    if not xsrf:raise RuntimeError("The selected Kaggle web session lacks its required CSRF token")
    request=urllib.request.Request("https://www.kaggle.com/api/i/"+method,
        data=json.dumps(body,separators=(",",":"),allow_nan=False).encode("utf-8"),method="POST",
        headers={"User-Agent":"Mozilla/5.0","X-XSRF-TOKEN":urllib.parse.unquote(xsrf),
                 "Content-Type":"application/json"})
    try:
        with opener.open(request,timeout=3) as response:raw=response.read(8_000_001)
    except urllib.error.HTTPError as exc:raise RuntimeError(f"Kaggle {method} exact read returned HTTP {exc.code}") from None
    if len(raw)>8_000_000:raise RuntimeError("Kaggle exact read exceeded the response byte bound")
    try:value=json.loads(raw.decode("utf-8"))
    except (UnicodeError,ValueError) as exc:raise RuntimeError("Kaggle exact read returned malformed JSON") from exc
    if not isinstance(value,dict):raise RuntimeError("Kaggle exact read returned a non-object response")
    return value
