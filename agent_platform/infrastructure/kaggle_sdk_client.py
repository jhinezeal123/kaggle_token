"""Pinned Kaggle SDK boundary with explicit account credentials and finite I/O."""
from __future__ import annotations

import time
import multiprocessing
import importlib
import re
from typing import Any

KAGGLE_LOGS_BASE_URL = "https://www.kaggle.com/api/v1"
# The platform pins one reviewed distribution; the vendor package is never
# trusted from whatever happens to be importable in the current environment.
KAGGLESDK_REQUIRED_VERSION = "0.1.37"
_SDK_VERSION_PIN_MESSAGE = (
    "The pinned Kaggle SDK is required: install requirements-platform.txt "
    f"(kagglesdk=={KAGGLESDK_REQUIRED_VERSION}) in this project environment before any Kaggle attempt"
)
_SDK_MISMATCH_CATEGORY = "sdk_version_mismatch"
_VERSION_PATTERN = re.compile(r"[0-9]+(?:\.[0-9]+)*(?:[abrc][0-9]+|\.post[0-9]+|\.dev[0-9]+)?", re.ASCII)
_SAVE_FAILURE_STAGE = "save_kernel"
_SAVE_FAILURE_CATEGORIES = frozenset({"save_request_rejected", "save_response_unverified"})
_SAVE_FAILURE_FIELDS = frozenset({
    "error", "invalid_tags", "invalid_arguments", "invalid_competition_sources",
    "invalid_dataset_sources", "invalid_kernel_sources", "invalid_model_sources",
})


class KaggleResponseLimitError(RuntimeError):
    """Safe rejection for oversized, redirected or overdue SDK responses."""


class KaggleSdkVersionError(RuntimeError):
    """The installed kagglesdk distribution is not the pinned platform SDK."""


class KaggleSaveFailure(RuntimeError):
    """A save outcome whose safe provenance is a fixed allowlisted projection.

    Only a bounded category, the stage name and field names are retained;
    upstream text, response values, refs, notebook content, headers and
    arbitrary exception attributes are never carried.
    """

    def __init__(self, category: str, fields: tuple[str, ...] = ()) -> None:
        self.category = category if category in _SAVE_FAILURE_CATEGORIES else "save_failed_unclassified"
        self.fields = tuple(name for name in fields if name in _SAVE_FAILURE_FIELDS)
        super().__init__(f"Kaggle kernel save failed at a bounded stage ({self.category})")


def _installed_sdk_version() -> str:
    """Read a bounded version string from local metadata without importing the vendor package.

    Distribution metadata is filesystem text, so it is length-bounded first and
    then matched against a plain version shape; anything else is reported as
    unreadable rather than echoed.
    """
    import importlib.metadata
    try:
        value = importlib.metadata.version("kagglesdk")
    except importlib.metadata.PackageNotFoundError:
        return "not installed"
    if not isinstance(value, str) or len(value) > 64:
        return "unreadable version metadata"
    match = _VERSION_PATTERN.fullmatch(value)
    return match.group(0) if match else "unreadable version metadata"


def _assert_pinned_sdk() -> None:
    """Reject an unpinned vendor SDK before credentials, launch policy or any request.

    Only local distribution metadata is read: the vendor package is never
    imported here, so a missing or mismatched SDK fails as a static actionable
    error instead of surfacing later as an ambiguous attempt outcome.
    """
    installed = _installed_sdk_version()
    if installed == KAGGLESDK_REQUIRED_VERSION:
        return
    raise KaggleSdkVersionError(
        f"{_SDK_VERSION_PIN_MESSAGE}; installed kagglesdk distribution: {installed}")


def _lookup(mapping: Any, *names: str) -> Any:
    """Read the first present key from a vendor JSON projection.

    The kernels read endpoints answer in JSON field names (camelCase), while the
    generated request/response classes expose snake_case attributes. Accepting
    either keeps this adapter readable if the projection is adjusted upstream.
    """
    if not isinstance(mapping, dict):
        return None
    for name in names:
        if name in mapping:
            return mapping[name]
    return None


class KaggleSdkAccountClient:
    """A single-account client. Credentials are arguments, never process globals."""

    def __init__(self, username: str, api_token: str, *, connect_timeout: float = 3.0,
                 read_timeout: float = 12.0, operation_timeout: float = 20.0,
                 max_response_bytes: int = 4_000_000, client: Any | None = None,
                 _direct: bool = False) -> None:
        if not username or not api_token:
            raise ValueError("An explicitly verified Kaggle username and API token are required")
        if not (0 < connect_timeout <= 10 and 0 < read_timeout <= 30):
            raise ValueError("Kaggle request deadlines exceed the supported bound")
        if not (0 < operation_timeout <= 30) or not (1024 <= max_response_bytes <= 8_000_000):
            raise ValueError("Kaggle response limits exceed the supported bound")
        self.username = username
        self._timeout = (connect_timeout, read_timeout)
        self._operation_timeout = operation_timeout
        self._max_response_bytes = max_response_bytes
        self._closed = False
        self._direct = _direct or client is not None
        self._username = username
        self._api_token = api_token
        # An ordinary (non-direct) client is a pure request router: every
        # operation below hands off to the spawned child, and the child owns the
        # real vendor client and session. It therefore must not import the
        # vendor package or build a session here, because several coordinator
        # threads constructing clients concurrently would race the vendor
        # package's first import, which CPython aborts as an import deadlock
        # before any request is sent. Vendor objects exist only in the direct
        # path: the child process, or an explicitly injected offline seam.
        self._http = None
        self._raw_send = None
        if client is None:
            # The ordinary client and the request child both own the real
            # vendor transport, so the pinned distribution is verified here:
            # before any credential use, upstream request or launch-policy
            # reservation. The injected offline seam is exempt because it
            # never reaches the vendor package.
            _assert_pinned_sdk()
        if client is not None:
            # Test seam for offline request-contract tests.
            self._api = client
        elif _direct:
            from kagglesdk.kaggle_env import KaggleEnv
            from kagglesdk.kaggle_http_client import KaggleHttpClient
            from kagglesdk.kernels.services.kernels_api_service import KernelsApiClient

            http = KaggleHttpClient(env=KaggleEnv.PROD, username=username, api_token=api_token,
                                    user_agent="ailab-agent-platform/0.1")
            # Initialize with explicit credentials, then disable ambient proxy,
            # netrc, and environment authentication/settings before any request.
            http._init_session()
            http._session.trust_env = False
            raw_send=http._session.send
            http._session.send = _deadline_send(raw_send,self._timeout,
                                                operation_timeout,max_response_bytes)
            self._http = http
            self._raw_send=raw_send
            self._api = KernelsApiClient(http)
        else:
            self._api = None

    def save_kernel(self, request: dict[str, Any]) -> dict[str, Any]:
        self._ensure_open()
        if not self._direct:
            return self._in_child("save_kernel", (request,))
        return self._save_kernel(request)

    def identity(self) -> dict[str, Any]:
        """Introspect this exact OAuth credential; never trust registry labels."""
        self._ensure_open()
        if not self._direct:
            return self._in_child("identity", ())
        if self._http is None and callable(getattr(self._api, "identity", None)):
            return self._api.identity()
        return self._identity()

    def get_kernel(self, username: str, slug: str, version: int | None = None) -> dict[str, Any]:
        """Read one exact owner/slug, optionally pinned to a version label."""
        self._ensure_open()
        self._assert_owner(username)
        if not isinstance(slug, str) or not slug or "/" in slug or len(slug) > 64:
            raise ValueError("Kaggle kernel lookup requires the saved exact slug")
        if version is not None and (type(version) is not int or version < 1):
            raise ValueError("Kaggle kernel lookup version must be positive")
        if not self._direct:
            return self._in_child("get_kernel", (username, slug, version))
        return self._get_kernel(username, slug, version)

    def _rest_read(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        """Read one declared REST endpoint with this account's pinned credential.

        The kernels read operations are REST paths served under
        https://www.kaggle.com/api/v1 with GET and query parameters. The generated
        KaggleHttpClient cannot reach them: it always POSTs to
        https://api.kaggle.com/v1/{service}/{method} and ignores the endpoint each
        request declares, which is why every slug-keyed read answered HTTP 404
        while the hand-rolled session log stream on the same credential succeeded.
        This issues the request the endpoint actually declares, through the session
        that already carries the credential, so no new transport, dependency or
        credential path is introduced.
        """
        import json, requests
        # An injected offline seam may serve the same REST surface directly, so
        # request-contract tests never need a live vendor session (mirrors how
        # identity() delegates to an injected client).
        seam = getattr(self._api, "rest_get", None)
        if callable(seam):
            payload = seam(path, dict(params))
            if not isinstance(payload, dict):
                raise RuntimeError(f"Kaggle read {path} returned an unexpected payload shape")
            return payload
        url = f"{KAGGLE_LOGS_BASE_URL}{path}"
        request = requests.Request("GET", url, params=params,
                                   headers={"Accept": "application/json"})
        prepared = self._http._session.prepare_request(request)
        response = self._raw_send(prepared, allow_redirects=False, stream=True,
                                  timeout=self._timeout)
        try:
            if response.status_code >= 300:
                raise RuntimeError(
                    f"Kaggle read {path} returned HTTP {response.status_code}; the exact "
                    "attempt outcome may be ambiguous and must be reconciled before retrying")
            body = response.raw.read(self._max_response_bytes + 1, decode_content=True)
        finally:
            response.close()
        if len(body) > self._max_response_bytes:
            raise KaggleResponseLimitError("Kaggle read response exceeds the configured content bound")
        if not body:
            raise RuntimeError(f"Kaggle read {path} returned an empty payload")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            raise RuntimeError(f"Kaggle read {path} returned an unparsable payload") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"Kaggle read {path} returned an unexpected payload shape")
        return payload

    def _get_kernel(self, username: str, slug: str, version: int | None = None) -> dict[str, Any]:
        self._assert_owner(username)
        # The exact kernel read is the REST endpoint /api/v1/kernels/pull, which
        # accepts no version label: it answers for the current version, and the
        # pinned version is checked against it below. Supplying version_label here
        # is what made every lookup answer "Kernel version with label 'N' not found".
        payload = self._rest_read("/kernels/pull", {"user_name": username, "kernel_slug": slug})
        metadata = _lookup(payload, "metadata")
        blob = _lookup(payload, "blob")
        ref = _lookup(metadata, "ref")
        private = _lookup(metadata, "isPrivate", "is_private")
        current_version = _lookup(metadata, "currentVersionNumber", "current_version_number")
        source = _lookup(blob, "source")
        blob_slug = _lookup(blob, "slug")
        # The vendor projects `author` as a display name ("Cường Huỳnh Trung"), not
        # the account handle, so the owning account is taken from the canonical ref
        # and reported as `author` for callers that pin the owner.
        owner = ref.split("/", 1)[0] if isinstance(ref, str) and "/" in ref else ""
        if (not isinstance(metadata, dict) or not isinstance(blob, dict)
                or ref != f"{username}/{slug}" or owner != username
                or private is not True or type(current_version) is not int or current_version < 1
                or not isinstance(source, str) or not source or blob_slug not in {slug, ref}):
            raise RuntimeError("Kaggle exact kernel lookup returned incomplete or mismatched private metadata")
        if version is not None and current_version != version:
            raise RuntimeError("Kaggle exact kernel version differs from the pinned version")
        if len(source.encode("utf-8")) > 32_000_000:
            raise KaggleResponseLimitError("Kaggle kernel source exceeds the configured content bound")
        return {"ref": ref, "author": owner, "is_private": True,
                "version_number": current_version, "kernel_id": _lookup(metadata, "id"),
                "source": source}

    def _identity(self) -> dict[str, Any]:
        from kagglesdk.kaggle_client import KaggleClient
        from kagglesdk.kaggle_env import KaggleEnv
        from kagglesdk.security.types.oauth_service import IntrospectTokenRequest

        client = KaggleClient(env=KaggleEnv.PROD, username=self.username, api_token=self._api_token,
                              user_agent="ailab-agent-platform/0.1")
        http = client.http_client()
        http._init_session()
        http._session.trust_env = False
        http._session.send = _deadline_send(http._session.send, self._timeout,
                                            self._operation_timeout, self._max_response_bytes)
        try:
            request = IntrospectTokenRequest()
            request.token = self._api_token
            response = client.security.oauth_client.introspect_token(request)
            actual_username = getattr(response, "username", None)
            active = getattr(response, "active", False)
            if active is not True or not isinstance(actual_username, str) or not actual_username:
                raise RuntimeError("Kaggle credential identity was not active")
            return {"username": actual_username, "active": True}
        finally:
            http._session.close()

    def _save_kernel(self, request: dict[str, Any]) -> dict[str, Any]:
        from kagglesdk.kernels.types.kernels_api_service import ApiSaveKernelRequest
        from kagglesdk.kernels.types.kernels_enums import KernelExecutionType
        body = ApiSaveKernelRequest()
        for key, value in request.items():
            if key not in {"slug", "new_title", "text", "kernel_type", "language", "is_private", "enable_internet",
                           "enable_gpu", "enable_tpu", "machine_shape", "session_timeout_seconds",
                           "kernel_execution_type", "dataset_data_sources", "competition_data_sources",
                           "kernel_data_sources", "model_data_sources"}:
                raise ValueError("Unsupported field in Kaggle kernel request")
            if key in {"dataset_data_sources", "competition_data_sources", "kernel_data_sources", "model_data_sources"}:
                if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                    raise ValueError("Kaggle source attachments must be a list of version-pinned references")
                if value:
                    # Kaggle's save request source refs do not pin source versions.
                    # The deployment archive carries hash-pinned inputs instead.
                    raise ValueError("Unversioned Kaggle source attachments are refused; package approved inputs by hash")
            if key == "kernel_execution_type" and isinstance(value, str):
                try:
                    value = KernelExecutionType[value]
                except KeyError as exc:
                    raise ValueError("Unsupported Kaggle kernel execution mode") from exc
            setattr(body, key, value)
        if not body.slug.startswith(self.username + "/"):
            raise ValueError("Kaggle kernel slug must use the pinned account identity")
        response = self._api.save_kernel(body)
        result = _fields(response, ("ref", "url", "version_number", "kernel_id", "error",
                                    "invalid_tags",
                                    "invalid_arguments", "invalid_competition_sources",
                                    "invalid_dataset_sources", "invalid_kernel_sources",
                                    "invalid_model_sources"))
        if result.get("error") or any(result.get(key) for key in result if key.startswith("invalid_")):
            raise KaggleSaveFailure("save_request_rejected",
                                    tuple(name for name in result
                                          if name == "error" or name.startswith("invalid_")))
        if (result.get("ref") != body.slug or type(result.get("version_number")) is not int
                or result["version_number"] < 1):
            raise KaggleSaveFailure("save_response_unverified")
        return result

    def status(self, username: str, slug: str, version: int) -> dict[str, Any]:
        self._ensure_open()
        if not self._direct:
            return self._in_child("status", (username, slug, version))
        return self._status(username, slug, version)

    def session_logs(self, session_id: int) -> list[dict[str, Any]]:
        self._ensure_open()
        if type(session_id) is not int or session_id <= 0:
            raise ValueError("Kaggle log reads require the pinned positive session ID")
        if not self._direct:
            return self._in_child("session_logs", (session_id,))
        return self._session_logs(session_id)

    def _session_logs(self, session_id: int) -> list[dict[str, Any]]:
        import requests
        url=f"{KAGGLE_LOGS_BASE_URL}/kernels/sessions/{session_id}/logs/stream"
        request=requests.Request("GET",url,headers={"Accept":"application/json, text/event-stream"})
        prepared=self._http._session.prepare_request(request)
        response=self._raw_send(prepared,allow_redirects=False,stream=True,timeout=self._timeout)
        try:
            if response.status_code>=300:
                raise RuntimeError(f"Kaggle session log request returned HTTP {response.status_code}")
            content_type=response.headers.get("Content-Type","").lower()
            advertised=response.headers.get("Content-Length")
            if advertised and int(advertised)>1_000_000:
                raise KaggleResponseLimitError("Kaggle session log snapshot exceeds 1 MB")
            body=bytearray();started=time.monotonic();deadline=started+min(self._operation_timeout,3.0)
            if "event-stream" in content_type:
                try:response.raw._fp.fp.raw._sock.settimeout(min(self._timeout[1],1.0))
                except AttributeError:pass
                try:
                    # Small SSE records may be flushed without a 4 KiB frame;
                    # consume them promptly while the bounded child owns the
                    # hard operation deadline.
                    for chunk in response.iter_content(chunk_size=1):
                        if time.monotonic()>=deadline:break
                        if chunk:body.extend(chunk)
                        if len(body)>1_000_000:raise KaggleResponseLimitError("Kaggle session log stream exceeds 1 MB")
                except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
                    pass
                return _parse_session_logs(bytes(body),"text/event-stream")
            expected=int(advertised) if advertised else None
            try:
                for chunk in response.iter_content(chunk_size=64*1024):
                    if time.monotonic()>=deadline:
                        raise KaggleResponseLimitError("Kaggle session log snapshot exceeded its read window")
                    if not chunk:continue
                    body.extend(chunk)
                    if len(body)>1_000_000:raise KaggleResponseLimitError("Kaggle session log snapshot exceeds 1 MB")
                    if expected is not None and len(body)>=expected:break
            except requests.exceptions.ReadTimeout as exc:
                raise KaggleResponseLimitError("Kaggle session log snapshot did not finish within its read window") from exc
            if expected is not None and len(body)!=expected:
                raise KaggleResponseLimitError("Kaggle session log snapshot ended before its advertised length")
            return _parse_session_logs(bytes(body),content_type)
        finally:response.close()

    def _status(self, username: str, slug: str, version: int) -> dict[str, Any]:
        self._assert_owner(username)
        # /api/v1/kernels/status answers for the current version and rejects a
        # version label outright, so the pinned version is not sent here. Callers
        # that must pin a version read it through get_kernel first.
        payload = self._rest_read("/kernels/status", {"user_name": username, "kernel_slug": slug})
        status = _lookup(payload, "status")
        if not isinstance(status, str) or not status:
            raise RuntimeError("Kaggle exact status read omitted its kernel state")
        failure = _lookup(payload, "failureMessage", "failure_message")
        return {"status": status.upper(),
                "failure_message": failure if isinstance(failure, str) else ""}

    def output_page(self, username: str, slug: str, version: int,
                    page_token: str | None) -> dict[str, Any]:
        self._ensure_open()
        if not self._direct:
            return self._in_child("output_page", (username, slug, version, page_token))
        return self._output_page(username, slug, version, page_token)

    def download_output(self, url: str, *, max_bytes: int = 8_000_000) -> bytes:
        self._ensure_open()
        if type(max_bytes) is not int or not 1 <= max_bytes <= 100_000_000:
            raise ValueError("Kaggle output size is outside the supported bound")
        if not self._direct:
            return self._in_child("download_output", (url, max_bytes))
        return self._download_output(url, max_bytes)

    def _download_output(self, url: str, max_bytes: int) -> bytes:
        from urllib.parse import urlparse
        import requests
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in {"www.kaggle.com", "kaggle.com", "storage.googleapis.com", "www.kaggleusercontent.com"}:
            raise ValueError("Kaggle output URL is outside the approved HTTPS hosts")
        request = requests.Request("GET", url).prepare()
        response = self._http._session.send(request, allow_redirects=False, stream=True,
            timeout=self._timeout)
        try:
            if response.status_code >= 300:
                raise RuntimeError("Kaggle output download was not directly authorized")
            advertised = response.headers.get("Content-Length")
            if advertised and int(advertised) > max_bytes:
                raise KaggleResponseLimitError("Kaggle output exceeds the configured artifact byte limit")
            body=bytearray()
            for chunk in response.iter_content(chunk_size=64*1024):
                if not chunk:continue
                body.extend(chunk)
                if len(body)>max_bytes:raise KaggleResponseLimitError("Kaggle output exceeds the configured artifact byte limit")
            return bytes(body)
        finally:response.close()

    def _output_page(self, username: str, slug: str, version: int,
                     page_token: str | None) -> dict[str, Any]:
        self._assert_owner(username)
        # As with status, the output endpoint answers for the current version and
        # refuses a version label, so the caller's version pin is enforced by the
        # exact kernel read that precedes output collection.
        params = {"user_name": username, "kernel_slug": slug, "page_size": "100"}
        if page_token is not None:
            params["page_token"] = page_token
        payload = self._rest_read("/kernels/output", params)
        raw_files = _lookup(payload, "files")
        if raw_files is None:
            raw_files = []
        if not isinstance(raw_files, list) or len(raw_files) > 100:
            raise RuntimeError("Kaggle output page exceeded the file-count limit")
        files = []
        for item in raw_files:
            file_name = _lookup(item, "fileName", "file_name")
            url = _lookup(item, "url")
            if (not isinstance(file_name, str) or not isinstance(url, str)
                    or len(file_name) > 255 or len(url) > 2048):
                raise RuntimeError("Kaggle output page contained an invalid file record")
            files.append({"file_name": file_name, "url": url})
        log = _lookup(payload, "log")
        log_truncated = False
        if not isinstance(log, str):
            log = ""
        if len(log.encode("utf-8", errors="replace")) > 256_000:
            raw = log.encode("utf-8", errors="replace")[-256_000:]
            log = "\n[older provider log bytes omitted]\n" + raw.decode("utf-8", errors="replace")
            log_truncated = True
        next_token = _lookup(payload, "nextPageToken", "next_page_token")
        return {"files": files, "log": log, "log_truncated": log_truncated,
                "next_page_token": next_token if isinstance(next_token, str) else ""}

    def cancel_session(self, session_id: int) -> None:
        self._ensure_open()
        if not self._direct:
            self._in_child("cancel_session", (session_id,))
            return
        self._cancel_session(session_id)

    def _cancel_session(self, session_id: int) -> None:
        from kagglesdk.kernels.types.kernels_api_service import ApiCancelKernelSessionRequest
        if type(session_id) is not int or session_id <= 0:
            raise ValueError("Cancellation requires an exact positive Kaggle session ID")
        request = ApiCancelKernelSessionRequest()
        request.kernel_session_id = session_id
        self._api.cancel_kernel_session(request)

    def _assert_owner(self, username: str) -> None:
        if username != self.username:
            raise ValueError("Kaggle account identity does not match the saved attempt")

    def _ensure_open(self):
        if self._closed:
            raise RuntimeError("Kaggle account client is closed")

    def _in_child(self, method: str, args: tuple[Any, ...]):
        result = _bounded_child_call("agent_platform.infrastructure.kaggle_sdk_client:_sdk_child_call",
            (self._username, self._api_token, method, args, self._timeout,
             self._operation_timeout, self._max_response_bytes), self._operation_timeout)
        ok, value = result
        if not ok:
            if isinstance(value, dict):
                status = value.get("http_status")
                category = value.get("category")
                if type(status) is int and isinstance(category, str):
                    raise RuntimeError(
                        f"Kaggle {method} request returned HTTP {status} ({category}); "
                        "the exact attempt outcome may be ambiguous and must be reconciled before retrying"
                    )
                if category == _SDK_MISMATCH_CATEGORY:
                    raise RuntimeError(_SDK_VERSION_PIN_MESSAGE)
                if isinstance(category, str) and category in _SAVE_FAILURE_CATEGORIES \
                        and value.get("stage") == _SAVE_FAILURE_STAGE:
                    # Only fixed allowlisted names cross back: the child never
                    # returns upstream text, refs, notebooks or headers.
                    fields = [name for name in value.get("fields") or [] if name in _SAVE_FAILURE_FIELDS]
                    raise RuntimeError(
                        f"Kaggle {method} request failed at {_SAVE_FAILURE_STAGE} ({category}"
                        + (f"; fields: {', '.join(fields)}" if fields else "")
                        + "); no replay was attempted and this exact attempt must be reconciled before any retry"
                    )
            raise RuntimeError(f"Kaggle {method} request failed ({value}); reconcile this exact attempt before retrying")
        return value

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._http is not None and self._http._session is not None:
            self._http._session.close()


def _fields(value: Any, names: tuple[str, ...]) -> dict[str, Any]:
    result = {}
    for name in names:
        item = getattr(value, name, None)
        if item not in (None, "", [], {}):
            result[name] = item
    return result


def _parse_session_logs(body: bytes, content_type: str) -> list[dict[str, Any]]:
    """Decode the observed JSON replay and SSE representations without dedupe."""
    import json, math
    if not isinstance(body,bytes) or len(body)>1_000_000:
        raise KaggleResponseLimitError("Kaggle session log snapshot exceeds 1 MB")
    try:text=body.decode("utf-8")
    except UnicodeDecodeError as exc:raise RuntimeError("Kaggle session log snapshot is not UTF-8") from exc
    records=[]
    if "json" in content_type.lower():
        try:raw=json.loads(text)
        except ValueError as exc:raise RuntimeError("Kaggle session log JSON is malformed") from exc
        if not isinstance(raw,list) or len(raw)>2000:
            raise RuntimeError("Kaggle session log page is not a bounded record list")
        records=raw
    elif "event-stream" in content_type.lower():
        for line in text.splitlines(keepends=True):
            if not line.endswith(("\n","\r")):continue
            if not line.startswith("data:"):continue
            payload=line[5:].strip()
            try:records.append(json.loads(payload))
            except ValueError:records.append({"stream_name":"unknown","time":0.0,"data":payload})
            if len(records)>2000:raise RuntimeError("Kaggle session log page exceeds its record limit")
    else:
        raise RuntimeError("Kaggle session log response has an unsupported content type")
    safe=[];total=0
    for record in records:
        if not isinstance(record,dict):raise RuntimeError("Kaggle session log record is malformed")
        stream=record.get("stream_name");stamp=record.get("time");data=record.get("data")
        if (not isinstance(stream,str) or not stream or len(stream)>64
                or isinstance(stamp,bool) or not isinstance(stamp,(int,float)) or not math.isfinite(stamp)
                or not isinstance(data,str) or len(data.encode("utf-8"))>16_000):
            raise RuntimeError("Kaggle session log record exceeds its bounded shape")
        total+=len(data.encode("utf-8"))
        if total>1_000_000:raise KaggleResponseLimitError("Kaggle session log data exceeds 1 MB")
        safe.append({"stream_name":stream,"time":float(stamp),"data":data})
    return safe


def _deadline_send(send, timeout, operation_timeout, max_response_bytes):
    def bounded_send(request, **kwargs):
        import requests
        started = time.monotonic()
        deadline = started + operation_timeout
        from urllib3.util import Timeout
        kwargs["timeout"] = Timeout(connect=timeout[0], read=timeout[1], total=operation_timeout)
        kwargs["allow_redirects"] = False
        kwargs["stream"] = True
        response = send(request, **kwargs)
        try:
            if 300 <= response.status_code < 400:
                raise KaggleResponseLimitError("Kaggle response redirected; refusing unpinned authentication forwarding")
            advertised = response.headers.get("Content-Length")
            if advertised and int(advertised) > max_response_bytes:
                raise KaggleResponseLimitError("Kaggle response exceeds the configured byte limit")
            chunks=bytearray();total=0
            # The owning child process supplies the hard operation interrupt,
            # including a peer that drips headers/body indefinitely.
            try:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    remaining=deadline-time.monotonic()
                    if remaining <= 0:
                        raise KaggleResponseLimitError("Kaggle response exceeded the whole-operation deadline")
                    if not chunk:continue
                    total+=len(chunk)
                    if total>max_response_bytes:
                        raise KaggleResponseLimitError("Kaggle response exceeds the configured byte limit")
                    chunks.extend(chunk)
                    # requests' read timeout is an inactivity cap. Tighten the
                    # active socket after each chunk; an operation process still
                    # supplies the hard interrupt for headers or a stalled read.
                    try:
                        response.raw._fp.fp.raw._sock.settimeout(min(timeout[1], remaining))
                    except AttributeError:
                        pass
            except requests.RequestException as exc:
                raise KaggleResponseLimitError("Kaggle response read failed or exceeded its deadline") from exc
            response._content=bytes(chunks)
            response._content_consumed=True
            response.close()
            return response
        except BaseException:
            response.close()
            raise
    return bounded_send


def _sdk_child_call(username, api_token, method, args, timeout, operation_timeout, max_response_bytes):
    client = KaggleSdkAccountClient(username, api_token, connect_timeout=timeout[0], read_timeout=timeout[1],
                                    operation_timeout=operation_timeout, max_response_bytes=max_response_bytes,
                                    _direct=True)
    try:
        return getattr(client, "_" + method)(*args)
    finally:
        client.close()


def _child_entry(connection, target, args):
    try:
        module_name, function_name = target.split(":",1)
        function=getattr(importlib.import_module(module_name),function_name)
        connection.send((True,function(*args)))
    except BaseException as exc:
        # Exception messages can include upstream URLs/headers. Return only
        # a bounded status/category projection; never return exception text,
        # response bodies, headers, URLs or credential material.
        try:connection.send((False,_safe_failure(exc)))
        except Exception:pass
    finally:
        connection.close()


def _safe_failure(exc: BaseException) -> str | dict[str, Any]:
    if isinstance(exc, KaggleSaveFailure):
        # Fixed allowlisted projection across the process boundary: category,
        # stage and field names only, never values or upstream text.
        return {"category": exc.category, "stage": _SAVE_FAILURE_STAGE, "fields": sorted(exc.fields)}
    if isinstance(exc, KaggleSdkVersionError):
        return {"category": _SDK_MISMATCH_CATEGORY, "stage": "sdk_boundary"}
    response = getattr(exc, "response", None)
    candidates = (getattr(response, "status_code", None),
                  getattr(exc, "status_code", None), getattr(exc, "code", None))
    status = next((value for value in candidates
                   if type(value) is int and 100 <= value <= 599), None)
    if status is None:
        return type(exc).__name__ if type(exc).__name__ in {
            "HTTPError", "TimeoutError", "ValueError", "JSONDecodeError",
            "URLError", "RuntimeError", "HTTPException", "ConnectionError",
        } else "ProviderError"
    category = ("authentication_required" if status == 401 else
                "permission_denied" if status == 403 else
                "exact_resource_not_found" if status == 404 else
                "rate_limited" if status == 429 else
                "provider_unavailable" if status >= 500 else
                "request_rejected")
    return {"http_status": status, "category": category}


def _bounded_child_call(target: str, args: tuple[Any, ...], timeout: float):
    """Hard wall-clock deadline for SDK calls, including response headers/body."""
    if not (0 < timeout <= 30):
        raise ValueError("Kaggle operation deadline exceeds the supported bound")
    import os
    if os.name == 'nt':
        return _bounded_windows_child_call(target, args, timeout)
    ctx=multiprocessing.get_context("spawn")
    parent,child=ctx.Pipe(duplex=False)
    process=ctx.Process(target=_child_entry,args=(child,target,args),name="ailab-kaggle-request",daemon=True)
    deadline=time.monotonic()+timeout
    process.start();child.close()
    try:
        remaining=deadline-time.monotonic()
        if remaining<=0 or not parent.poll(remaining):
            if process.is_alive():
                process.terminate();process.join(timeout=1)
            if process.is_alive():
                process.kill();process.join(timeout=1)
            raise KaggleResponseLimitError("Kaggle request exceeded its whole-operation deadline; exact attempt outcome may be unknown")
        try:
            return parent.recv()
        except EOFError as exc:
            raise KaggleResponseLimitError("Kaggle request process exited without a response") from exc
    finally:
        parent.close()
        process.join(timeout=1)
        if process.is_alive():
            process.terminate();process.join(timeout=1)
        if process.is_alive():
            process.kill();process.join(timeout=1)
        process.close()


def _stdio_child_entry():
    """Private local worker protocol; credentials travel only through stdin."""
    import pickle, sys, contextlib, io
    output = sys.stdout.buffer
    try:
        target, args = pickle.load(sys.stdin.buffer)
        module_name, function_name = target.split(':', 1)
        with contextlib.redirect_stdout(io.StringIO()):
            function = getattr(importlib.import_module(module_name), function_name)
            result = (True, function(*args))
    except BaseException as exc:
        result = (False, _safe_failure(exc))
    pickle.dump(result, output, protocol=4)
    output.flush()


def _bounded_windows_child_call(target, args, timeout):
    """Hidden Windows worker avoids console startup hangs beneath stdio MCP.

    A dedicated module entry also avoids importing the MCP server in each
    worker. Keep the original process isolation and whole-operation deadline.
    """
    import os, pickle, subprocess, sys
    from pathlib import Path
    deadline = time.monotonic() + timeout
    # Bypass Windows' venv redirect launcher so kill() stops the actual worker,
    # rather than leaving its base-Python child alive after a deadline.
    executable = sys.executable
    environment = os.environ.copy()
    if sys.executable != sys._base_executable:
        executable = sys._base_executable
        environment['__PYVENV_LAUNCHER__'] = sys.executable
    process = subprocess.Popen(
        [executable, '-c',
         'from agent_platform.infrastructure.kaggle_sdk_client import _stdio_child_entry; _stdio_child_entry()'],
        cwd=Path(__file__).resolve().parents[2],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW, shell=False, env=environment)
    try:
        try:
            body, _ = process.communicate(pickle.dumps((target, args), protocol=4),
                                          timeout=max(0, deadline-time.monotonic()))
        except subprocess.TimeoutExpired as exc:
            process.kill(); process.communicate(timeout=1)
            raise KaggleResponseLimitError('Kaggle request exceeded its whole-operation deadline; exact attempt outcome may be unknown') from exc
        if process.returncode or not body:
            raise KaggleResponseLimitError('Kaggle request process exited without a response')
        return pickle.loads(body)
    finally:
        if process.poll() is None:
            process.kill(); process.wait(timeout=1)
        for stream in (process.stdin, process.stdout):
            if stream is not None: stream.close()
