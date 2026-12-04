"""Fit and revalidate the isometric 4-by-6 garden on a resized viewport."""
from dataclasses import dataclass
from itertools import product

import cv2
import numpy as np


@dataclass(frozen=True)
class BoardLayout:
    x: float
    y: float
    dx: float
    dy: float

    def point(self, row, column):
        return round(self.x + self.dx * (column - row)), round(self.y + self.dy * (column + row))

    def translated(self, x, y):
        return BoardLayout(self.x + x, self.y + y, self.dx, self.dy)


def board_is_visible(layout, frame):
    height, width = frame.shape[:2]
    return all(8 <= x - layout.dx * .9 and x + layout.dx * .9 < width - 8 and
               120 <= y - layout.dy * .9 and y + layout.dy * .9 < height - 25
               for x, y in (layout.point(row, column) for row in (0, 5) for column in (0, 3)))


def plot_center_is_safe(x, y, width, height, *, extra_margin=0):
    margin = 48 + extra_margin
    return margin <= x < width - margin and 120 <= y < height - 25


def board_centers_are_safe(layout, frame, *, clipped=False):
    height, width = frame.shape[:2]
    # Allow for fit uncertainty near an edge when the full outline is missing.
    extra_margin = round(.15 * layout.dx) if clipped else 0
    return all(plot_center_is_safe(*layout.point(row, column), width, height, extra_margin=extra_margin)
               for row, column in product((0, 5), (0, 3)))


def soil_pixels(frame):
    hue, saturation, brightness = cv2.split(cv2.cvtColor(frame, cv2.COLOR_BGR2HSV))
    return (hue >= 6) & (hue < 28) & (saturation > 65) & (brightness > 35) & (brightness < 210)


def seam_evidence(gray, candidates):
    """Verify both directions of the ridges between rows of diamond plots."""
    results = []
    x, y, dx, dy = candidates.T
    phases = np.array((-.23, -.145, -.055, .035, .125, .22))
    for axis, count, length in ((0, 3, 6), (1, 5, 4)):
        seam, across, sample = np.mgrid[:count, :length, :len(phases)].reshape(3, -1)
        offset = seam + .5 + phases[sample]
        column, row = (offset, across) if axis == 0 else (across, offset)
        px = np.rint(x[:, None] + dx[:, None] * (column - row)).astype(np.int32)
        py = np.rint(y[:, None] + dy[:, None] * (column + row)).astype(np.int32)
        patches = gray[py.clip(0, gray.shape[0]-1), px.clip(0, gray.shape[1]-1)]
        patches = patches.reshape(len(candidates), -1, len(phases)).astype(np.int16)
        lip = patches[:, :, 2:4].max(axis=2)
        left = patches[:, :, :2].min(axis=2)
        right = patches[:, :, 4:].min(axis=2)
        strength = np.median(lip - np.minimum(left, right), axis=1)
        support = ((lip - np.maximum(left, right)) >= 6).mean(axis=1)
        results.append((strength, support))
    return np.min(results, axis=0)


def soil_support(soil, layout):
    supported = 0
    height, width = soil.shape
    for row, column in product(range(6), range(4)):
        x, y = layout.point(row, column)
        gap = round(layout.dx * .34)
        if not 3 <= y < height - 5:
            continue
        patches = [soil[y-3:y+6, side-4:side+5] for side in (x-gap, x+gap)
                   if 4 <= side < width - 4]
        supported += any(patch.mean() >= .65 for patch in patches)
    return supported


def layout_guesses(soil, *, clipped=False):
    mask = soil.astype(np.uint8)
    mask[:700] = 0
    mask[1780:] = 0
    if clipped:
        # Thin ridges and diagnostic lines can split the soil into several blobs.
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:3]:
        if cv2.contourArea(contour) < 36_000:
            break
        left, top, width, height = cv2.boundingRect(contour)
        if clipped and left > 6 and left + width < mask.shape[1] - 6:
            continue
        shape = np.zeros((height, width), np.uint8)
        cv2.drawContours(shape, [contour - (left, top)], 0, 1, cv2.FILLED)
        y, x = np.nonzero(shape[::4, ::4])
        x, y = x * 4 + left, y * 4 + top
        fits = []
        for slope in np.arange(.37, .66, .02):
            start_col, end_col = np.quantile((x + y / slope) / 2, (.02, .98))
            start_row, end_row = np.quantile((-x + y / slope) / 2, (.02, .98))
            col_size, row_size = (end_col - start_col) / 4, (end_row - start_row) / 6
            if not .84 <= col_size / max(1, row_size) <= 1.18:
                continue
            col, row = start_col + col_size / 2, start_row + row_size / 2
            dx = (col_size + row_size) / 2
            fits.append((col_size * row_size * slope, (col - row, (col + row) * slope, dx, dx * slope)))
        if fits:
            yield min(fits)[1], (left, left + width - 1)


def fit_open_board(frame):
    """Fit the full grid from soil and seams, before checking the bottom rim."""
    soil = soil_pixels(frame)
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    guesses = list(layout_guesses(soil, clipped=True))
    clipped = bool(guesses)
    if clipped:
        delta = np.array(list(product(range(-16, 17, 4), range(-24, 21, 2),
                                      range(-8, 9, 2), range(-8, 7, 2))))
    else:
        guesses = layout_guesses(soil)
        delta = np.array(list(product(range(-12, 13, 4), range(-24, 17, 4),
                                      range(-8, 7, 2), range(-7, 4))))
    for guess, (left, right) in guesses:
        candidates = delta + guess
        strength, support = seam_evidence(gray, candidates)
        # Prefer fits near the outline when a shifted set hits the same ridges.
        shift_penalty = np.abs(delta) @ np.array((.12, .26, .55, .35))
        scores = np.minimum(strength, 45) + 22 * support - shift_penalty
        eligible = (strength >= 16) & (support >= .58)
        if clipped:
            # The inferred outline must account for the visible soil across
            # the screen. A smaller grid can hit ridges yet miss outer plots.
            x, _, dx, _ = candidates.T
            predicted_left = np.maximum(0, x - 6*dx)
            predicted_right = np.minimum(frame.shape[1] - 1, x + 4*dx)
            eligible &= (np.abs(predicted_left-left) <= .27*dx) & (np.abs(predicted_right-right) <= .27*dx)
        viable = np.flatnonzero(eligible)
        ranked = viable[np.argsort(scores[viable])[-(48 if clipped else 18):][::-1]]
        for i in ranked:
            layout = BoardLayout(*map(float, candidates[i]))
            if not 47 <= layout.dx <= 99 or not .36 <= layout.dy / layout.dx <= .66:
                continue
            if clipped:
                if soil_support(soil, layout) >= 23:
                    yield layout, True
            elif board_is_visible(layout, frame) and soil_support(soil, layout) >= 21:
                yield layout, False


@dataclass(frozen=True)
class CalibratedBoard:
    layout: BoardLayout
    rim_x: int
    rim_y: int
    rim_width: int
    rim_height: int

    @classmethod
    def read(cls, values):
        if (not isinstance(values, (tuple, list)) or len(values) != 8 or
                any(type(n) not in (int, float) for n in values)):
            return None
        x, y, dx, dy, left, top, width, height = values
        if not (0 < x < 852 and 700 < y < 1780 and 47 <= dx <= 99 and .36 * dx <= dy <= .66 * dx and
                0 <= left < 852 and 700 < top < 1860 and 55 <= width <= 155 and 28 <= height <= 85 and
                all(n == int(n) for n in (left, top, width, height))):
            return None
        return cls(BoardLayout(x, y, dx, dy), int(left), int(top), int(width), int(height))

    def record(self):
        return (self.layout.x, self.layout.y, self.layout.dx, self.layout.dy,
                self.rim_x, self.rim_y, self.rim_width, self.rim_height)
