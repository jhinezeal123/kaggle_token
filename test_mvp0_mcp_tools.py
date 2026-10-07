"""Offline focused contracts for additive tools; no credential/provider requests."""
import inspect
import pytest
import mvp0_mcp_tools as module


def test_register_additive_tool_shapes():
    class Registry:
        def __init__(self):self.tools={}
        def tool(self):
            def register(fn):self.tools[fn.__name__]=fn;return fn
            return register
    registry=Registry()
    module.register_mvp0_tools(registry)
    assert set(registry.tools)=={'workbench_launch_readiness','workbench_reconcile_run','workbench_inspect_run','workbench_logs_snapshot','workbench_collect_outputs','workbench_account_idle','workbench_monitor_snapshot'}
    assert list(inspect.signature(registry.tools['workbench_logs_snapshot']).parameters)==['account','kernel_session_id']
    assert list(inspect.signature(registry.tools['workbench_collect_outputs']).parameters)==['account','pinned_identity','destination']
    assert list(inspect.signature(registry.tools['workbench_monitor_snapshot']).parameters)==['account','pinned_identity']


def test_exact_session_pin_rejects_mismatch(monkeypatch):
    monkeypatch.setattr(module.pool,'_ensure_cookie',lambda selected, **kw: selected)
    monkeypatch.setattr(module,'_selected',lambda account:{'account':account,'username':'owner','cookie_file':'fixture'})
    monkeypatch.setattr(module,'_resolve_exact_session',lambda *a,**kw:{'kernel_id':11,'script_version_id':12,'kernel_session_id':13,'status':'RUNNING'})
    monkeypatch.setattr(module.pool,'_session_status_single',lambda *a:'RUNNING')
    result=module.inspect_run('chosen','owner/slug',1,13,11,12)
    assert result['session_id']==13 and result['account']=='chosen'
    with pytest.raises(RuntimeError,match='session_id'):
        module.inspect_run('chosen','owner/slug',1,999,11,12)
    with pytest.raises(ValueError,match='Positive exact'):
        module.inspect_run('chosen','owner/slug',0)


def test_collect_requires_complete_identity_before_download(monkeypatch):
    monkeypatch.setattr(module,'_selected',lambda account:{'account':account,'username':'owner'})
    with pytest.raises(ValueError,match='Complete pinned'):
        module.collect_outputs('chosen',{'version':1},'unused')
    wrong={'account':'other','username':'owner','kernel_ref':'owner/slug','version':1,'kernel_id':11,'script_version_id':12,'session_id':13}
    with pytest.raises(ValueError,match='account mismatch'):
        module.collect_outputs('chosen',wrong,'unused')


@pytest.fixture
def monitor_tool(monkeypatch):
    class Registry:
        def __init__(self):self.tools={}
        def tool(self):
            def register(fn):self.tools[fn.__name__]=fn;return fn
            return register
    registry=Registry()
    module.register_mvp0_tools(registry)
    monkeypatch.setattr(module,'_selected',lambda account:{'account':account,'username':'owner','token':'fixture','cookie_file':'fixture'})
    pin={'account':'chosen','username':'owner','kernel_ref':'owner/ailab-'+'a'*32,
         'version':1,'kernel_id':11,'script_version_id':12,'session_id':13}
    return registry.tools['workbench_monitor_snapshot'],pin


def test_monitor_live_reads_only_pinned_session(monitor_tool,monkeypatch):
    tool,pin=monitor_tool
    records=[{'stream_name':'stdout','time':1.0,'data':'A'}]*2
    monkeypatch.setattr(module,'_identity',lambda *a,**kw:({**pin,'status':'RUNNING'},{}))
    calls=[]
    class Client:
        def __init__(self,*_):pass
        def session_logs(self,session_id):calls.append(session_id);return records
        def close(self):pass
    monkeypatch.setattr(module,'KaggleSdkAccountClient',Client)
    result=tool('chosen',pin)
    assert calls==[13] and result['records']==records
    assert not result['terminal'] and not result['complete'] and result['source']=='session_stream'


def test_monitor_terminal_without_training_metric(monitor_tool,monkeypatch):
    tool,pin=monitor_tool
    import json
    runner='Generated synthetic data\nAILAB_COMPLETE '+'a'*32+'\n'
    records=[{'stream_name':'stdout','time':1.0,'data':runner}]
    view={'files':[{'full_path':'ailab_bundle/output/runner.log','size':len(runner.encode()),'url':'https://fixture.example/log'}]}
    monkeypatch.setattr(module,'_identity',lambda *a,**kw:({**pin,'status':'COMPLETE'},view))
    class Client:
        def __init__(self,*_):pass
        def output_page(self,owner,slug,version,page):
            assert (owner,slug,version,page)==('owner',pin['kernel_ref'].split('/')[1],1,None)
            return {'log':json.dumps(records),'log_truncated':False}
        def download_output(self,url,max_bytes):return runner.encode()
        def close(self):pass
    monkeypatch.setattr(module,'KaggleSdkAccountClient',Client)
    result=tool('chosen',pin)
    assert result['terminal'] and result['complete'] and not result['truncated']
    assert result['runner_log']==runner


def test_monitor_rejects_identity_mismatch_before_log_read(monitor_tool,monkeypatch):
    monkeypatch.setattr(module.pool,'_ensure_cookie',lambda selected, **kw: selected)
    tool,pin=monitor_tool
    monkeypatch.setattr(module,'_read_exact_remote_view',lambda *a:{'kernel_id':11,'script_version_id':12,'kernel_session_id':999,'status':'RUNNING'})
    with pytest.raises(RuntimeError,match='session_id'):
        tool('chosen',pin)


def test_legacy_push_signature_is_unchanged():
    # Read declaration without importing/starting the server.
    import ast
    from pathlib import Path
    path=Path(__file__).parent/'interface_old'/'push_notebook.py'
    tree=ast.parse(path.read_text(encoding='utf-8'))
    push=next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name=='push_notebook')
    assert [a.arg for a in push.args.args]==['account','folder','accelerator','timeout']
    source=ast.get_source_segment(path.read_text(encoding='utf-8'),push)
    assert 'return _out(pool.push_notebook_core(account, folder, accelerator, timeout))' in source


def test_legacy_push_preserves_request_and_upstream_499(tmp_path,monkeypatch):
    import io,json,urllib.error
    folder=tmp_path/'bundle'
    folder.mkdir()
    notebook='{"cells":[],"nbformat":4,"nbformat_minor":5,"metadata":{}}'
    (folder/'notebook.ipynb').write_text(notebook,encoding='utf-8')
    metadata={'id':'owner/ailab-fixture','title':'ailab-fixture','code_file':'notebook.ipynb',
              'language':'python','kernel_type':'notebook','is_private':True,
              'enable_gpu':True,'enable_tpu':False,'enable_internet':False,
              'competition_sources':['fixture-data']}
    (folder/'kernel-metadata.json').write_text(json.dumps(metadata))
    monkeypatch.setattr(module.pool,'_account',lambda account:{'token':'KGAT_OFFLINE_FIXTURE'})
    captured=[]
    def failed(request,timeout):
        captured.append((request,timeout))
        raise urllib.error.HTTPError(request.full_url,499,'fixture upstream error',{},
                                     io.BytesIO(b'{"message":"fixture upstream rejection"}'))
    monkeypatch.setattr(module.pool.urllib.request,'urlopen',failed)
    result=module.pool.push_notebook_core('selected',str(folder),timeout=600)
    assert len(captured)==1
    request,http_timeout=captured[0]
    body=json.loads(request.data)
    assert request.full_url=='http://127.0.0.1:80/api/v1/kernels.KernelsApiService/SaveKernel'
    assert request.get_method()=='POST' and http_timeout==300
    assert body['text']==notebook and body['slug']==metadata['id']
    assert body['competitionDataSources']==['fixture-data']
    assert body['enableGpu'] is True and body['isPrivate'] is True and body['enableInternet'] is False
    assert body['sessionTimeoutSeconds']==600 and body['kernelExecutionType']=='SAVE_AND_RUN_ALL'
    assert 'HTTP 499' in result['error'] and 'fixture upstream rejection' in result['error']
