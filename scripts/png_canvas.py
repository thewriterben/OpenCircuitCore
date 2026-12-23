#!/usr/bin/env python3
"""A small drawing surface that writes PNG. Stdlib only.

OpenBuildCore takes a png, jpg, jpeg or webp as the picture of a build step.
KiCad exports SVG, and CI has no KiCad. An imaging package would be the first
thing these scripts need installed, and its lettering changes with its version.
What a board drawing needs is small enough to write down: fill a shape, and put
words beside it.

There is one operation, `Canvas.fill`: paint the inside of closed loops of
points, with smooth edges. A line is a loop around it. A letter is a few lines.

Coordinates are pixels, x to the right and y down.
"""

from __future__ import annotations

import math
import struct
import zlib
from collections import defaultdict

# Each pixel row is sampled on this many lines; along a line, cover is exact.
SAMPLES = 4

# The lettering. Each line is a character and its pen strokes; each stroke is a
# run of points, two characters a point: across, then up. A digit is a whole
# step and a letter the half step after it (a = 0.5, b = 1.5 ... i = 8.5). Small
# letters stand on 2 and reach 6, capitals reach 8, tails go down to 0. A corner
# inside a stroke is drawn round; a corner where two strokes meet stays sharp.
LETTERS = r"""
A 0228 2842 1434
B 0208 08d8d505 05454202
C 4g480802424d
D 0208 08484202
E 0802 08d8 0535 02d2
F 0802 08d8 0535
G 4g4808024245 45c5
H 0208 4248 0545
I 0828 1812 0222
J 3832020d
K 0208 4804 bf42
L 0802 02d2
M 0208 08c4 c458 5852
N 0208 0842 4248
O 050848420205
P 0208 08484e0e
Q 050848420205 cdeb
R 0208 08484e0e 2e42
S 4g4808054542020d
T 0848 2822
U 08024248
V 0822 2248
W 08b2 b238 38e2 e268
X 0248 0842
Y 0825 4825 2522
Z 0848 4802 0242
a a63632 34040232
b 0802 06363202
c 36060232
d 3832 36060232
e 0434 3436060232
f c81812 06c6
g 36060232 363000
h 0802 063632
i 0602 08
j b6b000 b8
k 0802 360d 1e32
l 0802b2
m 0602 06c6c2 c65652
n 0602 063632
o 040636320204
p 0600 06363202
q 3630 36060232
r 0602 0d0626
s 360604343202
t 1812c2 06c6
u 060232 3632
v 06b2 b236
w 0612 12c6 c642 4256
x 0632 0236
y 06b2 36a0
z 0636 3602 0232
0 0508d8d20205
1 0g28 2822
2 0g08d8df02 02d2
3 0g08d8d5b5 b5d5d2020d
4 3832 3804 0444
5 08d8 080f 0fdfd2020d
6 dgd80802d2d505
7 08d8 d812
8 0d05d5d2020d 0g08d8d5050g
9 0d02d2d80805d5
. 02
, a201
: 02 05
; a201 a5
- 0e2e
_ 0141
+ 0545 2327
− 0545
± 0646 2428 0242
× addg agdd
= 0444 0646
< d705 05d3
> 07d5 d503
/ 0138
( b90703b1
) 09b7b301
' 080g
" 080g 181g
! 080e 02
? 0g08d8d5b5b4 b2
% 0248 0708b8bg0g07 c3cd4d42c2c3
& 42aga8c8cg0e02c24e
# 12b8 32d8 0444 0646
° 0708b8bg0g07
Ω 02b2 b2b30e08484ec3c2 c242
µ 0600 060232 3632
→ 0545 cg45 cd45
"""
CAPITAL = 6.0  # steps from the line a letter stands on to the top of a capital
GAP = 1.7      # steps between two letters
SPACE = 1.2    # steps a space is wide, besides the gap after it
REGULAR, BOLD = 0.8, 1.2  # pen width, in steps


def _step(char: str) -> float:
    return float(char) if char.isdigit() else ord(char) - ord("a") + 0.5


STROKES = {" ": []}
for _line in LETTERS.strip().splitlines():
    _char, *_strokes = _line.split()
    STROKES[_char] = [
        [(_step(s[i]), _step(s[i + 1])) for i in range(0, len(s), 2)] for s in _strokes
    ]


def missing_letters(text: str) -> list[str]:
    """The characters of `text` this lettering cannot draw."""
    return sorted({char for char in text if char not in STROKES})


def text_width(text: str, height: float) -> float:
    """How wide `text` is when a capital is `height` tall."""
    steps = sum(_width(char) + GAP for char in text) - GAP
    return steps * height / CAPITAL


def _width(char: str) -> float:
    strokes = STROKES[char]
    return max((x for stroke in strokes for x, _ in stroke), default=SPACE)


def _rounded(points: list, radius: float = 2.0) -> list:
    """A pen stroke with its inner corners rounded. Its two ends stay put."""
    if len(points) < 3:
        return points
    out, last = [points[0]], len(points) - 1
    for i in range(1, last):
        (ax, ay), (bx, by), (cx, cy) = points[i - 1:i + 2]
        before, after = math.dist(points[i - 1], points[i]), math.dist(points[i], points[i + 1])
        cut = min(radius, before / (1 if i == 1 else 2), after / (1 if i == last - 1 else 2))
        sx, sy = bx + (ax - bx) * cut / before, by + (ay - by) * cut / before
        ex, ey = bx + (cx - bx) * cut / after, by + (cy - by) * cut / after
        for k in range(7):
            t = k / 6
            out.append(((1 - t) ** 2 * sx + 2 * t * (1 - t) * bx + t * t * ex,
                        (1 - t) ** 2 * sy + 2 * t * (1 - t) * by + t * t * ey))
    return out + [points[-1]]


def round_rect(x, y, width, height, radius=0.0, turn=0.0) -> list:
    """The loop of a rectangle centred on x, y with rounded corners.

    A circle is one whose radius is half its width. `turn` is in degrees,
    counter-clockwise as seen, the way KiCad counts.
    """
    radius = min(radius, width / 2, height / 2)
    cos, sin = math.cos(math.radians(turn)), math.sin(math.radians(turn))
    steps = 12 if radius > 0 else 0
    loop = []
    for quarter, (sx, sy) in enumerate(((1, 1), (-1, 1), (-1, -1), (1, -1))):
        for k in range(steps + 1):
            angle = math.radians(90 * (quarter + (k / steps if steps else 0)))
            px = sx * (width / 2 - radius) + radius * math.cos(angle)
            py = sy * (height / 2 - radius) + radius * math.sin(angle)
            loop.append((x + px * cos + py * sin, y - px * sin + py * cos))
    return loop


def _around(p, q, radius) -> list:
    """The loop around a line from p to q with round ends."""
    along = math.atan2(q[1] - p[1], q[0] - p[0])
    loop = []
    for (x, y), first in ((q, -90), (p, 90)):
        for k in range(11):
            angle = along + math.radians(first + 18 * k)
            loop.append((x + radius * math.cos(angle), y + radius * math.sin(angle)))
    return loop


class Canvas:
    def __init__(self, width: int, height: int, colour):
        self.width, self.height = width, height
        self.rows = [bytearray(bytes(colour) * width) for _ in range(height)]

    def fill(self, loops, colour, holes: bool = False) -> None:
        """Paint the inside of the loops.

        Loops that overlap paint their area once, so a word is one shape and its
        joints do not show. With `holes`, a loop inside another is left open.
        """
        crossings = defaultdict(list)
        for loop in loops:
            for (x0, y0), (x1, y1) in zip(loop, loop[1:] + loop[:1]):
                way = 1
                if y0 > y1:
                    x0, y0, x1, y1, way = x1, y1, x0, y0, -1
                first = max(0, math.ceil(y0 * SAMPLES - 0.5))
                last = min(self.height * SAMPLES, math.ceil(y1 * SAMPLES - 0.5))
                for line in range(first, last):
                    x = x0 + ((line + 0.5) / SAMPLES - y0) * (x1 - x0) / (y1 - y0)
                    crossings[line].append((min(max(x, 0.0), self.width), way))
        for row in sorted({line // SAMPLES for line in crossings}):
            self._fill_row(row, [crossings.get(row * SAMPLES + k, ()) for k in range(SAMPLES)],
                           colour, holes)

    def _fill_row(self, row, lines, colour, holes) -> None:
        single = defaultdict(float)  # cover of one pixel at the end of a span
        change = defaultdict(float)  # cover that begins or ends at a pixel
        for line in lines:
            inside = 0
            for x, way in sorted(line):
                was = inside
                inside = 1 - inside if holes else inside + way
                if not was:
                    start = x
                elif not inside:
                    a, b = int(start), int(x)
                    if a == b:
                        single[a] += (x - start) / SAMPLES
                    else:
                        single[a] += (a + 1 - start) / SAMPLES
                        single[b] += (x - b) / SAMPLES
                        change[a + 1] += 1 / SAMPLES
                        change[b] -= 1 / SAMPLES
        stops = sorted({*single, *(pixel + 1 for pixel in single), *change})
        cover, pixels = 0.0, self.rows[row]
        for here, there in zip(stops, stops[1:]):
            cover += change.get(here, 0.0)
            amount = cover + single.get(here, 0.0)
            there = min(there, self.width)
            if amount > 0.998:
                pixels[3 * here:3 * there] = bytes(colour) * (there - here)
            elif amount > 0.002:
                for i in range(3 * here, 3 * there):
                    pixels[i] = round(pixels[i] + (colour[i % 3] - pixels[i]) * amount)

    def line(self, points, width, colour) -> None:
        """A line through the points, with round ends and joints."""
        pairs = zip(points, points[1:]) if len(points) > 1 else [(points[0], points[0])]
        self.fill([_around(p, q, width / 2) for p, q in pairs], colour)

    def text(self, x, y, text, height, colour, pen: float = REGULAR) -> None:
        """Write `text` from x to the right, standing on y, capitals `height` tall."""
        step, loops = height / CAPITAL, []
        for char in text:
            for stroke in STROKES[char]:
                points = [(x + px * step, y - (py - 2) * step) for px, py in _rounded(stroke)]
                pairs = zip(points, points[1:]) if len(points) > 1 else [(points[0],) * 2]
                loops += [_around(p, q, pen * step / 2) for p, q in pairs]
            x += (_width(char) + GAP) * step
        self.fill(loops, colour)

    def png(self) -> bytes:
        def chunk(kind: bytes, data: bytes) -> bytes:
            return (struct.pack(">I", len(data)) + kind + data
                    + struct.pack(">I", zlib.crc32(kind + data)))

        head = struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0)
        rows = b"".join(b"\0" + bytes(row) for row in self.rows)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head)
                + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))
