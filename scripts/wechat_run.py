"""一条命令：把图片跑成讲义 docx（微信发图 → 识别 → 回传）。

用法：
    python scripts/wechat_run.py --in <图片目录或图片文件...> [--out-dir DIR]
    python scripts/wechat_run.py --in "C:\\path\\媒体" --json

输出：默认打印生成的最新 docx 绝对路径（stdout 第一行），日志走 stderr。
``--json`` 时输出一行 JSON，便于程序读取。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_IMG_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff"}
_ROOT = Path(__file__).resolve().parents[1]


def _collect(inputs: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in inputs:
        p = Path(raw).expanduser()
        if p.is_dir():
            files.extend(sorted(q for q in p.rglob("*") if q.is_file() and q.suffix.lower() in _IMG_EXT))
        elif p.is_file():
            if p.suffix.lower() not in _IMG_EXT:
                raise SystemExit(f"不是图片文件：{p}")
            files.append(p)
        else:
            raise SystemExit(f"路径不存在：{p}")
    # 去重并保持顺序
    seen: set[Path] = set()
    out: list[Path] = []
    for f in files:
        r = f.resolve()
        if r not in seen:
            seen.add(r)
            out.append(r)
    if not out:
        raise SystemExit("没有找到任何图片")
    return out


def _stage(files: list[Path], workdir: Path) -> Path:
    """按顺序复制成 0001_xxx.png 的形式，保证页码顺序稳定。"""
    staging = workdir / "inbound"
    staging.mkdir(parents=True, exist_ok=True)
    width = max(4, len(str(len(files))))
    for i, src in enumerate(files, start=1):
        shutil.copy2(src, staging / f"{i:0{width}d}_{src.name}")
    return staging


def _newest_docx(out_dir: Path, since: float) -> Path | None:
    cands = [
        p
        for p in out_dir.rglob("*.docx")
        if p.is_file() and not p.name.startswith("~$") and p.stat().st_mtime >= since - 5
    ]
    if not cands:
        return None
    return max(cands, key=lambda p: p.stat().st_mtime)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="图片 → 讲义 docx")
    ap.add_argument("--in", dest="inputs", nargs="+", required=True, help="图片目录或图片文件（可多个）")
    ap.add_argument("--out-dir", default=None, help="输出根目录（默认 data/out/wechat_<时间戳>）")
    ap.add_argument("--json", action="store_true", help="输出一行 JSON")
    ap.add_argument("--keep", action="store_true", help="保留暂存目录")
    ap.add_argument("--timeout", type=float, default=3600.0, help="整体超时秒数")
    args = ap.parse_args(argv)

    t0 = time.time()
    files = _collect(args.inputs)
    out_dir = (
        Path(args.out_dir).expanduser().resolve()
        if args.out_dir
        else (_ROOT / "data" / "out" / f"wechat_{time.strftime('%Y%m%d_%H%M%S')}").resolve()
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    workdir = Path(tempfile.mkdtemp(prefix="mm_wechat_"))
    try:
        staging = _stage(files, workdir)
        cmd = [
            sys.executable,
            "-m",
            "mm_qbank.cli",
            "lecture-scan",
            "--in",
            str(staging),
            "--out-dir",
            str(out_dir),
        ]
        print(f"[wechat] {len(files)} 张图片 → {out_dir}", file=sys.stderr, flush=True)
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        proc = subprocess.run(
            cmd,
            cwd=str(_ROOT),
            env=env,
            timeout=args.timeout,
            stdout=sys.stderr,
            stderr=sys.stderr,
        )
        if proc.returncode != 0:
            print(f"[wechat] 流水线失败，退出码 {proc.returncode}", file=sys.stderr)
            return proc.returncode

        docx = _newest_docx(out_dir, t0)
        if docx is None:
            print("[wechat] 未找到生成的 docx", file=sys.stderr)
            return 2

        elapsed = round(time.time() - t0, 1)
        if args.json:
            print(
                json.dumps(
                    {"docx": str(docx), "images": len(files), "out_dir": str(out_dir), "seconds": elapsed},
                    ensure_ascii=False,
                )
            )
        else:
            print(docx)
        print(f"[wechat] 完成，用时 {elapsed}s", file=sys.stderr)
        return 0
    finally:
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
