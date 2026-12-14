"""设置页手动测试。预览仅在本机进行，能力测试只发送内置测试材料。"""

from __future__ import annotations

import base64
import io
import secrets
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from PIL import Image, ImageOps

from mm_qbank import __version__, model_catalog
from mm_qbank.desktop_settings import SettingsError, _base_url, _key


def _data_url(image: Image.Image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')


def _thumbnail(path: Path) -> str:
    with Image.open(path) as image:
        image.thumbnail((960, 960), Image.Resampling.LANCZOS)
        picture = ImageOps.exif_transpose(image).convert('RGB')
        picture.info.clear()
        return _data_url(picture)


def preview(path: Path, options: dict) -> dict:
    """对原始分辨率使用同一套流水线算法，仅将两张缩略图交给 WebView。"""
    try:
        before = _thumbnail(path)
    except (OSError, ValueError, Image.DecompressionBombError):
        return {'ok': False, 'error': '无法读取预览图片，请检查图片格式、尺寸和访问权限。'}
    after = before
    if options.get('lecture_scan.vlm.use_preprocess', True):
        from mm_qbank.preprocess.image import preprocess_image

        def group(name: str) -> dict:
            prefix = f'preprocess.{name}.'
            return {k[len(prefix):]: value for k, value in options.items() if k.startswith(prefix)}

        try:
            with tempfile.TemporaryDirectory(prefix='mm_qbank_preview_') as folder:
                dest = Path(folder) / 'preview.png'
                preprocess_image(
                    path, dest, max_long_edge=int(options.get('preprocess.max_long_edge', 2000) or 2000),
                    tone_mode=options.get('preprocess.tone_mode', 'raw'),
                    auto_rotate_ocr=group('auto_rotate_ocr'), deskew=group('deskew'),
                    perspective=group('perspective'),
                )
                after = _thumbnail(dest)
        except Exception:
            return {'ok': False, 'error': '预处理预览失败，请检查图片和预处理参数。'}
    return {'ok': True, 'before': before, 'after': after, 'name': path.name}


_COLORS = {
    'RED': ((255, 0, 0), '红色'), 'BLUE': ((0, 0, 255), '蓝色'),
    'GREEN': ((0, 255, 0), '绿色'), 'YELLOW': ((255, 255, 0), '黄色'),
}


def probe(base: str, key: str, model: dict | None, kind: str, protocol: str = 'openai') -> dict:
    """一次显式点击至多触发一次请求，不重试、不切换模型、不回显服务端内容。"""
    if kind not in ('connection', 'text', 'image'):
        return {'ok': False, 'error': '未知的测试类型。'}
    if protocol not in ('openai', 'azure'):
        return {'ok': False, 'error': '不支持此接口协议。'}
    try:
        base, key = _base_url(base), _key(key)
    except SettingsError as exc:
        return {'ok': False, 'error': str(exc)}
    if kind == 'connection':
        result = model_catalog.discover_models(base, key, protocol=protocol)
        if not result['ok']:
            return result
        return {'ok': True, 'message': f"连接成功，获取到 {len(result['models'])} 个模型。"}

    ident = model.get('id') if isinstance(model, dict) else None
    if not isinstance(ident, str) or not ident.strip():
        return {'ok': False, 'error': '请先填写模型 ID。'}
    headers = {'Accept': 'application/json'}
    if key:
        if protocol == 'azure':
            headers['api-key'] = key
        else:
            headers['Authorization'] = f'Bearer {key}'
    if urlsplit(base).hostname == 'opencode.ai':
        headers['x-opencode-session'] = uuid.uuid4().hex
        headers['User-Agent'] = f'nursing-mm-qbank/{__version__}'
    content: str | list = '仅回复 OK，不要解释。'
    answers = {'OK'}
    if kind == 'image':
        color = secrets.choice(tuple(_COLORS))
        rgb, label = _COLORS[color]
        answers = {color, label, label[0]}
        content = [
            {'type': 'text', 'text': '图中主色是什么？仅回复一个英文颜色名称，不要解释。'},
            {'type': 'image_url', 'image_url': {'url': _data_url(Image.new('RGB', (128, 128), rgb))}},
        ]
    payload = {'model': ident.strip(), 'max_tokens': 96, 'stream': False,
               'messages': [{'role': 'user', 'content': content}]}
    try:
        with httpx.Client(timeout=httpx.Timeout(30, connect=5), follow_redirects=False, trust_env=False) as client:
            reply = client.post(base + '/chat/completions', headers=headers, json=payload)
        if not reply.is_success:
            message = {401: '认证失败，请检查密钥。', 403: '当前账号没有访问权限。',
                       404: '未找到模型或接口，请检查地址与模型 ID。', 429: '调用受限，请检查额度或稍后重试。',
                       400: '服务拒绝请求，请检查模型输入能力和接口兼容性。'}
            return {'ok': False, 'error': message.get(reply.status_code, f'测试请求失败（HTTP {reply.status_code}）。')}
        answer = reply.json()['choices'][0]['message']['content']
        if not isinstance(answer, str):
            raise ValueError
    except httpx.TimeoutException:
        return {'ok': False, 'error': '测试超时，请稍后重试。'}
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        return {'ok': False, 'error': '无法连接模型服务，请检查网络和基础地址。'}
    except (KeyError, IndexError, TypeError, ValueError, RecursionError):
        return {'ok': False, 'error': '服务未返回可识别的消息，请检查接口是否兼容。'}
    if answer.strip().strip('`*\"\'。.!！ \r\n').upper() not in answers:
        message = '未正确识别测试色块，暂时无法确认图片能力。' if kind == 'image' else '未按要求回复，暂时无法确认文本能力。'
        return {'ok': False, 'error': message}
    return {'ok': True, 'message': '图片测试通过，已正确识别测试色块。' if kind == 'image' else '文本测试通过。'}
