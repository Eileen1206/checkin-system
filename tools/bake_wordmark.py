#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把字型裡的字母輪廓烤成 SVG 路徑，產生登入頁的 ZX 字標。

為什麼不直接用網頁字型：字標是品牌，不該因為 Google Fonts 載不到就變成
系統預設字。烤成路徑之後檔案只有幾百 bytes，也不用多一次請求。

目前用的是 Anybody ExtraExpanded Black Italic（SIL OFL，商用可）。
要換字型或改字：

    pip install fonttools
    # 1. 從 Google Fonts 取得該字型的 ttf 網址（注意是具體的字重／寬度，
    #    不要給範圍，才會拿到靜態實例）
    curl -s "https://fonts.googleapis.com/css2?family=Anybody:ital,wdth,wght@1,150,900"
    # 2. 下載並烤出路徑
    curl -s -o /tmp/f.ttf "<上一步印出來的 ttf 網址>"
    python tools/bake_wordmark.py --font /tmp/f.ttf

把印出來的 viewBox 與 path 貼回 templates/registration/login.html 的字標
區塊，以及 static/img/zx.svg（favicon，方形深底版）。
"""
import argparse
import math

from fontTools.misc.transform import Transform
from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont


def bake(font_path, text='ZX', track_em=-0.09, skew_deg=-10, decimals=1):
    """回傳 (path_d, viewBox, 字母交界的 x)。

    track_em 是字距（em 的倍數，負值收緊），skew_deg 是在字型本身的斜體
    之外再加的傾斜 —— 參考的賽車字標都比一般斜體更倒。
    """
    font = TTFont(font_path)
    upm = font['head'].unitsPerEm
    glyphs = font.getGlyphSet()
    cmap = font.getBestCmap()
    k = math.tan(math.radians(skew_deg))
    track = track_em * upm

    def fmt(v):
        return f'{v:.{decimals}f}'.rstrip('0').rstrip('.')

    # 字型座標是 y 朝上、SVG 是 y 朝下，翻向時順便把額外傾斜烤進去
    def place(offset):
        return Transform(1, 0, -k, -1, offset, 0)

    parts, pen_x, bounds, junction = [], 0.0, None, None
    prev_right = None
    for ch in text:
        name = cmap[ord(ch)]
        tf = place(pen_x)

        pen = SVGPathPen(glyphs, ntos=fmt)
        glyphs[name].draw(TransformPen(pen, tf))
        parts.append(pen.getCommands())

        bp = BoundsPen(glyphs)
        glyphs[name].draw(TransformPen(bp, tf))
        if bp.bounds:
            bounds = bp.bounds if bounds is None else (
                min(bounds[0], bp.bounds[0]), min(bounds[1], bp.bounds[1]),
                max(bounds[2], bp.bounds[2]), max(bounds[3], bp.bounds[3]))
            if prev_right is not None and junction is None:
                junction = (prev_right + bp.bounds[0]) / 2
            prev_right = bp.bounds[2]

        pen_x += font['hmtx'][name][0] + track

    x0, y0, x1, y1 = bounds
    view = (round(x0), round(y0), round(x1 - x0), round(y1 - y0))
    return ' '.join(parts), view, junction, upm


def cut_path(junction, view, width_em, upm, lean_ratio=0.40):
    """兩個字母之間那一刀。走 mask，字母才能自由重疊、黑白底都成立。"""
    w = upm * width_em
    x = junction - w / 2
    top, height = view[1], view[3]
    lean = -height * lean_ratio
    return (f'M{round(x)} {top - 10}L{round(x + w)} {top - 10}'
            f'L{round(x + w + lean)} {top + height + 10}'
            f'L{round(x + lean)} {top + height + 10}Z')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--font', required=True, help='靜態實例的 .ttf')
    ap.add_argument('--text', default='ZX')
    ap.add_argument('--track', type=float, default=-0.09, help='字距（em）')
    ap.add_argument('--skew', type=float, default=-10, help='額外傾斜（度）')
    ap.add_argument('--cut', type=float, default=0.034,
                    help='字母之間那一刀的寬度（em），0 表示不切')
    args = ap.parse_args()

    d, view, junction, upm = bake(args.font, args.text, args.track, args.skew)
    print('viewBox =', ' '.join(str(v) for v in view))
    print('path    =', d)
    if args.cut and junction is not None:
        print('cut     =', cut_path(junction, view, args.cut, upm))
    font = TTFont(args.font)
    print('font    =', font['name'].getDebugName(4))
    print('licence =', font['name'].getDebugName(13) or font['name'].getDebugName(0))


if __name__ == '__main__':
    main()
