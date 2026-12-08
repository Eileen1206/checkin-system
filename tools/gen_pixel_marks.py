# -*- coding: utf-8 -*-
"""產生登入頁的像素圖素（車標與小車），輸出到 static/img/marks/。

用幾何基元畫，比手刻 ASCII 準。要加品牌就在 MARKS 補一個函式再跑：

    python tools/gen_pixel_marks.py
"""
import math
import os

N = 18                      # 畫布 18x18
INK, HOLE = 'K', '.'


def blank():
    return [[HOLE] * N for _ in range(N)]


def _d(x, y, cx, cy, sx=1.0, sy=1.0):
    return math.hypot((x + .5 - cx) / sx, (y + .5 - cy) / sy)


def ring(g, cx, cy, ro, ri, sx=1.0, sy=1.0, ch=INK):
    for y in range(N):
        for x in range(N):
            if ri < _d(x, y, cx, cy, sx, sy) <= ro:
                g[y][x] = ch


def _ed(x, y, cx, cy, rx, ry):
    return math.hypot((x + .5 - cx) / rx, (y + .5 - cy) / ry)


def ell(g, cx, cy, rx, ry, t=1.3, ch=INK):
    """橢圓環：rx/ry 是外緣半徑，t 是框線粗細（格）。"""
    for y in range(N):
        for x in range(N):
            if (_ed(x, y, cx, cy, rx, ry) <= 1.0
                    and _ed(x, y, cx, cy, max(rx - t, .3), max(ry - t, .3)) > 1.0):
                g[y][x] = ch


def disc(g, cx, cy, r, sx=1.0, sy=1.0, ch=INK):
    for y in range(N):
        for x in range(N):
            if _d(x, y, cx, cy, sx, sy) <= r:
                g[y][x] = ch


def box(g, x0, y0, x1, y1, ch=INK):
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            if 0 <= x < N and 0 <= y < N:
                g[y][x] = ch


def seg(g, x0, y0, x1, y1, w=1, ch=INK):
    """粗細 w 的線段。"""
    steps = int(max(abs(x1 - x0), abs(y1 - y0)) * 4) + 1
    for i in range(steps + 1):
        t = i / steps
        px, py = x0 + (x1 - x0) * t, y0 + (y1 - y0) * t
        for dy in range(w):
            for dx in range(w):
                x, y = int(px) + dx, int(py) + dy
                if 0 <= x < N and 0 <= y < N:
                    g[y][x] = ch


def stamp(g, x0, y0, art, ch=INK):
    for i, line in enumerate(art):
        for j, c in enumerate(line):
            if c != '.':
                g[y0 + i][x0 + j] = ch


def only_inside(g, cx, cy, r, sx=1.0, sy=1.0):
    """把圓外的東西擦掉。"""
    for y in range(N):
        for x in range(N):
            if _d(x, y, cx, cy, sx, sy) > r:
                g[y][x] = HOLE


C = 9.0   # 中心

# --- BMW：外環＋四分割，對角兩塊填滿 ---
def bmw():
    g = blank()
    ring(g, C, C, 8.6, 6.4)
    for y in range(N):
        for x in range(N):
            if _d(x, y, C, C) <= 6.4:
                right = x + .5 > C
                below = y + .5 > C
                if right != below:          # 右上、左下
                    g[y][x] = INK
    return g


# --- 賓士：三芒星 ---
def benz():
    g = blank()
    ring(g, C, C, 8.6, 7.0)
    seg(g, C - 1, 1.5, C - 1, C - 1, w=2)                       # 上
    seg(g, C - 1, C - 1, C - 7.2, C + 3.2, w=2)                 # 左下
    seg(g, C - 1, C - 1, C + 5.2, C + 3.2, w=2)                 # 右下
    only_inside(g, C, C, 8.6)
    ring(g, C, C, 8.6, 7.0)
    return g


# --- 豐田：三個橢圓交疊 ---
def toyota():
    g = blank()
    ell(g, C, C, 8.8, 6.4, t=1.2)         # 外（橫）
    ell(g, C, C + 2.0, 3.8, 4.4, t=1.0)   # 內（直）
    ell(g, C, C - 3.4, 6.0, 2.2, t=1.0)   # 上（橫）
    return g


# --- 本田：圓角方框＋H ---
H_ART = ['K..K', 'K..K', 'KKKK', 'K..K', 'K..K']
def honda():
    g = blank()
    ring(g, C, C, 8.6, 6.8, sx=0.92, sy=1.0)
    stamp(g, 7, 7, H_ART)
    return g


# --- 日產：圓環＋橫槓 ---
def nissan():
    g = blank()
    ring(g, C, C, 8.6, 6.6)
    box(g, 0, 7, N - 1, 10)
    box(g, 4, 8, 13, 9, HOLE)
    box(g, 0, 7, 1, 10)
    box(g, 16, 7, 17, 10)
    return g


# --- 三菱：三個菱形 ---
def _diamond(g, cx, cy, r):
    for y in range(N):
        for x in range(N):
            if abs(x + .5 - cx) + abs(y + .5 - cy) <= r:
                g[y][x] = INK


def mitsubishi():
    g = blank()
    _diamond(g, C, 4.4, 4.0)
    _diamond(g, C - 4.0, 11.4, 4.0)
    _diamond(g, C + 4.0, 11.4, 4.0)
    return g


# --- 馬自達：橢圓環＋翅膀 V ---
MAZDA_V = [
    'K.......K',
    '.K.....K.',
    '..K...K..',
    '..K...K..',
    '...K.K...',
    '....K....',
]
def mazda():
    g = blank()
    ell(g, C, C, 8.6, 5.8, t=1.4)
    stamp(g, 5, 6, MAZDA_V)
    return g


# --- 福斯：圓環＋V、W ---
VW_ART = [
    'K.......K',
    '.K.....K.',
    '..K...K..',
    '...K.K...',
    '....K....',
    '.........',
    'K...K...K',
    '.K.K.K.K.',
    '..K...K..',
]
def vw():
    g = blank()
    ring(g, C, C, 8.6, 6.8)
    stamp(g, 5, 5, VW_ART)
    return g


CAR = [
    '........KKKKKKKKK.........',
    '.......KKCCCCCCCKK........',
    '......KKCCCCCCCCCKK.......',
    '.....KKCCCCCCCCCCCKK......',
    '.KKKKKKKKKKKKKKKKKKKKKKK..',
    '.KSSSSSSSSSSSSSSSSSSSSSK..',
    '.KSSSSSSSSSSSSSSSSSSSSSK..',
    '.KSSSSSSSSSSSSSSSSSSSSSK..',
    '.KKKKKKKKKKKKKKKKKKKKKKK..',
    '...KKKK.........KKKK......',
    '..KKKKKK.......KKKKKK.....',
    '..KKCCKK.......KKCCKK.....',
    '..KKKKKK.......KKKKKK.....',
    '...KKKK.........KKKK......',
]

MARKS = {
    'bmw': bmw(), 'benz': benz(), 'toyota': toyota(), 'honda': honda(),
    'nissan': nissan(), 'mitsubishi': mitsubishi(), 'mazda': mazda(), 'vw': vw(),
}

PAL = {
    'K': '#2F3B2F',   # 墨綠黑（同側欄）
    'S': '#5E6E5E',   # 鼠尾草綠（同主要按鈕）
    'C': '#F5F0E8',   # 米白（同背景）
}


def to_svg(g):
    h, w = len(g), len(g[0])
    parts = []
    for y, row in enumerate(g):
        x = 0
        while x < w:
            if row[x] == HOLE:
                x += 1
                continue
            run = 1
            while x + run < w and row[x + run] == row[x]:
                run += 1
            fill = PAL[row[x]]
            extra = '' if fill == PAL['K'] else f' fill="{fill}"'
            parts.append(f'<rect x="{x}" y="{y}" width="{run}" height="1"{extra}/>')
            x += run
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" '
            f'fill="{PAL["K"]}" shape-rendering="crispEdges" aria-hidden="true">'
            + ''.join(parts) + '</svg>')


OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   'static', 'img', 'marks')

if __name__ == '__main__':
    os.makedirs(OUT, exist_ok=True)
    assets = dict(MARKS)
    assets['car'] = [list(r) for r in CAR]
    for name, g in assets.items():
        width = len(g[0])
        assert all(len(r) == width for r in g), name
        with open(os.path.join(OUT, f'{name}.svg'), 'w', encoding='utf-8') as fh:
            fh.write(to_svg(g))
    print(f'{len(assets)} 個圖素 → {OUT}')
