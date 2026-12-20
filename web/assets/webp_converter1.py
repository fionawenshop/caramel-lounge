# -*- coding: utf-8 -*-
"""
批量把文件夹（含所有子文件夹）中的图片转为 WebP，并保证单张体积不超过指定大小（默认 500 KB）。
支持多线程加速。

用法示例：
    python webp_converter.py "D:\\图片目录"
    python webp_converter.py "D:\\图片目录" --size 500 --workers 6
    python webp_converter.py "D:\\图片目录" --out "D:\\输出" --size 300
    python webp_converter.py "D:\\图片目录" --inplace
"""

from __future__ import annotations

import argparse
import io
import os
import sys
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover
    sys.exit(
        "缺少 Pillow 依赖 / missing Pillow:\n"
        r'  "D:\eric\WebP\python313\python.exe" -m pip install pillow pillow-heif'
    )

# HEIC/HEIF（iPhone 照片）可选支持，装了就启用
try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except Exception:
    pass

IMAGE_EXTS = {
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".bmp", ".dib", ".gif",
    ".tif", ".tiff", ".webp", ".ico", ".tga", ".ppm", ".pgm", ".pnm",
    ".heic", ".heif", ".avif", ".j2k", ".jp2",
}

MAX_QUALITY = 95       # 质量上限，避免空跑超高画质
MIN_QUALITY = 1        # 质量下限（兜底阶段才用）
MAX_SHRINK_ROUNDS = 6  # 最多缩图重试次数
MIN_SIDE = 32          # 缩到这个边长以下就不再缩了

print_lock = threading.Lock()


# ---------------------------------------------------------------- 输出编码
def _enc_ok(stream, text: str) -> bool:
    """判断当前输出流编码能不能表示中文。"""
    enc = getattr(stream, "encoding", None)
    if not enc:
        return False
    try:
        text.encode(enc)
        return True
    except Exception:
        return False


def prepare_output():
    """Windows 下把控制台/输出流统一成 UTF-8；若编码放不下中文，就自动改用英文提示。"""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
        if not _enc_ok(stream, "输入"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass

    return _enc_ok(sys.stdout, "输入") and _enc_ok(sys.stderr, "输入")


LANG_ZH = True


def T(zh: str, en: str) -> str:
    """按输出能力返回中文或英文提示，避免出现一串问号。"""
    return zh if LANG_ZH else en


def human(n: float) -> str:
    """字节数转成易读格式。"""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024.0
    return f"{n:.1f}GB"


# ---------------------------------------------------------------- 图片处理
def normalize(im: Image.Image) -> Image.Image:
    """统一成 WebP 能处理的模式：有透明通道的保留 alpha，其余转 RGB。"""
    if im.mode in ("RGBA", "RGB"):
        return im
    if im.mode == "P":
        return im.convert("RGBA" if "transparency" in im.info else "RGB")
    if im.mode == "PA":
        return im.convert("RGBA")
    if im.mode in ("LA", "La", "RGBa"):
        return im.convert("RGBA")
    if im.mode == "L":
        return im.convert("RGB")
    try:
        return im.convert("RGB")
    except Exception:
        return im.convert("RGBA")


def encode(im: Image.Image, quality: int) -> bytes:
    """按给定质量编码成 WebP 字节流。"""
    buf = io.BytesIO()
    im.save(buf, format="WEBP", quality=int(quality), method=4)
    return buf.getvalue()


def best_quality_under(im: Image.Image, target: int, lo_q: int = MIN_QUALITY,
                       hi_q: int = MAX_QUALITY):
    """二分查找能塞进 target 字节的最大质量。返回 (bytes, quality)，都放不下返回 None。"""
    lo, hi = lo_q, hi_q
    best = None
    while lo <= hi:
        mid = (lo + hi) // 2
        data = encode(im, mid)
        if len(data) <= target:
            best = (data, mid)
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _resize(im: Image.Image, scale: float) -> Image.Image:
    if scale >= 1.0:
        return im
    w = max(1, round(im.width * scale))
    h = max(1, round(im.height * scale))
    return im.resize((w, h), Image.LANCZOS)


def convert_image(src: Path, target: int, min_quality: int = 70):
    """把一张图转成不超过 target 字节的 WebP。"""
    with Image.open(src) as im:
        im.seek(0)
        im = ImageOps.exif_transpose(im)
        im = normalize(im)
        base_w, base_h = im.size
        if base_w * base_h == 0:
            return None

        scale = 1.0
        for _ in range(MAX_SHRINK_ROUNDS + 1):
            work = _resize(im, scale)
            hit = best_quality_under(work, target, min_quality, MAX_QUALITY)
            if hit:
                return hit[0], scale, hit[1]

            data = encode(work, min_quality)
            ratio = target / max(1, len(data))
            next_scale = scale * max(0.5, min(0.92, (ratio ** 0.5) * 0.98))
            if min(base_w, base_h) * next_scale < MIN_SIDE:
                break
            scale = next_scale

        short_base = min(base_w, base_h)
        final_scale = max(MIN_SIDE / short_base, scale)
        work = _resize(im, final_scale)
        hit = best_quality_under(work, target, MIN_QUALITY, MAX_QUALITY)
        if hit:
            return hit[0], final_scale, hit[1]
        return None


def write_bytes(dst: Path, data: bytes) -> None:
    """先写临时文件再改名，避免中途失败留下半截文件。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, dst)


PICK_PS = r"""
param([string]$OutFile)
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$owner = New-Object System.Windows.Forms.Form
$owner.Text = 'picker'
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.Width = 1
$owner.Height = 1
$owner.Left = -9999
$owner.StartPosition = 'Manual'
$owner.Show()

$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = 'Select the image folder / 选择图片文件夹'
$dialog.RootFolder = [Environment+SpecialFolder]::MyComputer

$result = $dialog.ShowDialog($owner)
$owner.Close()

if ($result -eq [System.Windows.Forms.DialogResult]::OK) {
    [IO.File]::WriteAllText($OutFile, $dialog.SelectedPath, (New-Object System.Text.UTF8Encoding($false)))
} else {
    [IO.File]::WriteAllText($OutFile, 'CANCEL', (New-Object System.Text.UTF8Encoding($false)))
}
"""


def pick_folder():
    """弹出 Windows 原生文件夹选择框。"""
    if os.environ.get("WEBP_NOGUI"):
        return "error", None
    if os.name != "nt":
        return "error", None

    import subprocess
    import tempfile

    tmp_dir = Path(tempfile.gettempdir())
    tag = f"pickfolder_{os.getpid()}_{int(time.time())}"
    ps1 = tmp_dir / f"{tag}.ps1"
    out = tmp_dir / f"{tag}.txt"
    try:
        ps1.write_text(PICK_PS, encoding="utf-8-sig")
        if out.exists():
            out.unlink()
        subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
             "-File", str(ps1), str(out)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=600, check=False,
        )
        if not out.exists():
            return "error", None
        text = out.read_text(encoding="utf-8", errors="replace").strip()
        if not text or text == "CANCEL":
            return "cancel", None
        return "ok", text
    except Exception:
        return "error", None
    finally:
        for p in (ps1, out):
            try:
                p.unlink()
            except Exception:
                pass


def no_input_hint() -> None:
    exe = r'"D:\eric\WebP\python313\python.exe"'
    script = r'"D:\eric\WebP\webp_converter.py"'
    print(T(
        "\n检测到当前环境无法键盘输入（例如 VS Code 的 OUTPUT 面板是只读的），请改用下面任一方式：\n"
        f'  1) 命令行带路径运行：{exe} {script} "D:\\你的图片文件夹"\n'
        "  2) 在 VS Code 里右键脚本选 “在终端中运行 Python 文件”，或按 Ctrl+` 打开终端再运行\n"
        "  3) 直接把图片文件夹拖到 D:\\eric\\WebP\\run.bat 上\n",
        "\nNo keyboard input available here (e.g. VS Code read-only OUTPUT panel). Use one of:\n"
        f'  1) {exe} {script} "D:\\your_folder"\n'
        "  2) Run in a real terminal\n"
        "  3) Drag the folder onto D:\\eric\\WebP\\run.bat\n"
    ))


def iter_images(root: Path):
    """递归遍历所有图片文件。"""
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            p = Path(dirpath) / name
            if p.suffix.lower() in IMAGE_EXTS and p.is_file():
                yield p


def task_one(src: Path, dst: Path, target: int, min_quality: int, dry_run: bool, skip_existing: bool, inplace: bool):
    rel = src.relative_to(root_global)
    if src.suffix.lower() == ".webp" and inplace:
        return {"kind": "skip", "msg": "already webp", "rel": rel}
    if skip_existing and dst.exists():
        return {"kind": "skip", "msg": "exists", "rel": rel}
    if dry_run:
        return {"kind": "dry", "rel": rel}

    try:
        result = convert_image(src, target, min_quality)
        if result is None:
            return {"kind": "fail", "rel": rel, "reason": "cannot fit target size"}
        data, scale, quality = result
        write_bytes(dst, data)
        src_size = src.stat().st_size
        return {
            "kind": "ok",
            "rel": rel,
            "dst_name": dst.name,
            "src_size": src_size,
            "out_size": len(data),
            "scale": scale,
            "quality": quality
        }
    except Exception as exc:
        reason = str(exc).strip().splitlines()[0][:120]
        return {"kind": "fail", "rel": rel, "reason": reason}


root_global: Path


def main() -> int:
    global root_global
    ap = argparse.ArgumentParser(
        description="批量把文件夹（含子文件夹）中的图片转为 WebP，并限制单张体积。支持多线程。"
    )
    ap.add_argument("folder", nargs="?",
                    help="图片所在文件夹路径（不填会提示输入）/ image folder path")
    ap.add_argument("--size", type=float, default=500,
                    help="单张图片体积上限，单位 KB，默认 500 / max size in KB, default 500")
    ap.add_argument("--out",
                    help="输出目录（默认：与输入目录同级的 <文件夹名>_webp）/ output dir")
    ap.add_argument("--inplace", action="store_true",
                    help="直接写在原图旁边（同名 .webp）")
    ap.add_argument("--skip-existing", action="store_true",
                    help="目标文件已存在时跳过 / skip when target exists")
    ap.add_argument("--min-quality", type=int, default=70, choices=range(1, 96), metavar="1-95",
                    help="优先保住的质量下限，低于它宁可缩小分辨率，默认 70")
    ap.add_argument("--dry-run", action="store_true",
                    help="只统计不转换 / list files only")
    ap.add_argument("--workers", type=int, default=4,
                    help="并发线程数量，建议 2~8，默认 4")
    args = ap.parse_args()

    if args.folder:
        raw = args.folder
    elif sys.stdin and sys.stdin.isatty():
        try:
            raw = input(T("请输入图片文件夹路径：", "Image folder path: "))
        except (UnicodeDecodeError, EOFError, KeyboardInterrupt):
            print(T("\n[错误] 终端无法读取输入", "\n[ERROR] cannot read input"))
            return 2
        raw = raw.strip().strip('"').strip("'")
        if not raw:
            print(T("[错误] 没有输入路径", "[ERROR] no path given"))
            return 2
    else:
        status, picked = pick_folder()
        if status == "ok" and picked:
            raw = picked
        elif status == "cancel":
            print(T("已取消选择。", "Cancelled."))
            return 0
        else:
            try:
                raw = input(T("未能弹出选择框，请直接输入文件夹路径：",
                              "Could not open dialog; type the folder path: "))
                raw = raw.strip().strip('"').strip("'")
            except Exception:
                raw = ""
            if not raw:
                no_input_hint()
                return 2

    root = Path(raw).expanduser().resolve()
    root_global = root
    if not root.is_dir():
        print(T(f"[错误] 目录不存在：{root}", f"[ERROR] folder not found: {root}"))
        return 2

    target = int(args.size * 1024)
    if target <= 0:
        print(T("[错误] --size 必须大于 0", "[ERROR] --size must be > 0"))
        return 2

    if args.out:
        out_root = Path(args.out).expanduser().resolve()
    else:
        out_root = root.parent / f"{root.name}_webp"

    if not args.inplace and out_root == root:
        print(T("[错误] 输出目录不能等于输入目录，请改用 --inplace 或指定 --out",
                "[ERROR] output dir must differ from input dir; use --inplace or --out"))
        return 2

    files = list(iter_images(root))
    if not files:
        print(T(f"没有找到图片文件：{root}", f"No image files found in: {root}"))
        return 1

    print(T(f"输入目录：{root}", f"Input folder : {root}"))
    print(T(f"输出方式：{'原目录旁同名 .webp' if args.inplace else out_root}",
            f"Output mode  : {'next to originals' if args.inplace else out_root}"))
    print(T(f"体积上限：{args.size:g} KB（{target} 字节） / 共 {len(files)} 个图片文件",
            f"Size limit   : {args.size:g} KB ({target} bytes) / {len(files)} image files"))
    print(T(f"并发线程：{args.workers}", f"Workers      : {args.workers}\n"))

    ok = skipped = failed = 0
    before_total = after_total = 0
    failures = []
    started = time.time()

    tasks = []
    for src in files:
        rel = src.relative_to(root)
        dst = (src.with_suffix(".webp") if args.inplace
               else out_root / rel.with_suffix(".webp"))
        tasks.append((src, dst))

    idx_counter = 0
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = [
            executor.submit(task_one, s, d, target, args.min_quality, args.dry_run, args.skip_existing, args.inplace)
            for s, d in tasks
        ]
        for fut in as_completed(futures):
            idx_counter += 1
            r = fut.result()
            rel = r["rel"]
            with print_lock:
                if r["kind"] == "skip":
                    skipped += 1
                    print(T(f"[{idx_counter}/{len(files)}] 跳过：{rel}",
                            f"[{idx_counter}/{len(files)}] skip: {rel}"))
                elif r["kind"] == "dry":
                    print(T(f"[{idx_counter}/{len(files)}] 待转换：{rel}",
                            f"[{idx_counter}/{len(files)}] to convert: {rel}"))
                elif r["kind"] == "fail":
                    failed += 1
                    failures.append((rel, r["reason"]))
                    print(T(f"[{idx_counter}/{len(files)}] 失败：{rel} —— {r['reason']}",
                            f"[{idx_counter}/{len(files)}] fail: {rel} -- {r['reason']}"))
                elif r["kind"] == "ok":
                    ok += 1
                    before_total += r["src_size"]
                    after_total += r["out_size"]
                    extra = f" scale={r['scale'] * 100:.0f}%" if r["scale"] != 1.0 else ""
                    print(T(f"[{idx_counter}/{len(files)}] {rel} -> {r['dst_name']}  "
                            f"{human(r['src_size'])} -> {human(r['out_size'])}  q={r['quality']}{extra}",
                            f"[{idx_counter}/{len(files)}] {rel} -> {r['dst_name']}  "
                            f"{human(r['src_size'])} -> {human(r['out_size'])}  q={r['quality']}{extra}"))

    elapsed = time.time() - started
    print("\n" + "=" * 60)
    if args.dry_run:
        print(T(f"预检完成：{len(files)} 个文件待转换，用时 {elapsed:.1f}s",
                f"Dry run done: {len(files)} files, {elapsed:.1f}s"))
        return 0

    print(T(f"完成：成功 {ok}，跳过 {skipped}，失败 {failed}，用时 {elapsed:.1f}s",
            f"Done: ok {ok}, skipped {skipped}, failed {failed}, {elapsed:.1f}s"))
    if before_total and after_total:
        saved = before_total - after_total
        print(T(f"体积：{human(before_total)} -> {human(after_total)}，"
                f"共减少 {human(saved)}（{saved / before_total * 100:.1f}%）",
                f"Size : {human(before_total)} -> {human(after_total)}, "
                f"saved {human(saved)} ({saved / before_total * 100:.1f}%)"))
    if failures:
        print(T("\n失败清单：", "\nFailed files:"))
        for rel, reason in failures:
            print(f"  - {rel}: {reason}")
    print(T(f"输出位置：{'原图所在目录' if args.inplace else out_root}",
            f"Output  : {'next to originals' if args.inplace else out_root}"))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    LANG_ZH = prepare_output()
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print(T("\n已取消", "\nCancelled"))
        sys.exit(130)
