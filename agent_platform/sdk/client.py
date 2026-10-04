"""Small standard-library API client shared by the project CLI and MCP server."""
import json, os, urllib.error, urllib.parse, urllib.request

class ApiClient:
    def __init__(self, base_url=None, *, timeout=15, session=None, csrf=None, origin=None):
        self.base_url = (base_url or os.environ.get("AGENT_PLATFORM_API", "http://127.0.0.1:8780")).rstrip("/")
        self.timeout, self.session, self.csrf = timeout, session, csrf
        # A cookie session is a browser-style client: it presents the CSRF token and the matching
        # Origin. Without a session no Origin is sent, so a plain CLI request stays a CLI request.
        self.origin = origin.rstrip("/") if (session and origin) else None

    @staticmethod
    def scope(workspace_id): return "/v1/workspaces/" + urllib.parse.quote(workspace_id, safe="")

    def call(self, method, path, body=None, *, headers=None):
        request_headers = {"Accept": "application/json"}
        if body is not None: request_headers["Content-Type"] = "application/json"
        if self.session: request_headers["Cookie"] = "__Host-ailab_session=" + self.session
        if self.csrf: request_headers["X-AI-Lab-CSRF"] = self.csrf
        if self.origin: request_headers["Origin"] = self.origin
        request_headers.update(headers or {})
        data = None if body is None else json.dumps(body, allow_nan=False).encode()
        request = urllib.request.Request(self.base_url + path, data=data, method=method, headers=request_headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read(8_000_001)
                if len(raw) > 8_000_000: raise RuntimeError("API response exceeded 8 MB limit")
                if not raw: return None
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read(4096).decode("utf-8", errors="replace")
            raise ApiError(exc.code, raw) from exc

    def member_claim(self, workspace_id):
        """Claim the oldest stage job assigned to this caller in this workspace, if any."""
        return self.call("POST", self.scope(workspace_id) + "/member-jobs/claim", {})

    def member_job(self, workspace_id, job_id):
        """Safe metadata for one member stage job (never a nonce check)."""
        return self.call("GET", self.scope(workspace_id) + "/member-jobs/" + urllib.parse.quote(job_id, safe=""))

    def member_heartbeat(self, workspace_id, job_id, nonce):
        """Renew the held lease and learn whether this stage was asked to stop."""
        return self.call("POST", self.scope(workspace_id) + "/member-jobs/" + urllib.parse.quote(job_id, safe="")
                         + "/heartbeat", {"nonce": nonce})

    def member_result(self, workspace_id, job_id, body):
        """Report exactly one frozen outcome for one held lease."""
        return self.call("POST", self.scope(workspace_id) + "/member-jobs/" + urllib.parse.quote(job_id, safe="")
                         + "/result", body)

    def download(self,path,*,limit=100_000_000):
        request_headers={"Accept":"application/octet-stream"}
        if self.session:request_headers["Cookie"]="__Host-ailab_session="+self.session
        if self.csrf:request_headers["X-AI-Lab-CSRF"]=self.csrf
        request=urllib.request.Request(self.base_url+path,method="GET",headers=request_headers)
        try:
            with urllib.request.urlopen(request,timeout=self.timeout) as response:
                raw=response.read(limit+1)
                if len(raw)>limit:raise RuntimeError("Artifact download exceeded configured size limit")
                return raw
        except urllib.error.HTTPError as exc:
            raw=exc.read(4096).decode("utf-8",errors="replace");raise ApiError(exc.code,raw) from exc

class ApiError(RuntimeError):
    def __init__(self, status, detail):
        super().__init__(f"API {status}: {detail}")
        self.status = status
