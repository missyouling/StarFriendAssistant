"""Locate the search form on a fresh frame before using its coordinates."""
import cv2
import numpy as np
from PIL import Image

from page_positions import REFERENCE_SIZE, around, locate_template, normalized

TITLE = (385, 490, 875, 620)
ICON = (990, 790, 1085, 890)
SCALES = (1., .92, 1.08, .84, 1.16)


class FriendSearch:
    def __init__(self, assets, positions):
        self.positions = positions
        self.templates = {}
        for name, filename in (('title', 'title_reference.png'), ('filled', 'clear_icon.png'),
                               ('empty', 'search_icon.png')):
            with Image.open(assets / filename) as image:
                self.templates[name] = np.asarray(image.convert('RGB'))

    def locate(self, image, force=False):
        screen = normalized(image, REFERENCE_SIZE)
        frame = np.asarray(screen)
        cached_title = None if force else self.positions.box('title')
        title = self.find(frame, 'title', cached_title or TITLE, (75, 135, 1185, 1060), .85,
                          exact_limit=15)
        if title is None:
            raise RuntimeError('未识别到“星空寻友”标题，请打开寻友页后重试。')
        _, title_box = title
        dx, dy = title_box[0] - TITLE[0], title_box[1] - TITLE[1]
        expected = (ICON[0] + dx, ICON[1] + dy, ICON[2] + dx, ICON[3] + dy)
        icon_region = (max(0, expected[0]-400), max(title_box[3], expected[1]-320),
                       REFERENCE_SIZE[0], min(REFERENCE_SIZE[1], expected[3]+350))
        hits = []
        for state in ('filled', 'empty'):
            cached = None if force else self.positions.box(state)
            hit = self.find(frame, state, cached or expected, icon_region, .89, exact_limit=6)
            if hit:
                hits.append((*hit, state))
        hits.sort(reverse=True)
        if not hits or (len(hits) > 1 and hits[0][0] - hits[1][0] < .06):
            raise RuntimeError('无法唯一识别寻友输入框的清除或搜索图标，请检查页面。')
        _, box, state = hits[0]
        if box[1] < title_box[3]:
            raise RuntimeError('寻友输入框位置与标题不一致。')
        view = SearchView(screen, box, state)
        x, y = view.point((360, 840))
        if not (0 <= x < screen.width and 0 <= y < screen.height):
            raise RuntimeError('寻友输入位置超出画面。')
        self.positions.save(replace=force, title=title_box, **{state: box})
        return view

    def find(self, frame, name, expected, region, threshold, exact_limit):
        template = self.templates[name]
        x1, y1, x2, y2 = expected
        left, top, right, bottom = region
        if left <= x1 < x2 <= right and top <= y1 < y2 <= bottom:
            patch = frame[y1:y2, x1:x2]
            if patch.shape == template.shape:
                distance = np.abs(patch.astype(np.int16) - template).mean()
                if distance < exact_limit:
                    return 1. - float(distance) / 255, expected
            local = around(expected, 75, REFERENCE_SIZE)
            local = (max(left, local[0]), max(top, local[1]),
                     min(right, local[2]), min(bottom, local[3]))
            found = locate_template(frame, template, local, threshold, SCALES)
            if found:
                return found
        return locate_template(frame, template, region, threshold, SCALES)


class SearchView:
    def __init__(self, screen, icon, state):
        self.screen = screen
        self.state = state
        self.sx = (icon[2] - icon[0]) / (ICON[2] - ICON[0])
        self.sy = (icon[3] - icon[1]) / (ICON[3] - ICON[1])
        self.dx = icon[0] - ICON[0] * self.sx
        self.dy = icon[1] - ICON[1] * self.sy
        self.image = self.shifted()

    def point(self, point):
        x, y = point
        return round(self.sx*x + self.dx), round(self.sy*y + self.dy)

    def shifted(self, dx=0, dy=0):
        if (self.sx, self.sy, self.dx, self.dy, dx, dy) == (1, 1, 0, 0, 0, 0):
            return self.screen
        return self.screen.transform(REFERENCE_SIZE, Image.Transform.AFFINE,
                                     (self.sx, 0, self.dx + dx*self.sx,
                                      0, self.sy, self.dy + dy*self.sy), Image.Resampling.BICUBIC)

    def result(self):
        """Return a result crop aligned to the existing OCR and its live tap point."""
        left, top, right, bottom = (550, 905, 1240, 1640)
        r, g, b = np.moveaxis(np.asarray(self.image)[top:bottom, left:right].astype(np.int16), 2, 0)
        masks = {'blue': (b > 190) & (g > 150) & (b-r > 80),
                 'orange': (r > 180) & (r-b > 30) & (r > g)}
        candidates = []
        for color, mask in masks.items():
            count, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
            for x, y, width, height, area in stats[1:count]:
                center = left + x + width//2, top + y + height//2
                if 125 <= width <= 365 and 45 <= height <= 140 and area >= .60*width*height:
                    candidates.append((color, center))
                elif (color == 'orange' and 210 <= width <= 340 and 170 <= height <= 250
                      and area >= .52*width*height):
                    # Sent status can be attached to the card above the action row.
                    candidates.append((color, (center[0]-8, center[1]+38)))
        if len(candidates) > 1:
            raise RuntimeError('寻友结果区域出现多个可能的按钮，无法确认操作目标。')
        if not candidates:
            return 'unknown', self.image, None
        color, (x, y) = candidates[0]
        return color, self.shifted(x-1003, y-1152), self.point((x, y))
