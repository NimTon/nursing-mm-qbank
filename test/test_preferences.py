from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
import yaml

from mm_qbank import desktop_settings as ds, runner
from mm_qbank.config import project_root
from mm_qbank.preferences import SCHEMA, SettingsError, checked, defaults, flat, snapshot_yaml
from mm_qbank.task_log import TaskLog


@pytest.mark.parametrize('angle',[-6, 4])
def test_preview_straightens_in_both_directions(angle,tmp_path):
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw
    from mm_qbank.preprocess.image import preprocess_image, _estimate_skew_angle_deg
    img=Image.new('RGB',(900,600),'white'); pen=ImageDraw.Draw(img)
    for y in range(70,540,60): pen.line((65,y,835,y),fill='black',width=4)
    src=tmp_path/'tilted.png';dst=tmp_path/'result.png'
    img.rotate(angle,fillcolor='white').save(src)
    preprocess_image(src,dst,max_long_edge=600,deskew=True,tone_mode='raw',auto_rotate_ocr=False,perspective=False)
    page=cv2.imdecode(np.fromfile(str(dst),dtype=np.uint8),cv2.IMREAD_GRAYSCALE)
    assert max(page.shape)==600
    assert abs(_estimate_skew_angle_deg(page,max_abs_deg=20))<1


def test_full_default_schema_and_safe_snapshot():
    raw = flat(yaml.safe_load((project_root() / 'configs/default.yaml').read_text(encoding='utf-8')))
    opts=defaults()
    assert raw.items() <= opts.items()
    assert flat(yaml.safe_load(snapshot_yaml(opts))) == opts
    assert opts.keys()==SCHEMA.keys()
    assert checked({'storage.scan':False})['storage.scan']
    with pytest.raises(SettingsError):
        checked({'key':'not-a-valid-preference'})


@pytest.mark.parametrize('value',[
    {'request.concurrency':False}, {'storage.docx':False}, {'word.name':'../invalid'},
    {'storage.name':'{chapter}'}, {'word.size':float('nan')}, {'logs.poll':1},
    {'request.initial':30}, {'split.pattern':'[a'}, {'preprocess.deskew.min_abs_degrees':30},
    {'preprocess.perspective.approx_epsilon_ratios':[]}, {'general.theme':'unavailable'}])
def test_validation(value):
    with pytest.raises(SettingsError): checked(value)


@pytest.mark.parametrize('theme',['forest','dark','dracula','win11','win11-dark','nord','system'])
def test_theme_choices(theme):
    assert checked({'general.theme':theme})['general.theme']==theme


def config():
    items=[dict(id=mid,on=True,text=True,image=True) for mid in ['reader','writer','teacher']]
    return ds.DesktopSettings().updated({'providers':[{
        'name':'example','base':'https://gateway.invalid/v1','protocol':'azure','key':'test-only-secret','on':True,'models':items}]})


def test_preferences_paths_and_disabled_models():
    cfg=config(); payload=cfg.public();p=payload['providers'][0]
    for kind,model in [('vision','reader'),('assemble','writer'),('lecture','teacher')]:
        payload['options']['prefer.'+kind]=json.dumps([p['id'],model],separators=(',',':'))
    cfg=cfg.updated(payload); opts=cfg.options()
    assert cfg.routes().vlm[0].model=='reader'
    assert cfg.routes().llm[0].model=='writer'
    assert cfg.routes(lecture=True).llm[0].model=='teacher'
    assert cfg.routes().llm[0].protocol=='azure'
    assert 'test-only-secret' not in snapshot_yaml(opts)
    p['models'][1]['on']=False
    assert cfg.updated(payload).options()['prefer.assemble']==''


@pytest.mark.skipif(sys.platform!='win32',reason='DPAPI')
def test_actual_storage_and_draft(tmp_path):
    pytest.importorskip('webview')
    from mm_qbank.web_app import Bridge
    store=ds.SettingsStore(tmp_path/'test.dpapi');store._current=config()
    b=Bridge(settings=store)
    data=b.load_models();data['options']['request.rpm']=99
    assert b.save_models(data)['ok']
    assert ds.SettingsStore(store.path).load().overrides=={'request.rpm':99}
    data['options']['storage.docx']=False
    assert not b.save_models(data)['ok']
    assert ds.SettingsStore(store.path).load().options()['storage.docx']
    data=b.load_models();data['options']=data['defaults'];assert b.save_models(data)['ok']
    assert ds.SettingsStore(store.path).load().overrides=={}


def test_formats_and_folder_cleanup(tmp_path,monkeypatch):
    source=tmp_path/'photos';source.mkdir();(source/'one.jpg').touch()
    target=tmp_path/'custom'; opts=checked({'storage.folder':str(target),'storage.name':'{batch}',
        'storage.docx':False,'storage.txt':True,'storage.resume':False,'storage.scan':False,
        'storage.assemble':False,'logs.save':False})
    def pipeline(**kw):
        dest=kw['out_dir'];(dest/'scan_pages').mkdir();(dest/'scan_pages'/'one.json').touch()
        (dest/'assembled_raw.txt').touch();(dest/'assembled_questions.json').touch()
        (dest/'handout.txt').write_text('example',encoding='utf-8')
        return {'outputs':[str(dest/'handout.txt')],'n_pages':1,'n_questions':2}
    monkeypatch.setattr(runner,'run_lecture_scan_pipeline',pipeline)
    for name in ['photos','photos_2']:
        events=[]; task=runner.BatchRunner(events.append)
        assert task.start(source,options=opts,by_folder=True)['ok'];task._thread.join(4)
        assert events[-1]['kind']=='finished' and events[-1]['summary']['documents']==1
        assert [p.name for p in (target/name).iterdir()]==['handout.txt']


def test_retention_and_warning_merge(tmp_path):
    root=tmp_path/'out';root.mkdir();dest=root/'a';dest.mkdir();events=[]
    log=TaskLog(events.append,None,checked({'logs.merge':False,'logs.days':1}))
    expired=root/'处理日志_20250101_121212_abcdef.txt'
    expired.write_text('护理题库任务日志 abcdef'+'0'*26+'\n',encoding='utf-8')
    other=root/'处理日志_20250101_121213_abcdef.txt';other.write_text('user content',encoding='utf-8')
    os.utime(expired,(1,1));os.utime(other,(1,1))
    log.begin(dest,1,10,False)
    assert not expired.exists() and other.exists()
    for i in range(2): log.log('test','message','WARNING',merge='same')
    assert all(e['count']==1 for e in events)
    log.finish({},None,[],dest);log.close()
