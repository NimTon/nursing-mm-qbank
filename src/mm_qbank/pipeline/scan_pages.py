from __future__ import annotations

import re
import os
import uuid
from pathlib import Path


def image_folders(root: Path):
    """跳过自动整理的副本和目录链接；用户显式选中的根目录始终可用。"""
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted((d for d in dirs if not re.fullmatch(r'微信分章_\d{8}_\d{6}_[a-f0-9]{6}',d)
                         and not getattr(os.path,'isjunction',lambda _:False)(os.path.join(base,d))),key=str.lower)
        yield Path(base),files


def list_input_images(input_dir: Path, *, recursive: bool = True) -> list[Path]:
    """列出输入目录里的图片。``recursive=False`` 时只看本层，不递归子目录。"""
    exts = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
    out: list[Path] = []
    it = (base / file for base, files in image_folders(input_dir) for file in files) if recursive else input_dir.iterdir()
    for p in sorted(it):
        if p.is_file() and p.suffix.lower() in exts:
            out.append(p)
    return sorted(out)


def page_id_for(path: Path, root: Path | None = None) -> str:
    """
    用于输出文件名与 manifest 的 ``page_id``。

    若提供 ``root``（通常为输入图片根目录），则用**相对路径**（去扩展名、分隔符改为 ``__``）
    参与命名，避免不同子目录下**同名文件**互相覆盖导致「只剩一页或内容错乱」。
    未提供 ``root`` 时仍仅用 ``stem``（与旧行为兼容）。
    """
    stem: str
    if root is not None:
        try:
            rel = path.resolve().relative_to(root.resolve())
            stem = rel.with_suffix("").as_posix().replace("/", "__").replace("\\", "__")
        except ValueError:
            stem = path.stem
    else:
        stem = path.stem
    safe = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "_", stem)
    return safe[:120] or uuid.uuid4().hex[:12]
