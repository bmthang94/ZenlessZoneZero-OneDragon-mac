"""Convert PNG captures to WebP for archival and full-screen fixtures.

The PNGs are retained. NumPy file I/O supports paths with Chinese characters.

Usage:
  python convert_to_webp.py <image.png>              Convert in place at quality 90
  python convert_to_webp.py <directory>              Batch convert at quality 90
  python convert_to_webp.py <image.png> -o <dir>     Write the WebP to another directory
  python convert_to_webp.py <image.png> -q 101       Use lossless WebP

Quality 90 usually preserves full-screen recognition results. Try quality 101
or keep the PNG for precision-sensitive images or small OCR text.
"""
import argparse
from pathlib import Path

import cv2
import numpy as np


def convert(target: Path, quality: int, out_dir: Path | None) -> None:
    paths = [target] if target.is_file() else sorted(target.glob("*.png"))
    assert paths, f"No PNG files found: {target}"
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
    tot_p = tot_w = 0
    for p in paths:
        img = cv2.imdecode(np.fromfile(str(p), dtype=np.uint8), cv2.IMREAD_COLOR)
        assert img is not None, f"Could not read: {p}"
        sp = p.stat().st_size
        ok, buf = cv2.imencode(".webp", img, [cv2.IMWRITE_WEBP_QUALITY, quality])
        assert ok, f"Could not encode: {p}"
        w = p.with_suffix(".webp") if out_dir is None else out_dir / p.with_suffix(".webp").name
        if w.exists():
            print(f"⚠️ Replacing existing fixture: {w}. Check test references before overwriting it (see zzz-od-dev-screen-onboarding).")
        buf.tofile(str(w))
        sw = w.stat().st_size
        tot_p += sp
        tot_w += sw
        print(f"{p.name}: {sp // 1024}K -> {sw // 1024}K" + ("" if out_dir is None else f"  ({w})"))
    if len(paths) > 1:
        print(f"Total for {len(paths)} images: {tot_p / 1048576:.1f}M -> {tot_w / 1048576:.1f}M ({(1 - tot_w / tot_p) * 100:.0f}% smaller)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Convert PNG captures to WebP for full-screen fixtures. Supports paths with Chinese characters and keeps the original PNGs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Quality 90 usually preserves full-screen recognition. Use quality 101 (lossless) or keep the PNG for minimap precision or small OCR text.",
    )
    parser.add_argument("path", help="A PNG file or directory of PNG files")
    parser.add_argument("-q", "--quality", type=int, default=90, help="WebP quality from 0 to 101 (default: 90, lossless: 101)")
    parser.add_argument("-o", "--out", help="Output directory. Defaults to the source directory.")
    args = parser.parse_args()
    convert(Path(args.path), args.quality, Path(args.out) if args.out else None)
