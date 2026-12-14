"""桌面设置架构。只允许已知的非凭据字段进入表单和运行快照。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from mm_qbank.config import project_root


class SettingsError(ValueError):
    """可安全展示的设置错误。"""


def flat(data: dict, prefix: str = '') -> dict:
    out = {}
    for name, value in data.items():
        key = prefix + name
        if isinstance(value, dict):
            out.update(flat(value, key + '.'))
        else:
            out[key] = value
    return out


SCHEMA = flat({
    'general': dict(theme='forest', size=True, position=True, folder=True, by_folder=True, resume=True,
                    open_output=False, sound=False, confirm_close=True, tray=False, console=False),
    'split': dict(rule='text', mode='copy', unsorted='group', by_time=True, recursive=False, pattern=''),
    'account': dict(show=True, auto=True, finish=True, reset=True, interval=5, low=20),
    'prefer': dict(vision='', assemble='', lecture=''),
    'preprocess': dict(max_long_edge=1000, tone_mode='raw', auto_rotate_ocr=dict(enabled=True,max_long_edge=1200),
                       deskew=dict(enabled=True,max_abs_degrees=20.,min_abs_degrees=.35),
                       perspective=dict(enabled=True,min_area_ratio=.08,approx_epsilon_ratios=[.02,.03,.045,.06],
                                        max_detect_long_edge=1200,rect_area_expand_ratio=.2)),
    'lecture_scan': dict(vlm=dict(max_workers=4,use_preprocess=True,temperature=.1,timeout_seconds=300.,on_error='stop'),
                         assemble=dict(max_workers=4,temperature=.2,timeout_seconds=300.,supplement_pages=1,
                                       dedup=True,allow_partial=True), lecture=dict(max_workers=4)),
    'lecture_content': dict(max_workers=2,temperature=.4,web_search=False,timeout_seconds=300.,repair_json=True),
    'refine': dict(max_workers=4,temperature=.2,web_search=False,timeout_seconds=300.),
    'word': dict(name='{chapter}_讲课稿',font='Microsoft YaHei UI',size=11.,title_size=14.,line_spacing=1.15,
                 paragraph_spacing=10.,bold=False,points=True,content=True,divider=False,new_page=True,
                 chapter_page=False,paper='A4',margin=2.54),
    'request': dict(retry=True,primary_attempts=2,backup_attempts=2,initial=1.,maximum=8.,exponential=True,
                    extend_timeout=True,multiplier=2.,quota=True,auth=True,not_found=True,disable_failed=True,
                    cooldown=10.,concurrency=8,rpm=0,tpm=0),
    'logs': dict(level='INFO',rows=1000,seconds=30,images=10,questions=10,poll=400,follow=True,merge=True,save=True,days=0),
    'storage': dict(folder='',name='_输出_{date}_{time}',scan=True,assemble=True,keep_invalid=True,resume=True,
                    docx=True,xlsx=False,csv=False,txt=False),
})
CHOICES = {'general.theme':('forest','dark','dracula','win11','win11-dark','nord','system'), 'split.rule':('text','number'), 'split.mode':('copy','move'),
           'split.unsorted':('group','keep'), 'preprocess.tone_mode':('raw','shaded'),
           'lecture_scan.vlm.on_error':('stop','skip'), 'word.paper':('A4','A5'), 'logs.level':('INFO','WARNING','ERROR')}
LIMITS = {'max_workers':(1,128),'temperature':(0,2),'timeout_seconds':(1,86400),'supplement_pages':(1,50),
          'max_long_edge':(1,32768),'max_detect_long_edge':(1,32768),'max_abs_degrees':(0,90),'min_abs_degrees':(0,90),
          'min_area_ratio':(0,1),'rect_area_expand_ratio':(0,1),'interval':(1,1440),'low':(0,100),
          'size':(5,96),'title_size':(5,96),'line_spacing':(.5,5),'paragraph_spacing':(0,120),'margin':(0,6),
          'primary_attempts':(1,20),'backup_attempts':(1,20),'initial':(0,3600),'maximum':(0,3600),
          'multiplier':(1,10),'cooldown':(0,1440),'concurrency':(1,128),'rpm':(0,1000000),'tpm':(0,10**10),
          'rows':(1,10000),'seconds':(1,3600),'images':(1,10000),'questions':(1,10000),'poll':(100,5000),'days':(0,36500)}


def checked(values: dict[str, Any]) -> dict:
    if not isinstance(values,dict) or set(values)-SCHEMA.keys():
        raise SettingsError('设置字段无效，请重新打开设置。')
    options = SCHEMA | values
    for key, value in options.items():
        default = SCHEMA[key]
        err = SettingsError(f'请检查设置项 {key} 的取值。')
        if isinstance(default, (float,int)) and type(default) is not bool:
            lo, hi = LIMITS[key.rsplit('.',1)[-1]]
            if type(value) not in (float,int) or not lo <= value <= hi or (type(default) is int and type(value) is not int):
                raise SettingsError(f'{key} 需在 {lo} 到 {hi} 之间。')
        elif type(value) is not type(default):
            raise err
        elif isinstance(value, str):
            if len(value)>2048 or not value.isprintable() or key in CHOICES and value not in CHOICES[key]:
                raise err
            options[key] = value.strip()
        elif isinstance(value,list):
            if not 1 <= len(value) <= 30 or any(type(n) not in (float,int) or not 0 < n <= 1 for n in value):
                raise SettingsError('透视校正精度需为一组大于 0 且不超过 1 的小数。')
            options[key] = value.copy()
    if options['preprocess.deskew.min_abs_degrees'] > options['preprocess.deskew.max_abs_degrees']:
        raise SettingsError('最小纠偏角度不能大于最大角度。')
    if options['request.initial'] > options['request.maximum']:
        raise SettingsError('初始重试间隔不能超过最大间隔。')
    if not any(options['storage.'+fmt] for fmt in ('docx','xlsx','txt','csv')):
        raise SettingsError('至少选择一种导出格式。')
    if options['storage.resume']:
        options['storage.scan'] = options['storage.assemble'] = True
    if options['storage.folder'] and not Path(options['storage.folder']).is_absolute():
        raise SettingsError('自定义输出目录需为绝对路径。')
    if not options['word.font']:
        raise SettingsError('请指定正文字体。')
    for key in ('word.name','storage.name'):
        name = options[key]
        allowed = 'date|time|batch' + ('|chapter' if key=='word.name' else '')
        if not name.strip(' .') or re.search(r'[\\/:*?"<>|{}]',re.sub(r'\{('+allowed+r')\}', '', name)):
            raise SettingsError('请检查文件命名模板，不能含路径或未知占位符。')
    try:
        re.compile(options['split.pattern'])
    except (re.error, OverflowError):
        raise SettingsError('章节识别正则表达式无效。') from None
    return options


def defaults() -> dict:
    file = project_root() / 'configs' / 'default.yaml'
    try:
        data = yaml.safe_load(file.read_text(encoding='utf-8')) or {}
        # 只取已知配置字段，避免把其他自定义字段传给前端。
        raw = flat(data)
        return checked({k:v for k,v in raw.items() if k in SCHEMA and k.startswith(('preprocess.', 'lecture_scan.', 'lecture_content.', 'refine.'))})
    except FileNotFoundError:
        return checked({})
    except (OSError, ValueError, AttributeError, TypeError, yaml.YAMLError):
        raise SettingsError('默认配置格式或数值无效，请检查 configs/default.yaml。') from None


def selected(options: dict, providers: list) -> dict:
    result = options.copy()
    for stage in ('vision','assemble','lecture'):
        pref = 'prefer.' + stage
        valid = {json.dumps([p.id,m.id],ensure_ascii=False,separators=(',',':')) for p in providers if p.on
                 for m in p.models if m.on and (m.image if stage=='vision' else m.text)}
        if result[pref] not in valid:
            result[pref] = ''
    return result


def snapshot_yaml(options: dict) -> str:
    """仅输出设置字段，不包含任何提供商、凭据或聊天内容。"""
    tree = {}
    for path, value in checked(options).items():
        parts = path.split('.')
        node = tree
        for key in parts[:-1]:
            node = node.setdefault(key,{})
        node[parts[-1]] = value
    return ('# 护理题库 · 已保存的生效参数快照，不含密钥。\n'
            '# 查看时重新生成，桌面程序不会读取对此副本的修改。请在设置中心编辑。\n'
            + yaml.safe_dump(tree, allow_unicode=True, sort_keys=False))
