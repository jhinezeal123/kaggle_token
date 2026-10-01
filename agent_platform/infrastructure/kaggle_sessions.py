"""Bounded, read-only active-session snapshot for one verified account cookie."""
from __future__ import annotations

import json
import http.client
from pathlib import Path
from typing import Any

from agent_platform.infrastructure.kaggle_sdk_client import _bounded_child_call

MAX_RESPONSE_BYTES = 256_000
MAX_SESSIONS = 100
SAFE_REFRESH_ERROR = "Kaggle account refresh failed; verify the registered token and exact web session, then retry"


def refresh_active_sessions(cookie_file: str | Path, expected_username: str) -> dict[str, Any]:
    """Perform one explicit, bounded read. GET/UI paths never call this function."""
    ok, value = _bounded_child_call(
        "agent_platform.infrastructure.kaggle_sessions._active_sessions_child",
        (str(cookie_file), expected_username), 8.0,
    )
    if not ok:
        raise RuntimeError(SAFE_REFRESH_ERROR)
    return value


def _active_sessions_child(cookie_file: str, expected_username: str) -> dict[str, Any]:
    import web_session
    path = Path(cookie_file).resolve(strict=True)
    if path.stat().st_size > 1_000_000:
        raise ValueError("Cookie file exceeds local bound")
    jar = web_session.cookie_jar(path)
    if web_session._session_username([{"name": c.name, "value": c.value} for c in jar]) != expected_username:
        raise ValueError("Cookie identity does not match the selected account")
    cookies=[]
    for cookie in jar:
        if not isinstance(cookie.name,str) or not isinstance(cookie.value,str) or any(ch in cookie.name+cookie.value for ch in "\r\n;"):
            raise ValueError("Cookie metadata is malformed")
        if cookie.value:
            cookies.append(f"{cookie.name}={cookie.value}")
    xsrf=next((c.value for c in jar if c.name=="XSRF-TOKEN" and c.value),None)
    if not xsrf:
        xsrf=next((c.value for c in jar if c.name=="CSRF-TOKEN" and c.value),None)
    if not xsrf:
        raise ValueError("Selected web session lacks its CSRF cookie")
    import urllib.parse
    body=b"{}"
    connection=http.client.HTTPSConnection("www.kaggle.com",443,timeout=3.0)
    try:
        connection.request("POST","/api/i/kernels.KernelsService/ListKernelSessions",body=body,
            headers={"Content-Type":"application/json","User-Agent":"ailab-agent-platform/0.1",
                     "Cookie":"; ".join(cookies),"X-XSRF-TOKEN":urllib.parse.unquote(xsrf)})
        response=connection.getresponse()
        raw=response.read(MAX_RESPONSE_BYTES+1)
        if len(raw)>MAX_RESPONSE_BYTES:
            raise ValueError("Kaggle active-session snapshot exceeds its response bound")
        if response.status!=200:
            raise RuntimeError("Kaggle active-session refresh was rejected")
    finally:
        connection.close()
    payload=json.loads(raw.decode("utf-8"))
    if not isinstance(payload,dict) or not isinstance(payload.get("sessions"),list):
        raise ValueError("Kaggle active-session response is malformed")
    raw_sessions=payload["sessions"]
    if len(raw_sessions)>MAX_SESSIONS:
        raise ValueError("Kaggle active-session count exceeds its bound")
    sessions=[]
    for item in raw_sessions:
        if not isinstance(item,dict):
            raise ValueError("Kaggle active-session record is malformed")
        kernel_id=item.get("kernelId");session_id=item.get("kernelRunId");version=item.get("versionNumber")
        if any(type(value) is not int or value<=0 for value in (kernel_id,session_id,version)):
            raise ValueError("Kaggle active-session identity is incomplete")
        kind=item.get("type");accelerator=item.get("accelerator");source=item.get("sourceType")
        sessions.append({"kernel_id":kernel_id,"session_id":session_id,"version":version,
            "type":kind if kind in {"BATCH","INTERACTIVE"} else "UNKNOWN",
            "accelerator":accelerator if accelerator in {"CPU","GPU","TPU"} else "UNKNOWN",
            "source_type":source if isinstance(source,str) and len(source)<=40 else "UNKNOWN",
            "observed_state":"LISTED_ACTIVE"})
    count=payload.get("totalCount",len(sessions))
    if type(count) is not int or count<len(sessions) or count>1_000_000:
        raise ValueError("Kaggle active-session count is invalid")
    return {"total_count":count,"sessions":sessions}
