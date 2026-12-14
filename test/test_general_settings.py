"""通用设置、离线分章预览、路径边界与提交回归。"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mm_qbank import desktop_general as dg


def picture(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'fixture')
    return path


def test_ui_state_and_disconnected_monitor(tmp_path):
    directory = tmp_path / '目录'
    directory.mkdir()
    general = dg.General({}, base_dir=tmp_path)
    general.remember(directory)
    assert dg.General({}, base_dir=tmp_path).folder() == directory
    general.update({'general.folder': False})
    assert not general.folder() and 'folder' not in json.loads((tmp_path/'window.json').read_bytes())
    assert dg._fit((-3000, -200, 2000, 1000), [(0, 0, 1920, 900)], (900, 600)) == (0, 0, 1920, 900)
    assert dg._fit((-1230, 0, 500, 460), [(0, 0, 1920, 900), (-1300, 30, 1300, 820)], (900, 600)) == (-1230, 30, 900, 600)


def test_preview_and_confirm(tmp_path):
    root = tmp_path / '图片'
    first = picture(root/'微信图片_20261213181651_1967_13.JPG')
    ignored = picture(root/'else.png')
    other = picture(root/'note.txt')
    chat = '[图片] 微信图片_20261213181651_1967.dat\n\n内科8\n\n[图片] else.png'
    general = dg.General({'split.unsorted':'keep','split.recursive':True}, base_dir=tmp_path)
    plan = general.preview(chat, root)
    assert plan['count']==1 and plan['matched']==2 and plan['kept']==1
    assert not Path(plan['target']).exists()
    assert not general.apply('unrelated')['ok']
    result = general.apply(plan['token'])
    assert result['ok'] and result['mode']=='copy'
    assert (Path(result['path'])/'内科8'/first.name).read_bytes()==first.read_bytes()
    assert ignored.exists() and other.exists() and not general.apply(plan['token'])['ok']
    assert general.image_count(root)==2
    assert general.preview(chat,root)['count']==1


def test_move_requires_confirmation_and_snapshot(tmp_path):
    root = tmp_path/'原图'
    src = picture(root/'one.jpg')
    unused = picture(root/'extra.bmp')
    chat = '[图片] one.dat\n\n内科5'
    general=dg.General({'split.rule':'number','split.mode':'move'},base_dir=tmp_path)
    plan=general.preview(chat,root)
    for value in (False,1,'true'):
        assert not general.apply(plan['token'],value)['ok'] and src.exists()
    src.write_bytes(b'changed')
    assert not general.apply(plan['token'],True)['ok'] and src.exists()
    result=general.apply(general.preview(chat,root)['token'],True)
    assert result['ok'] and not src.exists() and unused.exists()
    assert (Path(result['path'])/'5'/'one.jpg').read_bytes()==b'changed'


def test_time_and_recursive_switches(tmp_path):
    src=picture(tmp_path/'nested'/'one.jpeg')
    chat='[图片] unknown.dat\n\n第9章'
    general=dg.General({'split.recursive':False},base_dir=tmp_path)
    assert not general.preview(chat,tmp_path)['token']
    general.update({'split.recursive':True, 'split.by_time':False})
    assert not general.preview(chat,tmp_path)['token']
    general.update({'split.recursive':True, 'split.by_time':True})
    plan=general.preview(chat,tmp_path)
    assert plan['byTime'] and plan['count']==1
    general.invalidate_split()
    assert not general.apply(plan['token'])['ok'] and src.exists()
    picture(tmp_path/'one.jpeg')
    assert not general.preview('[图片] one.dat\n\n内科9',tmp_path)['token']


def test_unavailable_destination_retains_sources(tmp_path):
    src=picture(tmp_path/'one.jpg')
    general=dg.General({'split.mode':'move'},base_dir=tmp_path)
    plan=general.preview('[图片] one.dat\n\n内科3',tmp_path)
    Path(plan['target']).mkdir()
    assert not general.apply(plan['token'],True)['ok'] and src.exists()
    assert not general.preview('[图片] one.dat\n\ncon.1',tmp_path)['ok']
    general.update({'split.pattern':'['})
    assert not general.preview('text',tmp_path)['ok']


def test_source_reparse_point(tmp_path):
    src=tmp_path/'source'; src.mkdir()
    outside=tmp_path/'outside'; image=picture(outside/'one.png')
    if os.name=='nt':
        import _winapi
        _winapi.CreateJunction(str(outside),str(src/'subdir'))
    else:
        (src/'subdir').symlink_to(outside,target_is_directory=True)
    general=dg.General({'split.recursive':True},base_dir=tmp_path)
    assert not general.image_count(src)
    assert not general.preview('[图片] one.dat',src/'subdir')['ok'] and image.is_file()


def test_interrupted_copy_never_removes_sources(tmp_path,monkeypatch):
    src=picture(tmp_path/'one.jpg')
    general=dg.General({'split.mode':'move'},base_dir=tmp_path)
    plan=general.preview('[图片] one.dat\n\n外科5',tmp_path)
    def fail(*args):raise OSError('disk full')
    monkeypatch.setattr(dg.shutil,'copyfileobj',fail)
    assert not general.apply(plan['token'],True)['ok'] and src.exists()
