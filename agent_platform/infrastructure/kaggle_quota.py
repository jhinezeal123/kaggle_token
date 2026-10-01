"""Bounded, explicit quota snapshot from one registered web-session cookie."""
from __future__ import annotations

import json
import math
import urllib.parse
import urllib.request
import urllib.error
from pathlib import Path

from agent_platform.infrastructure.kaggle_sdk_client import _bounded_child_call


def refresh_quota(cookie_file: str | Path, expected_username: str) -> dict:
    """Read accelerator quota in a killable child; never return raw Kaggle JSON."""
    ok, result = _bounded_child_call(
        "agent_platform.infrastructure.kaggle_quota:_quota_child",
        (str(cookie_file), expected_username), 8.0,
    )
    if not ok:
        if isinstance(result, dict) and type(result.get("http_status")) is int:
            category = result.get("category") if isinstance(result.get("category"), str) else "provider_error"
            raise RuntimeError(f"Kaggle quota refresh returned HTTP {result['http_status']} ({category}); verify the registered web-session and retry")
        safe_kind=result if isinstance(result,str) and result in {"HTTPError","TimeoutError","ValueError","JSONDecodeError","URLError","RuntimeError","HTTPException"} else "ProviderError"
        raise RuntimeError(f"Kaggle quota refresh failed ({safe_kind}); verify the registered web-session and retry")
    if isinstance(result,dict) and type(result.get("http_status")) is int:
        raise RuntimeError(f"Kaggle quota refresh was rejected (HTTP {result['http_status']}); verify the registered web-session and retry")
    return result


def _quota_child(cookie_file: str, expected_username: str) -> dict:
    from web_session import _session_username

    path = Path(cookie_file).resolve(strict=True)
    if path.stat().st_size > 1_000_000:
        raise ValueError("Session file exceeded the local size limit")
    record = json.loads(path.read_text(encoding="utf-8"))
    cookies = record.get("cookies") if isinstance(record, dict) else None
    if not isinstance(cookies, list) or _session_username(cookies) != expected_username:
        raise ValueError("Session identity mismatch")
    values = [item for item in cookies if isinstance(item, dict)]
    if any(not isinstance(item.get("name"),str) or not isinstance(item.get("value"),str)
           or any(ch in item["name"]+item["value"] for ch in "\r\n;") for item in values):
        raise ValueError("Session file contains invalid cookie metadata")
    cookie_header = "; ".join(f"{item['name']}={item['value']}" for item in values
                                if isinstance(item.get("name"), str) and isinstance(item.get("value"), str)
                                and item["value"])
    xsrf = next((item.get("value") for item in values
                 if item.get("name") == "XSRF-TOKEN" and item.get("value")), None)
    if not xsrf:
        xsrf = next((item.get("value") for item in values
                     if item.get("name") == "CSRF-TOKEN" and item.get("value")), None)
    headers = {"Content-Type": "application/json", "User-Agent": "ailab-agent-platform/0.1"}
    if cookie_header:
        headers["Cookie"] = cookie_header
    if xsrf:
        headers["X-XSRF-TOKEN"] = urllib.parse.unquote(xsrf)
    request = urllib.request.Request(
        "https://www.kaggle.com/api/i/kernels.KernelsService/GetAcceleratorQuotaStatistics",
        data=b"{}", headers=headers, method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        response_context=opener.open(request, timeout=4.0)
    except urllib.error.HTTPError as exc:
        return {"http_status":int(exc.code)}
    with response_context as response:
        if response.status != 200:
            raise RuntimeError("Quota endpoint rejected this account session")
        raw = response.read(128_001)
        if len(raw) > 128_000:
            raise ValueError("Quota response exceeded the size limit")
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Quota response has an invalid shape")
    result = {}
    for kind, key in (("gpu", "gpuQuota"), ("tpu", "tpuQuota")):
        item = payload.get(key)
        if not isinstance(item, dict):
            continue
        used = _hours(item.get("timeUsed"))
        total = _hours(item.get("totalTimeAllowed"))
        if used is None or total is None or total <= 0:
            continue
        result[kind] = {"used_h": round(used, 2), "remaining_h": round(max(0.0, total-used), 2),
                        "total_h": round(total, 2)}
    if not result:
        raise ValueError("Quota response contained no supported accelerator totals")
    return result


def _hours(value) -> float | None:
    try:
        seconds = float(str(value).removesuffix("s"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0 or seconds > 10**10:
        return None
    return seconds / 3600.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
