from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

import pytest

from mm_qbank import runner, task_log
from mm_qbank.config import ModelEndpoint, ModelRoutes
from mm_qbank.llm.failover import call_with_failover_timeout
from mm_qbank.task_log import TaskLog, explain, redact


@pytest.mark.parametrize('s', ['Authorization: Bearer test_value', 'sk-test_value', 'api_key=test_value',
                               'oc_sk_test_value', '{"api_key":"test_value"}', 'Bearer test_value'])
def test_secret_scrub(s):
    assert 'test_value' not in redact(s)


def test_messages():
    assert '密钥' in explain('Error code: 401')
    assert '权限' in explain('HTTP 403')
    assert '请求受限' in explain('HTTP 429')
    assert '超时' in explain(TimeoutError())
    assert '文件' in explain(PermissionError())


def test_rate_and_file(tmp_path,monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(task_log.time, 'monotonic', lambda: clock[0])
    rows = []
    log = TaskLog(rows.append, None)
    log.begin(tmp_path,1,35,False)
    log.start_batch(1,'第一章',35,'test',False)
    for n in range(1,16):
        log.progress('图片识别',n,35,'张')
    clock[0]+=31
    log.heartbeat()
    log.heartbeat()
    assert not log.progress('图片识别',13,35,'张')
    milestones = [e for e in rows if e['phase']=='图片识别']
    assert len(milestones)==3 and len({e['update_id'] for e in milestones})==1
    assert '10/35' in milestones[1]['text'] and '15/35' in milestones[2]['text']
    record = logging.LogRecord('mm_qbank',logging.INFO,'',0,'ThreadPoolExecutor max_workers=20',(),None)
    log.handle(record)
    record = logging.LogRecord('mm_qbank',logging.ERROR,'',0,'HTTP 429 Bearer sample-secret',(),None)
    log.handle(record);log.handle(record)
    assert rows[-1]['count']==2 and rows[-1]['time']==record.created
    assert rows[-1]['update_id']==rows[-2]['update_id']
    result = log.finish({'cancelled': True},None,[],tmp_path)
    assert rows[-1]['level']=='STOP' and result['images']==15
    history = Path(result['log_file']).read_text(encoding='utf8')
    assert 'sample-secret' not in history+str(rows)
    assert 'max_workers' in history and 'max_workers' not in str(rows)
    log.close()


def test_counts_real_retries_and_switches(tmp_path):
    rows=[]
    log = TaskLog(rows.append,None)
    logger = logging.Logger('fixture',level=logging.INFO)
    logger.addHandler(log)
    log.begin(tmp_path,1,1,False)
    def broken(timeout):
        raise TimeoutError('timeout')
    assert call_with_failover_timeout(broken, lambda timeout: 'ok', label='识别', log=logger, base_sleep_s=0,
                                      primary_name='one',fallback_name='two',base_timeout_s=1)=='ok'
    summary=log.finish({},None,[],tmp_path)
    log.close()
    assert summary['retries']==1 and summary['switches']==1
    assert any('切换至 two' in e['text'] for e in rows)


@pytest.mark.parametrize('case',['success','partial','failed','cancelled'])
def test_run_summary(tmp_path,monkeypatch,case):
    (tmp_path/'one.png').touch()
    secret='test-unique-string'
    route=ModelEndpoint('one','https://example.invalid',secret)
    events=[]
    task=runner.BatchRunner(events.append)
    def pipeline(**kw):
        kw['on_vlm_page_done'](1,1)
        kw['on_stage']('assemble',dict(pages=1,windows=1))
        kw['on_stage']('assemble_progress',dict(done=1,total=1))
        kw['on_stage']('lecture',dict(questions=3))
        if case=='failed':
            exc=RuntimeError('HTTP 401 '+secret)
            exc.summary=dict(failed_questions=3,failed_items=['第 1 题'])
            raise exc
        if case=='cancelled':
            return {'cancelled':True}
        path=kw['out_dir']/'讲义.docx';path.touch()
        return {'n_pages':1,'n_questions':3,'out_docx':str(path),'partial':case=='partial',
                'failed_questions':int(case=='partial'),'failed_items':['第 2 题'] if case=='partial' else []}
    monkeypatch.setattr(runner,'run_lecture_scan_pipeline',pipeline)
    assert task.start(tmp_path,by_folder=True,routes=ModelRoutes((route,),(route,)))['ok']
    task._thread.join(5)
    assert not task.running
    last=events[-1]
    assert last['kind']==('failed' if case=='failed' else 'finished')
    summary=last['summary']
    assert summary['images']==1 and summary['questions']==3
    assert bool(list(tmp_path.rglob('_batch_done.json')))==(case=='success')
    assert summary['documents']==int(case in ('success','partial'))
    assert summary['failed_questions']=={'partial':1,'failed':3}.get(case,0)
    assert events[-2]['level']=={'success':'SUCCESS','partial':'WARNING','failed':'ERROR','cancelled':'STOP'}[case]
    assert secret not in Path(summary['log_file']).read_text(encoding='utf8')+str(events)
    assert all(e['time']>0 for e in events if e['kind']=='log')
    json.dumps(events)


def test_pause_stop_keep_history(tmp_path,monkeypatch):
    (tmp_path/'one.jpg').touch();ready=threading.Event()
    def wait(**kw):
        ready.set();kw['cancel_event'].wait(3);return {'cancelled':True}
    monkeypatch.setattr(runner,'run_lecture_scan_pipeline',wait)
    events=[]; task=runner.BatchRunner(events.append)
    task.start(tmp_path,by_folder=False)
    assert ready.wait(2)
    assert task.toggle_pause()['paused']
    assert not task.toggle_pause()['paused']
    assert task.stop()['ok']
    task._thread.join(4)
    assert [e['level'] for e in events if e.get('phase')=='控制']==['PAUSE','INFO','STOP']
    assert events[-1]['cancelled']


def test_export_and_history_isolation(tmp_path,monkeypatch):
    pytest.importorskip('webview')
    from mm_qbank import web_app
    bridge=web_app.Bridge(demo=True)
    class Stub:
        def create_file_dialog(self,*a,**kw):return (str(tmp_path/'export.txt'),)
    bridge._window=Stub()
    assert bridge.export_log('记录 Bearer demo-token')['ok']
    assert 'demo-token' not in (tmp_path/'export.txt').read_text(encoding='utf-8-sig')
    opened=[];monkeypatch.setattr(web_app.os,'startfile',opened.append,raising=False)
    for i in ['one','two']:
        d=tmp_path/i;d.mkdir();f=d/'log.txt';f.touch()
        bridge._events.put(dict(kind='log',summary={'run_id':i,'out_dir':str(d),'log_file':str(f)}))
    bridge.poll()
    assert bridge.open_output('one')['ok'] and bridge.open_log('two')['ok']
    assert not bridge.open_log('unknown')['ok']
    assert opened==[str(tmp_path/'one'),str(tmp_path/'two'/'log.txt')]
