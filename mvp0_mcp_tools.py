"""Additive workbench tools. Resolve credentials internally; return safe identities only."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlsplit
import kaggle_pool as pool
from agent_platform.infrastructure.kaggle_sdk_client import KaggleSdkAccountClient, _assert_pinned_sdk
from agent_platform.infrastructure.kaggle_notebook_env import (
    _resolve_exact_session, _read_exact_remote_view, _safe_output_path,
    _RECOGNIZED_STATUSES, _SUCCESS_STATUSES)


def _selected(account):
    _assert_pinned_sdk()
    selected = pool._account(account)
    if not selected['username']:
        raise ValueError('Selected account has no verified username')
    return selected


def _identity(selected, kernel_ref, version, expected=None, outputs=False):
    if type(version) is not int or version < 1:
        raise ValueError('Positive exact notebook version required')
    view = (_read_exact_remote_view(selected['cookie_file'], selected['username'], kernel_ref, version)
            if outputs else _resolve_exact_session(selected['cookie_file'], selected['username'], kernel_ref, version))
    status = view['status']
    if status not in _RECOGNIZED_STATUSES:
        raise RuntimeError('Unrecognized remote status; outcome UNKNOWN')
    identity = {'account': selected['account'], 'username': selected['username'], 'kernel_ref': kernel_ref,
                'version': version, 'kernel_id': view['kernel_id'], 'script_version_id': view['script_version_id'],
                'session_id': view['kernel_session_id'], 'status': status,
                'observed_at': datetime.now(timezone.utc).isoformat()}
    for key, value in (expected or {}).items():
        if value is not None and identity.get(key) != value:
            raise RuntimeError('Pinned remote identity mismatch: ' + key)
    return identity, view


def inspect_run(account, kernel_ref, version, expected_session_id=None, expected_kernel_id=None, expected_script_version_id=None):
    selected = _selected(account)
    identity, _ = _identity(selected, kernel_ref, version,
                            {'session_id': expected_session_id, 'kernel_id': expected_kernel_id,
                             'script_version_id': expected_script_version_id})
    status = pool._session_status_single(account, identity['session_id'])
    if isinstance(status, dict):
        status = status.get('name')
    if isinstance(status, str) and status.upper() in _RECOGNIZED_STATUSES:
        # Never downgrade a terminal history to active/contradictory status.
        from agent_platform.infrastructure.kaggle_notebook_env import _TERMINAL_STATUSES
        status = status.upper()
        if identity['status'] in _TERMINAL_STATUSES and status != identity['status']:
            raise RuntimeError('Exact session status contradicts version history')
        identity['status'] = status
    return identity


def logs_snapshot(account, kernel_session_id):
    if type(kernel_session_id) is not int or kernel_session_id < 1:
        raise ValueError('Positive pinned session ID required')
    selected = _selected(account)
    client = KaggleSdkAccountClient(selected['username'], selected['token'])
    try:
        records = client.session_logs(kernel_session_id)
        if not isinstance(records, list) or any(not isinstance(r, dict) or not isinstance(r.get('data'), str) for r in records):
            raise RuntimeError('Malformed structured session log snapshot')
        return {'session_id': kernel_session_id, 'records': records, 'truncated': False,
                'observed_at': datetime.now(timezone.utc).isoformat()}
    finally:
        client.close()


def reconcile_run(account, kernel_ref, notebook_sha256):
    selected = _selected(account)
    if not re.fullmatch('[0-9a-f]{64}',notebook_sha256):
        raise ValueError('Submission notebook SHA256 required')
    owner,slug = kernel_ref.split('/',1)
    if owner != selected['username'] or not re.fullmatch('ailab-[0-9a-f]{32}',slug):
        raise ValueError('Expected unique workbench notebook owned by selected account')
    client = KaggleSdkAccountClient(selected['username'], selected['token'])
    try:
        remote = client.get_kernel(owner,slug)
        # A new UUID notebook has exactly one allowed submission. Never guess latest version.
        if remote['version_number'] != 1 or hashlib.sha256(remote['source'].encode('utf-8')).hexdigest() != notebook_sha256:
            raise RuntimeError('Remote version/source does not match the unique durable submit intent')
        identity,_ = _identity(selected,kernel_ref,1)
        if remote['kernel_id'] != identity['kernel_id']:
            raise RuntimeError('Remote kernel identity mismatch')
        return identity
    finally:
        client.close()


def launch_readiness(account, competition_slug, kernel_ref):
    """Read rules/access/data availability and quota; never join or accept rules."""
    selected = _selected(account)
    if not re.fullmatch('[a-z0-9-]+',competition_slug) or not re.fullmatch(re.escape(selected['username'])+'/ailab-[0-9a-f]{32}',kernel_ref):
        raise ValueError('Invalid selected competition/notebook reference')
    if pool.web_session.identify_user(selected['cookie_file']) != selected['username']:
        raise RuntimeError('Cookie identity differs from selected account')
    from kagglesdk.kaggle_http_client import KaggleHttpClient
    from kagglesdk.kaggle_env import KaggleEnv
    from kagglesdk.competitions.services.competition_api_service import CompetitionApiClient
    from kagglesdk.competitions.types.competition_api_service import ApiGetCompetitionRequest,ApiListDataFilesRequest
    from kagglesdk.security.services.oauth_service import OAuthClient
    from kagglesdk.security.types.oauth_service import IntrospectTokenRequest
    http = KaggleHttpClient(env=KaggleEnv.LOCAL,api_token=selected['token'],verbose=False)
    http._init_session()
    original_send = http._session.send
    def bounded_send(request, **kwargs):
        kwargs['timeout'] = (5,20)
        return original_send(request,**kwargs)
    http._session.send = bounded_send
    try:
        identity_request = IntrospectTokenRequest()
        identity_request.token = selected['token']
        identity = OAuthClient(http).introspect_token(identity_request)
        if identity.active is not True or identity.username != selected['username']:
            raise RuntimeError('Token identity differs from selected account')
        api = CompetitionApiClient(http)
        request = ApiGetCompetitionRequest()
        request.competition_name = competition_slug
        response = api.get_competition(request)
        competition = type(response).to_dict(response)
        files_request = ApiListDataFilesRequest()
        files_request.competition_name = competition_slug
        files_request.page_size = 1
        files_response = api.list_data_files(files_request)
        available = bool(type(files_response).to_dict(files_response).get('files'))
    finally:
        http._session.close()
    competition_id = competition.get('id')
    client = pool._client_for(account)
    status,access_response = client.call('competitions.CompetitionService/CheckCompetitionsAccess',{'competitionIds':[competition_id]},timeout=20)
    access = access_response.get('access',{}).get(str(competition_id),{}) if status == 200 else {}
    status,view = client.call('competitions.CompetitionService/GetCompetition',{'competitionId':competition_id,'readMask':'id,competitionName,hasScripts,rulesRequired'},timeout=20)
    details = view.get('competition',view) if status == 200 and isinstance(view,dict) else {}
    quota = pool._quota_for(account)
    sessions = pool.running_sessions(account)
    owner,slug = kernel_ref.split('/',1)
    absent_status,_ = client.call('kernels.LegacyKernelsService/GetKernelViewModel',
                                  {'authorUserName':owner,'kernelSlug':slug,'tab':'output'},timeout=20)
    new_ref = absent_status == 404
    canonical_ref = competition.get('ref','')
    parsed_ref = urlsplit(canonical_ref)
    ref_matches = (parsed_ref.hostname == 'www.kaggle.com' and parsed_ref.path.rstrip('/') == '/competitions/'+competition_slug)
    eligible = (ref_matches and details.get('id') == competition_id and details.get('competitionName') == competition_slug
                and competition.get('userHasEntered') is True
                and access.get('hasAcceptedRules') is True and access.get('canParticipate') is True
                and access.get('canView') is True and details.get('hasScripts') is True and available
                and quota.get('gpu',{}).get('remaining_h',0) > 0 and sessions.get('total_count') == 0 and new_ref)
    return {'account':selected['account'],'username':selected['username'],'competition_slug':competition_slug,
            'competition_id':competition_id,'eligible':eligible,
            'reason':'Rules accepted; participation, notebook support and data access verified' if eligible else 'Rules/access/notebook support/GPU quota or empty-session gate unverified',
            'access':access,'user_has_entered':competition.get('userHasEntered'),
            'has_scripts':details.get('hasScripts'),'data_files_available':available,
            'new_notebook_ref':new_ref,
            'quota':quota,'active_session_count':sessions.get('total_count'),
            'mount_verified':False,'observed_at':datetime.now(timezone.utc).isoformat()}




def register_mvp0_tools(mcp):
    @mcp.tool()
    def workbench_monitor_snapshot(account: str, pinned_identity: dict) -> dict:
        """Read exact-session status and bounded ordered logs; never submit or cancel."""
        selected = _selected(account)
        keys = ('account','username','kernel_ref','version','kernel_id','script_version_id','session_id')
        if any(key not in pinned_identity for key in keys):
            raise ValueError('Complete pinned identity required for monitoring')
        if selected['account'] != pinned_identity['account'] or selected['username'] != pinned_identity['username']:
            raise ValueError('Pinned monitor account mismatch')
        expected = {key:pinned_identity[key] for key in keys if key != 'version'}
        before,view = _identity(selected,pinned_identity['kernel_ref'],pinned_identity['version'],expected,outputs=True)
        terminal = before['status'] in {'COMPLETE','COMPLETED','SUCCEEDED','FAILED','ERROR','CANCELLED','CANCELED','TIMED_OUT'}
        client = KaggleSdkAccountClient(selected['username'],selected['token'])
        runner_log = None
        try:
            if terminal:
                page = client.output_page(selected['username'],pinned_identity['kernel_ref'].split('/')[1],pinned_identity['version'],None)
                records = json.loads(page['log']) if page['log'] else []
                complete = not page['log_truncated'] and bool(records)
                if before['status'] in _SUCCESS_STATUSES:
                    log_file = next((item for item in view['files'] if item['full_path'] == 'ailab_bundle/output/runner.log'),None)
                    if log_file is None or not 0 < log_file['size'] <= 1_000_000:
                        raise RuntimeError('Terminal runner log unavailable within bounds')
                    raw = client.download_output(log_file['url'],max_bytes=log_file['size'])
                    if len(raw) != log_file['size']:
                        raise RuntimeError('Runner log size differs from exact manifest')
                    runner_log = raw.decode('utf-8')
                    replay_metrics = [line for record in records for line in record.get('data','').splitlines() if line.startswith('AILAB_METRIC ')]
                    file_metrics = [line for line in runner_log.splitlines() if line.startswith('AILAB_METRIC ')]
                    marker = 'AILAB_COMPLETE '+pinned_identity['kernel_ref'].split('/')[1].removeprefix('ailab-')
                    complete = complete and replay_metrics == file_metrics and marker in runner_log.splitlines()
            else:
                records = client.session_logs(pinned_identity['session_id'])
                complete = False  # A live SSE window can be only a replay prefix.
            if not isinstance(records,list) or len(records)>5000:
                raise RuntimeError('Monitor log exceeded record bounds')
            safe=[];size=0
            import math
            for record in records:
                if not isinstance(record,dict):raise RuntimeError('Malformed monitor log record')
                stream=record.get('stream_name'); stamp=record.get('time'); data=record.get('data')
                if (not isinstance(stream,str) or len(stream)>64 or not isinstance(data,str)
                        or type(stamp) not in (int,float) or not math.isfinite(stamp)):
                    raise RuntimeError('Malformed monitor log fields')
                encoded=data.encode('utf-8');size+=len(encoded)
                if len(encoded)>65536 or size>1_000_000:
                    raise RuntimeError('Monitor log exceeded byte bounds')
                safe.append({'stream_name':stream,'time':float(stamp),'data':data})
            after,_ = _identity(selected,pinned_identity['kernel_ref'],pinned_identity['version'],expected)
            if terminal and after['status'] != before['status']:
                raise RuntimeError('Terminal monitor status changed during read')
            return {'identity':after,'records':safe,'complete':complete,'truncated': bool(terminal and not complete),
                    'terminal':terminal,'source':'terminal_rest' if terminal else 'session_stream',
                    'runner_log':runner_log,'observed_at':datetime.now(timezone.utc).isoformat()}
        finally:
            client.close()

    @mcp.tool()
    def workbench_account_idle(account: str) -> dict:
        """Read only: verify selected cookie identity and all active Kaggle sessions."""
        selected = _selected(account)
        if pool.web_session.identify_user(selected['cookie_file']) != selected['username']:
            raise RuntimeError('Cookie identity differs from selected account')
        data = pool.active_sessions_core(account)
        sessions = data.get('sessions', [])
        count = data.get('totalCount', len(sessions) if isinstance(sessions,list) else None)
        if not isinstance(sessions,list) or type(count) is not int or count < len(sessions):
            raise RuntimeError('Active session response is unverified')
        return {'account':selected['account'],'username':selected['username'],
                'active_session_count':count,'idle':count == 0 and not sessions,
                'observed_at':datetime.now(timezone.utc).isoformat()}

    @mcp.tool()
    def workbench_launch_readiness(account: str, competition_slug: str, kernel_ref: str) -> dict:
        """Read selected account identity, accepted rules, competition notebook support/data access and GPU readiness."""
        return launch_readiness(account,competition_slug,kernel_ref)

    @mcp.tool()
    def workbench_reconcile_run(account: str, kernel_ref: str, notebook_sha256: str) -> dict:
        """Read only: recover version1 of the unique notebook after save timeout; require exact source hash."""
        return reconcile_run(account,kernel_ref,notebook_sha256)
    @mcp.tool()
    def workbench_inspect_run(account: str, kernel_ref: str, version: int, expected_session_id: int | None = None,
                              expected_kernel_id: int | None = None, expected_script_version_id: int | None = None) -> dict:
        """Read exact owner/version/session identity; reject pinned identity mismatches."""
        return inspect_run(account,kernel_ref,version,expected_session_id,expected_kernel_id,expected_script_version_id)

    @mcp.tool()
    def workbench_logs_snapshot(account: str, kernel_session_id: int) -> dict:
        """Read bounded ordered structured records for one positive session ID; no footer parsing."""
        return logs_snapshot(account,kernel_session_id)
