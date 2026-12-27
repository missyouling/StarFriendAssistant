"""Fit and revalidate the isometric 4-by-6 garden on a resized viewport."""
from base64 import b64decode, b64encode
from dataclasses import dataclass
from itertools import product

import cv2
import numpy as np


# Capture only the house and delivery decoration, not the header, plant
# state, or the order bubble. These small patches identify a calibration;
# the grid itself must still be verified on the current image.
OUTFIT_LANDMARKS = ((5, 86, 43, 106, .86), (67, 93, 86, 108, .81))
OUTFIT_PROFILE_LIMIT = 8


def outfit_view(frame):
    return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (106, 240), interpolation=cv2.INTER_AREA)


def outfit_signature(view):
    patches = [view[top:bottom, left:right] for left, top, right, bottom, _ in OUTFIT_LANDMARKS]
    if any(patch.std() < 9 for patch in patches):
        return None
    return [b64encode(patch.tobytes()).decode('ascii') for patch in patches]


def matches_outfit(view, signature):
    if not isinstance(signature, list) or len(signature) != len(OUTFIT_LANDMARKS):
        return False
    for (left, top, right, bottom, threshold), encoded in zip(OUTFIT_LANDMARKS, signature):
        height, width = bottom - top, right - left
        if not isinstance(encoded, str) or len(encoded) != 4 * ((height * width + 2) // 3):
            return False
        try:
            patch = np.frombuffer(b64decode(encoded, validate=True), dtype=np.uint8).reshape(height, width)
        except ValueError:
            return False
        if patch.std() < 9:
            return False
        area = view[top-8:bottom+8, max(0, left-7):right+7]
        scores = cv2.matchTemplate(area, patch, cv2.TM_CCOEFF_NORMED)
        if not float(scores.max()) >= threshold:
            return False
    return True


def same_plot_centers(first, second, distance):
    return all(max(abs(a-b) for a, b in zip(first.point(row, col), second.point(row, col))) <= distance
               for row, col in product((0, 5), (0, 3)))


def board_step_drift(first, second):
    """Worst corner displacement measured against each projected tile axis."""
    diff = np.abs(np.array([first.point(*p) for p in MANUAL_CORNERS]) -
                  np.array([second.point(*p) for p in MANUAL_CORNERS]))
    return float(diff[:, 0].max() / first.dx), float(diff[:, 1].max() / first.dy)


def nearby_plot_centers(first, second, *, horizontal=.09, vertical=.18):
    dx, dy = board_step_drift(first, second)
    return dx <= horizontal and dy <= vertical


@dataclass(frozen=True)
class BoardLayout:
    x: float
    y: float
    dx: float
    dy: float
    manual: bool = False

    def point(self, row, column):
        return round(self.x + self.dx * (column - row)), round(self.y + self.dy * (column + row))

    def translated(self, x, y):
        return BoardLayout(self.x + x, self.y + y, self.dx, self.dy, self.manual)


def board_is_visible(layout, frame):
    height, width = frame.shape[:2]
    return all(8 <= x - layout.dx * .9 and x + layout.dx * .9 < width - 8 and
               120 <= y - layout.dy * .9 and y + layout.dy * .9 < height - 25
               for x, y in (layout.point(row, column) for row in (0, 5) for column in (0, 3)))


def plot_center_is_safe(x, y, width, height, *, extra_margin=0, manual=False):
    # An explicitly confirmed tap center does not need room for the full rim
    # or an automatically inferred outer tile. Keep a system-gesture margin.
    margin = 18 if manual else 48 + extra_margin
    return margin <= x < width - margin and 120 <= y < height - 25


def board_centers_are_safe(layout, frame, *, clipped=False):
    height, width = frame.shape[:2]
    # Allow for fit uncertainty near an edge when the full outline is missing.
    extra_margin = round(.15 * layout.dx) if clipped else 0
    return all(plot_center_is_safe(*layout.point(row, column), width, height,
                                   extra_margin=extra_margin, manual=layout.manual)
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


def probe_tile_supported(frame, layout, cell, *, soil=None):
    """Positive tile-interior evidence; never classify generic green grass as a plot."""
    x, y = layout.point(*cell)
    height, width = frame.shape[:2]
    if not plot_center_is_safe(x, y, width, height, manual=layout.manual):
        return False
    soil = soil_pixels(frame) if soil is None else soil
    half = max(2, round(.045 * layout.dx))
    delta = round(.36 * layout.dx)
    for band in ((-.3, -.09), (.03, .24)):
        top, bottom = (y + round(r * layout.dy) for r in band)
        if top < 0 or bottom >= height or x-delta-half < 0 or x+delta+half >= width:
            return False
        patches = [soil[top:bottom+1, x+d-half:x+d+half+1] for d in (-delta, delta)]
        if all(patch.size and patch.mean() >= .70 for patch in patches):
            return True
    return False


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


def fit_open_board(frame, *, front_only=False):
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
        limit = (384 if clipped else 144) if front_only else (48 if clipped else 18)
        ranked = viable[np.argsort(scores[viable])[-limit:][::-1]]
        for i in ranked:
            layout = BoardLayout(*map(float, candidates[i]))
            if not 47 <= layout.dx <= 99 or not .36 <= layout.dy / layout.dx <= .66:
                continue
            if front_only and not front_edges_match(soil, layout):
                continue
            if clipped:
                if soil_support(soil, layout) >= 23 or (
                        theme_plot_support(frame, layout) >= 20):
                    yield layout, True
            elif board_is_visible(layout, frame) and (
                    soil_support(soil, layout) >= 21
                    or theme_plot_support(frame, layout) >= 20):
                yield layout, False


def clipped_corner_candidates(frame, *, include_margin=False):
    """Return corroboratable geometry for recentering, never a grid to tap."""
    height, width = frame.shape[:2]
    contours = list(layout_guesses(soil_pixels(frame), clipped=True))
    if len(contours) != 1:
        return None
    _, (left, right) = contours[0]
    fits = [layout for layout, clipped in fit_open_board(frame) if clipped]
    if len(fits) < 3 or any(board_centers_are_safe(layout, frame, clipped=True) for layout in fits):
        return None
    for side, index, boundary in (('left', 3, left <= 6), ('right', 1, right >= width-7)):
        if not boundary:
            continue
        best = fits[0].point(*MANUAL_CORNERS[index])[0]
        inset = 48 + round(.15*fits[0].dx) if include_margin else 0
        if not (best < inset if side == 'left' else best >= width-inset):
            continue
        def agrees(layout):
            margin = 48 + round(.15*layout.dx)
            points = [layout.point(*cell) for cell in MANUAL_CORNERS]
            x, y = points.pop(index)
            near_cut = x < margin if side == 'left' else x >= width-margin
            return near_cut and 120 <= y < height-25 and all(
                margin <= a < width-margin and 120 <= b < height-25 for a, b in points)
        if all(agrees(layout) for layout in fits):
            # Adjacent fits can change rank between frames. Keep candidates
            # that place this corner off-screen and corroborate one fit.
            if include_margin:
                return side, fits
            return side, [fit for fit in fits if
                          (fit.point(*MANUAL_CORNERS[index])[0] < 0 if side == 'left'
                           else fit.point(*MANUAL_CORNERS[index])[0] >= width)]
    return None


def repeated_board_steps(frame, guess, *, adjacent=False):
    """Measure the two adjacent-tile strides independently of border texture."""
    x, y, dx, dy = guess
    height, width = frame.shape[:2]
    if not 47 <= dx <= 99 or not .36 <= dy / dx <= .66:
        return None
    # Look for repetition over the board interior, never in the navigation UI.
    left = max(round(1.35*dx), round(x-3.8*dx))
    right = min(width-round(1.35*dx), round(x+1.7*dx))
    top, bottom = round(y-.45*dy), min(round(y+7.4*dy), height)
    rx, ry = round(1.17*dx), round(1.24*dy)
    if right-left < 3.5*dx or bottom-top < 6*dy or bottom+ry > height:
        return None
    crop = frame[top:bottom+ry, left-rx:right+rx]
    height, width = bottom-top, right-left
    def measure(channel):
        return _channel_board_steps(channel, height, width, rx, ry, dx, dy)

    primary = measure(cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)[:, :, 1])
    if primary is not None:
        return primary if adjacent else primary[0]
    # Changes in foliage or bare soil can erase chromatic repetition. Require
    # two independent representations of the same screenshot to agree on
    # both strides; neither supplies an origin or permission to touch.
    # Perceptual lightness keeps the two diagonal ridges distinguishable
    # under small exposure changes, without relaxing peak separation.
    luminance = measure(cv2.cvtColor(crop, cv2.COLOR_BGR2LAB)[:, :, 0])
    if luminance is None:
        return None
    material = measure(soil_pixels(crop).astype(np.uint8)*255)
    if material is None:
        return None
    peak, pitches = luminance
    if any(abs(a-b) > 1 for a, b in zip(peak, material[0])):
        return None
    shared = set(material[1]).intersection(pitches)
    if peak not in shared:
        return None
    return (peak, [p for p in pitches if p in shared]) if adjacent else peak


def _channel_board_steps(channel, height, width, rx, ry, dx, dy):
    texture = channel.astype(np.float32)
    texture -= cv2.GaussianBlur(texture, (0, 0), 7)
    window = texture[:height, rx:rx+width]
    if window.std() < 8:
        return None
    corr = cv2.matchTemplate(texture, window, cv2.TM_CCOEFF_NORMED)
    width_steps, height_steps = np.meshgrid(np.arange(round(.83*dx), rx+1),
                                            np.arange(round(.76*dy), ry+1))
    score = np.minimum(corr[height_steps, rx+width_steps], corr[height_steps, rx-width_steps])
    peak = np.unravel_index(score.argmax(), score.shape)
    pitch_x, pitch_y = width_steps[peak], height_steps[peak]
    separated = (np.abs(width_steps-pitch_x) > .045*dx) | (np.abs(height_steps-pitch_y) > .085*dy)
    if score[peak] < .30 or np.any(separated & (score > score[peak] - .07)):
        return None
    pitch = float(pitch_x), float(pitch_y)
    # A subpixel stride can rank at either adjacent integer as the plants
    # animate. Only consider near-peak offsets measured in both directions.
    supported = ((np.abs(width_steps-pitch_x) <= 1) & (np.abs(height_steps-pitch_y) <= 1)
                 & (score >= .30) & (score >= score[peak]-.065))
    return pitch, list(zip(width_steps[supported], height_steps[supported]))


def four_soil_edges(soil, layouts):
    """Score the inside/outside soil transition on each independently visible side."""
    x, y, dx, dy = layouts.T
    edges = []
    for row_edge, edge, length, direction in ((True, 5.5, 4, 1), (False, 3.5, 6, 1),
                                              (True, -.5, 4, -1), (False, -.5, 6, -1)):
        # Skip the centers of the plants and the rounded tips of the plots.
        along = (np.arange(length)[:, None] + [-.30, -.20, .20, .30]).ravel()
        samples, valid = [], []
        for offset in (-.38, -.21, -.10, .10, .21, .38):
            cross = edge + direction * offset
            row, col = (cross, along) if row_edge else (along, cross)
            px = np.rint(x[:, None]+dx[:, None]*(col-row)).astype(int)
            py = np.rint(y[:, None]+dy[:, None]*(col+row)).astype(int)
            valid.append((px >= 2) & (px < soil.shape[1]-2) & (py >= 2) & (py < soil.shape[0]-2))
            samples.append(soil[py.clip(0, soil.shape[0]-1), px.clip(0, soil.shape[1]-1)])
        visible = np.logical_and.reduce(valid)
        count = visible.sum(axis=1)
        transition = np.mean(samples[:3], axis=0) - np.mean(samples[3:], axis=0)
        edges.append(np.where(count >= length*3, (transition*visible).sum(axis=1)/np.maximum(1, count), 0))
    return np.asarray(edges)


def fit_repeated_board(frame):
    """Cold-start fallback for a clipped outline and a visibly repeating full board."""
    soil = soil_pixels(frame)
    guesses = list(layout_guesses(soil, clipped=True))
    # More than one large edge-reaching soil contour is ambiguous.
    if len(guesses) != 1:
        return None
    guess, (left, right) = guesses[0]
    pitch = repeated_board_steps(frame, guess)
    if pitch is None:
        return None
    dx, dy = pitch
    sx, sy = round(.28*dx), round(.58*dy)
    layouts = np.array([(guess[0]+x, guess[1]+y, dx, dy)
                        for x, y in product(range(-sx, sx+1, 2), range(-sy, sy+1, 2))])
    x = layouts[:, 0]
    width = frame.shape[1]
    margin = 48 + round(.15*dx)
    valid = ((x-5*dx >= margin) & (x+3*dx < width-margin)
             & (np.abs(np.maximum(0, x-6*dx)-left) <= .22*dx)
             & (np.abs(np.minimum(width-1, x+4*dx)-right) <= .22*dx))
    layouts = layouts[valid]
    if not len(layouts):
        return None
    strength, seams = seam_evidence(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), layouts)
    edges = four_soil_edges(soil, layouts)
    score = edges.sum(axis=0) + .75*seams
    valid = (strength >= 16) & (seams >= .58) & (edges[:2].min(axis=0) >= .45) & (edges[2:].min(axis=0) >= .32)
    ranked = np.flatnonzero(valid)
    if not ranked.size:
        return None
    ranked = ranked[np.argsort(score[ranked])[::-1]]
    best = ranked[0]
    layout = BoardLayout(*map(float, layouts[best]))
    for i in ranked[1:]:
        if score[best] - score[i] > .23:
            break
        rival = BoardLayout(*map(float, layouts[i]))
        if not nearby_plot_centers(layout, rival, horizontal=.15, vertical=.25):
            return None
    if board_centers_are_safe(layout, frame, clipped=True) and soil_support(soil, layout) >= 23:
        return layout
    return None


def front_supported_layouts(frame, complete):
    """Yield ranked fits that each prove the full board without the rear transitions."""
    soil = soil_pixels(frame)
    guesses = list(layout_guesses(soil, clipped=True))
    if len(guesses) != 1:
        return
    guess, (left, right) = guesses[0]
    measured = repeated_board_steps(frame, guess, adjacent=True)
    use_outer_geometry = measured is None
    if measured is None:
        # On bare, near-uniform soil, periodicity can be lost to the lawn.
        # Propose strides from the material outline and a measured base angle,
        # then require all four soil transitions as well as the usual seams.
        pitch = static_front_rim_pitch(frame, BoardLayout(*guess))
        if pitch is None:
            return
        widths = range(round(.98*guess[2]), round(1.09*guess[2])+1)
        pitches = [(dx, dy) for dx in widths for dy in (round(dx*pitch),)
                   if abs(dy/dx-pitch) <= .0055]
        measured = ((guess[2], guess[2]*pitch), pitches)
    (peak_x, peak_y), pitches = measured
    layouts = []
    width = frame.shape[1]
    for dx, dy in pitches:
        if not 47 <= dx <= 99 or not .36 <= dy/dx <= .66:
            continue
        sx, sy = round(.28*dx), round(.68*dy)
        margin = 48 + round(.15*dx)
        for offset in range(-sx, sx+1, 2):
            x = guess[0]+offset
            if (x-5*dx < margin or x+3*dx >= width-margin
                    or abs(max(0, x-6*dx)-left) > .22*dx
                    or abs(min(width-1, x+4*dx)-right) > .22*dx):
                continue
            layouts.extend((x, guess[1]+y, dx, dy) for y in range(-sy, sy+1))
    if not layouts:
        return
    samples = np.asarray(layouts)
    strength, seams = seam_evidence(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), samples)
    edges = four_soil_edges(soil, samples)
    # With less visible perimeter, require stronger seams, two distinct
    # front transitions, and independent soil proof on every tile.
    valid = (strength >= 24) & (seams >= .72) & (edges[:2].min(axis=0) >= .48)
    if use_outer_geometry:
        valid &= edges[2:].min(axis=0) >= .42
    score = (edges[:2].sum(axis=0) + .65*seams + .013*np.minimum(strength, 48)
             + .1*np.maximum(0, edges[2:]).sum(axis=0)
             - .06*(np.abs(samples[:, 2]-peak_x) + np.abs(samples[:, 3]-peak_y)))
    ranked = np.flatnonzero(valid)
    for i in ranked[np.argsort(score[ranked])[::-1]]:
        layout = BoardLayout(*map(float, layouts[i]))
        if not board_centers_are_safe(layout, frame, clipped=True) or soil_support(soil, layout) != 24:
            continue
        if complete(layout):
            yield layout, float(score[i])


def fit_front_supported_board(frame, complete):
    """Re-find a full board when foliage hides the rear soil transitions."""
    verified = None
    for layout, _ in front_supported_layouts(frame, complete):
        if verified is None:
            verified = layout
        elif not nearby_plot_centers(verified, layout):
            return None
    return verified


def corroborated_front_layout(first, fresh):
    """Find one set of independently supported centers across two views.

    Compare corners, not just pitch or the first plot. Ranking can pick a
    representative inside that group, but must not break a genuine tie between
    different sets of centers. Return measured coordinates from both frames.
    """
    supported = [(a, b, a_score + b_score) for a, a_score in first for b, b_score in fresh
                 if nearby_plot_centers(a, b, horizontal=.055, vertical=.13)
                 and nearby_plot_centers(b, a, horizontal=.055, vertical=.13)]
    if not supported:
        return None
    before, current, _ = max(supported, key=lambda pair: pair[2])
    if not all(nearby_plot_centers(before, a) and nearby_plot_centers(current, b)
               for a, b, _ in supported):
        return None
    return before, current


def static_front_rim_pitch(frame, ref):
    """Measure pitch only when both base sides expose long static lines."""
    x, y = ref.point(5.5, 3.5)
    dx, dy = ref.dx, ref.dy
    # Search below the front soil edges, not among the crop or seam pixels
    # that supplied the candidates. Normalized, plot-relative masks admit
    # other devices and decorations without relying on a particular color.
    left = max(0, round(x - 4*dx))
    right = min(frame.shape[1], round(x + 6*dx))
    top = max(0, round(y - 6*dy))
    bottom = min(frame.shape[0], round(y + 1.7*dy))
    if right <= left or bottom <= top:
        return None
    band = cv2.cvtColor(frame[top:bottom, left:right], cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(band, 45, 105)
    xx = np.arange(left, right) - x
    distance = np.arange(top, bottom)[:, None] - y + np.abs(xx)*dy/dx
    edges[(distance < .30*dy) | (distance > 1.62*dy) | (np.abs(xx) < .32*dx)] = 0
    lines = cv2.HoughLinesP(edges, 1, np.pi/720, max(24, round(.48*dx)),
                            minLineLength=round(1.45*dx), maxLineGap=round(.11*dx))
    if lines is None:
        return None
    sides = [[], []]
    for a, c, b, d in lines.reshape(-1, 4):
        a, b, c, d = a + left - x, b + left - x, c + top - y, d + top - y
        if a*b <= 0 or abs(b-a) < 1.45*dx:
            continue
        slope = (d-c)/(b-a)
        side = int(a > 0)
        magnitude = slope * (1 - 2*side)
        intercept = c - slope*a
        if abs(magnitude - dy/dx) <= .052 and .28*dy < intercept < 1.69*dy:
            sides[side].append((magnitude, intercept))
    slopes = []
    for samples in sides:
        if len(samples) < 4:
            return None
        magnitudes, offsets = np.asarray(samples).T
        q1, q3 = np.quantile(magnitudes, (.25, .75))
        inner, outer = np.quantile(offsets, (.2, .8))
        if q3 - q1 > .016 or outer - inner < .18*dy:
            return None
        slopes.append(float(np.median(magnitudes)))
    # On a perspective projection the left and right angles differ slightly.
    # Their midpoint estimates the board's pitch ratio, not its absolute origin.
    if abs(slopes[0] - slopes[1]) > .044:
        return None
    return sum(slopes) / 2


def fits_static_front_rim(frame, candidates):
    """Use the base to reject pitch alternatives, not to invent an origin."""
    pitch = static_front_rim_pitch(frame, candidates[0][0]) if candidates else None
    if pitch is None:
        return []
    return [(layout, score) for layout, score in candidates if abs(layout.dy/layout.dx - pitch) <= .0055]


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


def confirmed_layout(values, *, manual=False):
    if (not isinstance(values, list) or len(values) != 4 or
            any(type(value) not in (float, int) for value in values)):
        return None
    x, y, dx, dy = values
    if 0 < x < 852 and 700 < y < 1780 and 47 <= dx <= 99 and .36 * dx <= dy <= .66 * dx:
        return BoardLayout(x, y, dx, dy, manual)
    return None


def front_edges_match(soil, layout):
    # Check the exposed lower two sides of the diamond. Both must follow the
    # same grid and show a soil-to-rim transition along most of their length.
    height, width = soil.shape
    for row_edge, edge, length in ((True, 5.5, 4), (False, 3.5, 6)):
        matches = []
        for along in np.linspace(0, length - 1, length * 6):
            samples = [layout.point(edge + offset, along) if row_edge else layout.point(along, edge + offset)
                       for offset in (-.20, .20)]
            if not all(2 <= x < width - 2 and 2 <= y < height - 2 for x, y in samples):
                continue
            inside, outside = (soil[y-2:y+3, x-2:x+3].mean() for x, y in samples)
            matches.append(inside >= .75 and outside <= .25)
        if len(matches) < length * 5 or sum(matches) < .85 * len(matches):
            return False
    return True


# Gate 20K：跨主题背景自适应 —— 棋盘外背景可能是绿草/白雪/樱花/黄沙/深蓝夜色，
# 不能让「露土棕色 + 绿草底色」成为放行布局的唯一前提。这里采样棋盘外围背景主色，
# 再只看棋盘内部格区是否与背景存在颜色/纹理差异（耕地、作物均显著区别于背景），
# 配合原有等轴测菱形格缝几何（seam_evidence，主题无关）共同放行。
THEME_BG_COLOR_DELTA = 44.0
THEME_BG_SPREAD_MAX = 96.0
THEME_PLOT_CONTENT_DELTA = 40.0
THEME_PLOT_CONTENT_MIN = 0.45
THEME_PLOT_SUPPORT_MIN = 18
# Gate 20K-Hotfix2：主题校验第二判据 —— 格内中心窗口棕色耕地占比 >=10% 的格数（白雪未解锁格为 0）
THEME_SOIL_CELLS_MIN = 16
THEME_CELL_SOIL_MIN = 0.10
# Gate 20K-Hotfix3：主题定位落点精度 —— 20 格已解锁格心必须是耕地/作物（非主题背景），
# 第 5 行 4 格未解锁格心必须是垫子/背景（非土非作物）。按格心 0.27dx×0.72dy 窗口内容占比判定，
# 可拦截「整体偏高/偏低约半格」的错位布局（20/4 的格格对齐关系对平移极敏感）。
THEME_ANCHOR_CONTENT_DELTA = 58.0
THEME_ANCHOR_UNLOCKED_MIN = 0.40
THEME_ANCHOR_LOCKED_MAX = 0.34
THEME_ANCHOR_UNLOCKED_HITS_MIN = 18  # 允许 1~2 格花冠过高/浅色与背景接近，但不允许整体偏移
THEME_ANCHOR_LOCKED_CLEAR_MIN = 4    # 4 个未解锁格心必须全部落在垫子/背景，否则必为纵向错位
THEME_ANCHOR_WINDOW = (0.27, 0.40, 0.32)  # half_w/dx, top/dy, bottom/dy
THEME_ANCHOR_PAD_BG_DELTA = 50.0
THEME_ANCHOR_PAD_AREA = (2200, 9000)


def _board_probes(layout):
    """棋盘外围背景采样点（相对布局归一化，避开顶部按钮区与底部托盘）。

    Gate 20K-Hotfix：原 8 点环在真实雪景上容易落到立体白雪包边/小屋/装饰/底部按钮，
    补强为 16 点双层环 + 中位数聚类，宁可跳过纹理点也绝不让少数装饰污染背景主色。
    """
    x, y, dx, dy = layout.x, layout.y, layout.dx, layout.dy
    left, right = x - 5 * dx, x + 3 * dx
    top, bottom = y - dy, y + 9 * dy
    return (
        (left - 0.45 * dx, top + 1.2 * dy), (left - 0.45 * dx, top + 3.4 * dy),
        (left - 0.45 * dx, top + 5.6 * dy), (left - 0.45 * dx, top + 7.4 * dy),
        (right + 0.35 * dx, top + 1.2 * dy), (right + 0.35 * dx, top + 3.4 * dy),
        (right + 0.35 * dx, top + 5.6 * dy), (right + 0.35 * dx, top + 7.4 * dy),
        (x - 3.5 * dx, top - 0.45 * dy), (x - 1.4 * dx, top - 0.45 * dy),
        (x + 0.6 * dx, top - 0.45 * dy), (x + 2.4 * dx, top - 0.45 * dy),
        (x - 3.5 * dx, bottom + 0.45 * dy), (x - 1.4 * dx, bottom + 0.45 * dy),
        (x + 0.6 * dx, bottom + 0.45 * dy), (x + 2.4 * dx, bottom + 0.45 * dy),
    )


def _flat_patch_color(frame, ix, iy, *, radius=4, max_std=95.0):
    height, width = frame.shape[:2]
    if not (radius <= ix < width - radius and radius <= iy < height - radius):
        return None
    patch = frame[iy - radius:iy + radius + 1, ix - radius:ix + radius + 1].reshape(-1, 3)
    patch = patch.astype(np.float32)
    if float(patch.std(axis=0).max()) > max_std:
        return None
    return patch.mean(axis=0)


def _exterior_flat_color(frame, layout):
    """兜底：棋盘外矩形带内低梯度平坦像素的逐通道中位数（容忍大面积装饰）。"""
    height, width = frame.shape[:2]
    x, y, dx, dy = layout.x, layout.y, layout.dx, layout.dy
    left = max(0, int(round(x - 6.2 * dx)))
    right = min(width, int(round(x + 4.2 * dx)))
    top = max(0, int(round(y - 1.8 * dy)))
    bottom = min(height, int(round(y + 10.2 * dy)))
    if right - left < 20 or bottom - top < 20:
        return None
    band = frame[top:bottom, left:right]
    # 排除棋盘菱形包围盒内部，只保留棋盘外围背景区域
    gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    smooth = cv2.magnitude(gx, gy) < 30.0
    bh, bw = band.shape[:2]
    yy, xx = np.mgrid[:bh, :bw]
    fx = xx + left - x
    fy = yy + top - y
    inside = (np.abs(fx) / (5.35 * dx) + np.abs(fy - 4.0 * dy) / (4.55 * dy)) < 1.0
    keep = smooth & ~inside
    pixels = band[keep]
    if pixels.shape[0] < 200:
        return None
    sample = pixels[::max(1, pixels.shape[0] // 4000)].astype(np.float32)
    median = np.median(sample, axis=0)
    return tuple(float(v) for v in median)


def theme_background(frame, layout):
    """采样棋盘外围当前主题背景主色（返回 {'bgr': (b,g,r), 'spread': float}；不可靠返回 None）。

    Gate 20K-Hotfix：多采样点 + 中位数聚类 + 低梯度平坦像素兜底，真实雪景（立体白雪包边、
    粉色雪地、树木/小屋/按钮装饰共存）也能稳定拿到背景主色。
    """
    if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] < 3:
        return None
    samples = []
    for px, py in _board_probes(layout):
        color = _flat_patch_color(frame, int(round(px)), int(round(py)))
        if color is not None:
            samples.append(color)
    if len(samples) < 2:
        fallback = _exterior_flat_color(frame, layout)
        if fallback is None:
            return None
        return {"bgr": fallback, "spread": 0.0}
    colors = np.asarray(samples, dtype=np.float32)
    median = np.median(colors, axis=0)
    distances = np.linalg.norm(colors - median, axis=1)
    inliers = colors[distances <= 80.0]
    if len(inliers) >= 3:
        median = np.median(inliers, axis=0)
        spread = float(np.median(np.linalg.norm(inliers - median, axis=1)))
    else:
        spread = float(np.median(distances))
    if spread > 120.0:
        fallback = _exterior_flat_color(frame, layout)
        if fallback is None:
            return None
        return {"bgr": fallback, "spread": 0.0}
    return {"bgr": tuple(float(v) for v in median), "spread": spread}


def theme_plot_support(frame, layout, *, background=None):
    """主题无关的棋盘内部支撑格数：统计与背景主色显著不同的格区数量（0~24）。

    棕土耕地与任意作物（花冠/幼苗）都与主题背景存在明显色差；未解锁格与主题背景同色，
    不会被计入。因此绿草/白雪/樱花/深蓝夜色只影响背景采样值，不影响已解锁格计数。
    Gate 20K-Hotfix：额外以「棕色耕地像素占比」作为独立支撑信号，背景采样受装饰干扰时
    仍能可靠统计 20 格已解锁耕地。
    """
    if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] < 3:
        return 0
    profile = background if isinstance(background, dict) else theme_background(frame, layout)
    bg = np.asarray(profile["bgr"], dtype=np.float32) if profile else None
    soil = soil_pixels(frame)
    height, width = frame.shape[:2]
    supported = 0
    for row in range(6):
        for column in range(4):
            x, y = layout.point(row, column)
            half_w = max(6, round(0.30 * layout.dx))
            top = max(4, round(0.55 * layout.dy))
            bottom = max(4, round(0.20 * layout.dy))
            x0, x1 = max(0, x - half_w), min(width, x + half_w)
            y0, y1 = max(0, y - top), min(height, y + bottom)
            if x1 - x0 < 6 or y1 - y0 < 6:
                continue
            if float(soil[y0:y1, x0:x1].mean()) >= 0.30:
                supported += 1
                continue
            if bg is None:
                continue
            patch = frame[y0:y1, x0:x1].astype(np.float32)
            distance = np.linalg.norm(patch - bg, axis=2)
            if float((distance >= THEME_PLOT_CONTENT_DELTA).mean()) >= THEME_PLOT_CONTENT_MIN:
                supported += 1
    return supported


def theme_soil_support(frame, layout, *, soil=None):
    """主题无关的耕地支撑格数：统计每格中心窗口棕色耕地像素占比 >=10% 的格数（0~24）。"""
    if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] < 3:
        return 0
    soil = soil_pixels(frame) if soil is None else soil
    height, width = soil.shape
    supported = 0
    for row in range(6):
        for column in range(4):
            x, y = layout.point(row, column)
            half_w = max(6, round(0.30 * layout.dx))
            top = max(4, round(0.55 * layout.dy))
            bottom = max(4, round(0.20 * layout.dy))
            x0, x1 = max(0, x - half_w), min(width, x + half_w)
            y0, y1 = max(0, y - top), min(height, y + bottom)
            if x1 - x0 < 6 or y1 - y0 < 6:
                continue
            if float(soil[y0:y1, x0:x1].mean()) >= THEME_CELL_SOIL_MIN:
                supported += 1
    return supported


def _theme_content_mask(frame, background):
    """与主题背景主色差异显著的像素掩膜（耕地/作物为真，未解锁垫与背景为假）。"""
    if frame is None or background is None:
        return None
    try:
        bg = np.asarray(background, dtype=np.float32).reshape(1, 1, 3)
        distance = np.linalg.norm(frame.astype(np.float32) - bg, axis=2)
    except (ValueError, TypeError):
        return None
    return distance > THEME_ANCHOR_CONTENT_DELTA


def theme_click_precision(frame, layout, *, background=None):
    """Gate 20K-Hotfix3：逐格核对点击落点是否在格心（返回可观测字典）。

    · 20 个已解锁格（第 0~4 行）格心窗口须命中耕地/作物内容；
    · 4 个未解锁格（第 5 行）格心窗口须是垫子/背景（无耕地、无作物）；
    · 整体偏移约半格（±0.5dy）时第 5 行会压在已解锁格上，locked_clear 立即下降。
    """
    content = _theme_content_mask(frame, background)
    if content is None:
        return {"available": False, "unlocked_hits": 0, "locked_clear": 0,
                "unlocked_min": 0.0, "locked_mean": 1.0, "locked_max": 1.0}
    height, width = content.shape
    hw_ratio, top_ratio, bottom_ratio = THEME_ANCHOR_WINDOW
    hw = max(5, round(hw_ratio * layout.dx))
    top = max(4, round(top_ratio * layout.dy))
    bottom = max(4, round(bottom_ratio * layout.dy))
    unlocked, locked = [], []
    for row in range(6):
        for column in range(4):
            x, y = layout.point(row, column)
            x0, x1 = max(0, int(x) - hw), min(width, int(x) + hw)
            y0, y1 = max(0, int(y) - top), min(height, int(y) + bottom)
            value = float(content[y0:y1, x0:x1].mean()) if x1 - x0 >= 2 and y1 - y0 >= 2 else 0.0
            (locked if row == 5 else unlocked).append(value)
    return {
        "available": True,
        "unlocked_hits": sum(1 for value in unlocked if value >= THEME_ANCHOR_UNLOCKED_MIN),
        "locked_clear": sum(1 for value in locked if value <= THEME_ANCHOR_LOCKED_MAX),
        "unlocked_min": min(unlocked) if unlocked else 0.0,
        "locked_mean": float(np.mean(locked)) if locked else 1.0,
        "locked_max": max(locked) if locked else 1.0,
    }


def theme_click_precision_ok(frame, layout, *, background=None):
    """落点精度是否合格；背景不可采样时不否决（退回原有判据）。"""
    if isinstance(background, dict):
        background = background.get("bgr")
    if background is None:
        try:
            profile = theme_background(frame, layout)
        except Exception:  # noqa: BLE001 - 背景采样失败按不否决处理
            profile = None
        background = profile.get("bgr") if profile else None
    if background is None:
        return True
    stats = theme_click_precision(frame, layout, background=background)
    return bool(stats["unlocked_hits"] >= THEME_ANCHOR_UNLOCKED_HITS_MIN
                and stats["locked_clear"] >= THEME_ANCHOR_LOCKED_CLEAR_MIN)


def _theme_pad_chain_layout(frame, dx, dy, gx, gy, background):
    """Gate 20K-Hotfix3：用第 5 行未解锁垫的几何中心反推布局锚点。

    旧算法把「首段密集耕地行」当作棋盘顶行顶点（y=top_y+dy），但顶行菱形顶点常被花冠/叶影
    遮挡，黄色向日葵阴影还会被土壤掩膜误命中 → 锚点整体偏高 0.5~1 行（真实 10:05 雪景
    实测偏高 34px，点击落在格上沿/花冠导致无响应）。未解锁垫是贴合整行的低纹理菱形块，
    与主题背景同色系（非土非作物）且无遮挡，质心即精确格心：反推 (x, y) 误差 <3px。
    """
    try:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gx_ = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        gy_ = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
        flat = (cv2.blur(cv2.magnitude(gx_, gy_), (5, 5)) < 16.0).astype(np.uint8)
    except cv2.error:
        return None
    height, width = flat.shape
    y0 = max(0, int(round(gy + 3.0 * dy)))
    y1 = min(height, int(round(gy + 10.0 * dy)))
    x0 = max(0, int(round(gx - 6.5 * dx)))
    x1 = min(width, int(round(gx + 4.5 * dx)))
    if y1 - y0 < dy or x1 - x0 < dx:
        return None
    count, _labels, stats, centroids = cv2.connectedComponentsWithStats(flat[y0:y1, x0:x1], 4)
    bg = np.asarray(background, dtype=np.float32).reshape(3)
    points = []
    for index in range(1, count):
        _bx, _by, bw, bh, area = (int(value) for value in stats[index])
        if not (THEME_ANCHOR_PAD_AREA[0] <= area <= THEME_ANCHOR_PAD_AREA[1]):
            continue
        if not (1.1 * dx <= bw <= 2.4 * dx and 0.65 * dy <= bh <= 2.3 * dy):
            continue
        cx, cy = x0 + float(centroids[index][0]), y0 + float(centroids[index][1])
        half = max(2, min(bw, bh) // 4)
        sample = frame[max(0, int(cy) - half):int(cy) + half + 1,
                       max(0, int(cx) - half):int(cx) + half + 1]
        if sample.size == 0:
            continue
        mean = sample.reshape(-1, 3).astype(np.float32).mean(axis=0)
        if float(np.linalg.norm(mean - bg)) > THEME_ANCHOR_PAD_BG_DELTA:
            continue
        points.append((cx, cy))
    if len(points) < 3:
        return None
    best = []
    for start in points:
        chain = [start]
        current = start
        for _ in range(3):
            step = next((point for point in points
                         if point not in chain
                         and abs(point[0] - (current[0] + dx)) <= 0.30 * dx
                         and abs(point[1] - (current[1] + dy)) <= 0.45 * dy), None)
            if step is None:
                break
            chain.append(step)
            current = step
        if len(chain) > len(best):
            best = chain
    if len(best) < 3:
        return None
    # 链首列号：用粗略锚点消歧（第 0 列常被「未解锁」木牌或屏幕左缘遮挡）
    best_fit = None
    for start_column in range(4 - len(best) + 1):
        xs = [best[i][0] - dx * (start_column + i - 5) for i in range(len(best))]
        ys = [best[i][1] - dy * (start_column + i + 5) for i in range(len(best))]
        layout = BoardLayout(float(np.median(xs)), float(np.median(ys)), dx, dy, manual=False)
        cost = abs(layout.x - gx) / dx + abs(layout.y - gy) / dy
        if best_fit is None or cost < best_fit[0]:
            best_fit = (cost, layout)
    return best_fit[1] if best_fit is not None else None


def _theme_top_vertex_layout(frame, gx, gy, gdy, dx, dy):
    """原顶点法兜底（收紧土壤掩膜，抑制高亮黄/橙花瓣与花影误触发）。"""
    try:
        hue, saturation, brightness = cv2.split(cv2.cvtColor(frame, cv2.COLOR_BGR2HSV))
    except cv2.error:
        return None
    soil = ((hue >= 6) & (hue < 24) & (saturation > 115)
            & (brightness > 40) & (brightness < 205))
    height, width = soil.shape
    x0, x1 = max(0, int(round(gx - 1.5 * dx))), min(width, int(round(gx + 1.5 * dx)))
    start_y = max(0, int(round(gy - gdy - 30)))
    end_y = min(height, int(round(gy + 25)))
    counts = {}
    for yy in range(start_y, end_y):
        row = np.nonzero(soil[yy, x0:x1])[0]
        if row.size >= 6 and int(row.max() - row.min()) <= int(1.3 * dx):
            counts[yy] = int(row.size)
    top_y = None
    for yy in range(start_y, end_y - 5):
        dense = sum(1 for k in range(yy, yy + 6) if counts.get(k, 0) >= 6)
        if dense >= 4:
            top_y = yy
            break
    if top_y is None:
        return None
    centers = []
    for yy in range(top_y + 14, min(top_y + 30, height)):
        row = np.nonzero(soil[yy, x0:x1])[0]
        if row.size:
            centers.append(float(row.mean()) + x0)
    if not centers:
        return None
    return BoardLayout(float(np.median(centers)), float(top_y + dy), dx, dy, manual=False)


def theme_board_fit(frame):
    """Gate 20K-Hotfix2/3：主题无关棋盘定位（供原生 ground_edge 模板失配时兜底）。

    真实雪景实测：绿色 ground_edge 模板失配（0.59 < 0.90），但棕色耕地掩膜与格子步长仍清晰：
      1) layout_guesses(clipped=True) 给出近似轮廓猜测；
      2) repeated_board_steps 用饱和度/亮度自相关测出精确格子步长 (dx, dy)；
      3) Gate 20K-Hotfix3：优先用第 5 行未解锁垫质心反推 (x, y)（不受顶行花冠遮挡/花瓣色误触发），
         垫链不足 3 块时退回收紧掩膜的顶点法；
      4) 用 theme_plot_support + theme_soil_support + 落点精度双重证据校验后返回，绝不降低绿草主路径。
    """
    if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] < 3:
        return None
    soil = soil_pixels(frame)
    guesses = list(layout_guesses(soil, clipped=True))
    if not guesses:
        return None
    guess, _span = guesses[0]
    gx, gy, gdx, gdy = (float(v) for v in guess)
    steps = repeated_board_steps(frame, guess, adjacent=True)
    if steps is not None:
        peak = steps[0]
        dx, dy = float(peak[0]), float(peak[1])
    else:
        dx, dy = float(round(gdx)), float(round(gdy))
    if not (47 <= dx <= 99 and .36 <= dy / dx <= .66):
        return None
    profile = theme_background(frame, BoardLayout(gx, gy, dx, dy))
    background = profile["bgr"] if profile else None
    layout = None
    if background is not None:
        layout = _theme_pad_chain_layout(frame, dx, dy, gx, gy, background)
    if layout is None:
        layout = _theme_top_vertex_layout(frame, gx, gy, gdy, dx, dy)
    if layout is None:
        return None
    if not board_centers_are_safe(layout, frame,
                                  clipped=not board_is_visible(layout, frame)):
        return None
    if theme_plot_support(frame, layout, background=profile) < THEME_PLOT_SUPPORT_MIN:
        return None
    if theme_soil_support(frame, layout, soil=soil) < THEME_SOIL_CELLS_MIN:
        return None
    if background is not None and not theme_click_precision_ok(frame, layout, background=background):
        return None
    return layout


def seam_metrics(frame, layout):
    """返回 (通过, strength, support, 是否 CLAHE 增强)。"""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    candidate = np.array([[layout.x, layout.y, layout.dx, layout.dy]])
    strength, support = seam_evidence(gray, candidate)
    if strength[0] >= 16 and support[0] >= .58:
        return True, float(strength[0]), float(support[0]), False
    try:
        enhanced = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8)).apply(gray)
    except cv2.error:
        return False, float(strength[0]), float(support[0]), False
    strength2, support2 = seam_evidence(enhanced, candidate)
    if strength2[0] >= 16 and support2[0] >= .58:
        return True, float(strength2[0]), float(support2[0]), True
    if float(strength2[0]) >= float(strength[0]):
        return False, float(strength2[0]), float(support2[0]), True
    return False, float(strength[0]), float(support[0]), False


def _seam_check(frame, layout):
    """先按原始灰度做接缝校验；失败时对灰度做 CLAHE 局部对比度增强再按同一阈值复核
    （Gate 20K-Hotfix：雪景白底低对比度不靠放宽阈值，而靠局部对比度增强）。"""
    return bool(seam_metrics(frame, layout)[0])


def verify_open_layout_detail(frame, layout, *, confirmed=False):
    """逐项校验并返回 (是否通过, 失败原因摘要)。原因用于日志可观测，不改变判定。"""
    if not board_centers_are_safe(layout, frame, clipped=not board_is_visible(layout, frame)):
        return False, "centers_outside_safe"
    seam_ok, seam_strength, seam_support, _enhanced = seam_metrics(frame, layout)
    soil = soil_pixels(frame)
    visible_plots = soil_support(soil, layout)
    required = 21 if layout.manual or board_is_visible(layout, frame) else 23
    theme_support = None
    theme_soil = None
    accepted = False
    reason = ""
    if seam_ok:
        if visible_plots >= required:
            accepted = True
        elif confirmed and visible_plots >= 16 and front_edges_match(soil, layout):
            accepted = True  # A crop can hide a near-center soil patch without hiding the front rim.
        else:
            # Gate 20K：主题自适应兜底（绿草原路径之上的补充；遮挡/非花园/偏移仍被拦截）
            theme_support = theme_plot_support(frame, layout)
            if confirmed and theme_support >= THEME_PLOT_SUPPORT_MIN:
                accepted = True
            else:
                reason = (f"seam(strength={seam_strength:.0f},support={seam_support:.2f}),"
                          f"soil_support={visible_plots}/{required},"
                          f"theme_support={theme_support}<{THEME_PLOT_SUPPORT_MIN}")
    else:
        reason = (f"seam(strength={seam_strength:.0f},support={seam_support:.2f}),"
                  f"soil_support={visible_plots}/{required}")
    # Gate 20K-Hotfix2：雪景低对比度接缝极性不同时，用「主题背景差异格数 + 格内棕色耕地格数」
    # 双重主题无关证据放行（仅 confirmed，且绝不跳过安全中心/遮挡/非花园校验）。
    if confirmed and not accepted:
        if theme_support is None:
            theme_support = theme_plot_support(frame, layout)
        theme_soil = theme_soil_support(frame, layout, soil=soil)
        if (theme_support >= THEME_PLOT_SUPPORT_MIN
                and theme_soil >= THEME_SOIL_CELLS_MIN):
            accepted = True
        else:
            reason += f",theme_soil_cells={theme_soil}<{THEME_SOIL_CELLS_MIN}"
    # Gate 20K-Hotfix3：落点精度自检（仅 confirmed）——20 格已解锁格心须命中耕地/作物，
    # 4 格未解锁格心须落在垫子/背景。可拦截「与当前画面整体错位约半格」的旧标定/缓存布局
    # （旧校验只看格数与露土数，上移半格仍能拿到 23/24 支撑）。
    if accepted and confirmed:
        precision_profile = theme_background(frame, layout)
        precision = theme_click_precision(
            frame, layout,
            background=precision_profile["bgr"] if precision_profile else None)
        if precision["available"] and (
                precision["unlocked_hits"] < THEME_ANCHOR_UNLOCKED_HITS_MIN
                or precision["locked_clear"] < THEME_ANCHOR_LOCKED_CLEAR_MIN):
            return False, (reason + f",click_precision=unlocked={precision['unlocked_hits']}/20,"
                           f"locked={precision['locked_clear']}/4")
    if accepted:
        return True, ""
    return False, reason


def verify_open_layout(frame, layout, *, confirmed=False):
    return bool(verify_open_layout_detail(frame, layout, confirmed=confirmed)[0])


MANUAL_CORNERS = ((0, 0), (0, 3), (5, 3), (5, 0))  # top, right, bottom, left


def board_scenery_shift(before, after, layout):
    """Independent textured scenery flanking the *board*, never the fixed header/HUD.

    Only a supplement to positive current grid evidence. Compare displacement on
    both sides; repeated textures, featureless grass and disagreement abstain.
    """
    if before.shape != after.shape:
        return None
    a, b = [cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) for img in (before, after)]
    h,w = a.shape
    cx, cy = layout.point(2.5, 1.5)
    hx, hy = max(10, round(.26*layout.dx)), max(10, round(.42*layout.dy))
    rx, ry = max(10, round(.4*layout.dx)), max(10, round(.65*layout.dy))
    sides = []
    for side in (-1, 1):
        votes = []
        for dist in (2.7, 3.6, 4.4):
            x = round(cx + side*dist*layout.dx)
            for band in (-3.8, -2.4, 2.5, 3.9):
                y = round(cy+band*layout.dy)
                if not (hx+rx <= x < w-hx-rx and hy+ry <= y < h-hy-ry):
                    continue
                patch = a[y-hy:y+hy+1, x-hx:x+hx+1]
                if patch.std() < 12:
                    continue
                scores = cv2.matchTemplate(b[y-hy-ry:y+hy+ry+1,x-hx-rx:x+hx+rx+1], patch, cv2.TM_CCOEFF_NORMED)
                _, peak, _, (px,py) = cv2.minMaxLoc(scores)
                scores[max(0,py-4):py+5,max(0,px-4):px+5] = -1
                if peak >= .93 and peak-scores.max() >= .055:
                    votes.append((px-rx,py-ry))
        if len(votes)<2 or np.ptp(votes,axis=0).max()>3:
            return None
        sides.extend(votes)
    if np.ptp(sides,axis=0).max()>3:
        return None
    return tuple(round(float(v)) for v in np.median(sides,axis=0))


def board_surface_shift(before, after, layout):
    """Measure rigid displacement from exposed front border patches, not crops."""
    if before.shape != after.shape:
        return None
    first = cv2.cvtColor(before, cv2.COLOR_BGR2GRAY)
    last = cv2.cvtColor(after, cv2.COLOR_BGR2GRAY)
    return match_surface_samples(last, layout, surface_samples(first, layout))


def surface_samples(gray, layout):
    samples = []
    height, width = gray.shape
    rx, ry = round(layout.dx*.48), round(layout.dy*.75)
    hx, hy = max(9, round(layout.dx*.25)), max(8, round(layout.dy*.34))
    for side, points in enumerate((((5.67, .75), (5.67, 2.25)),
                                   ((1.25, 3.67), (3.42, 3.67)))):
        for row, col in points:
            x, y = layout.point(row, col)
            if hx+rx <= x < width-hx-rx and hy+ry <= y < height-hy-ry:
                patch = gray[y-hy:y+hy+1, x-hx:x+hx+1]
                if patch.std() >= 10:
                    samples.append([x, y, side, b64encode(patch.tobytes()).decode('ascii')])
    return samples


def match_surface_samples(last, layout, samples, *, wide_vertical=False, clipped_read=False):
    height, width = last.shape
    rx = round(layout.dx*(1.65 if clipped_read else .48))
    ry = round(layout.dy*(3 if wide_vertical else .75))
    hx, hy = max(9, round(layout.dx*.25)), max(8, round(layout.dy*.34))
    shifts = []
    peaks = []
    if not isinstance(samples, list) or len(samples) > 4:
        return None
    expected = {(*layout.point(row, col), side)
                for side, corners in enumerate((((5.67, .75), (5.67, 2.25)),
                                                ((1.25, 3.67), (3.42, 3.67))))
                for row, col in corners}
    for index, sample in enumerate(samples):
        if (not isinstance(sample, list) or len(sample) != 4
                or any(type(v) is not int for v in sample[:3])
                or tuple(sample[:3]) not in expected or not isinstance(sample[3], str)):
            return None
        x, y, side, encoded = sample
        expected.remove((x, y, side))
        extra_x, extra_y = (0, 0) if clipped_read else (rx, ry)
        if not (hx+extra_x <= x < width-hx-extra_x and hy+extra_y <= y < height-hy-extra_y):
            continue
        size = (2*hy+1) * (2*hx+1)
        if len(encoded) != 4*((size+2)//3):
            return None
        try:
            patch = np.frombuffer(b64decode(encoded, validate=True), np.uint8).reshape(2*hy+1, 2*hx+1)
        except ValueError:
            return None
        if patch.std() < 10:
            continue
        left, top = max(0, x-hx-rx), max(0, y-hy-ry)
        area = last[top:min(height, y+hy+ry+1), left:min(width, x+hx+rx+1)]
        scores = cv2.matchTemplate(area, patch, cv2.TM_CCOEFF_NORMED)
        if clipped_read:
            # At the edge a single patch can match repeated seams. Keep a
            # few strong alternatives and resolve them by rigid agreement.
            for _ in range(4):
                _, score, _, (px, py) = cv2.minMaxLoc(scores)
                if score < .96:
                    break
                peaks.append((px+left+hx-x, py+top+hy-y, index, score))
                scores[max(0, py-4):py+5, max(0, px-4):px+5] = -1
            continue
        _, score, _, (px, py) = cv2.minMaxLoc(scores)
        if score < .88:
            continue
        scores[max(0, py-4):py+5, max(0, px-4):px+5] = -1
        if score - scores.max() < .035:
            continue
        shifts.append((px+left+hx-x, py+top+hy-y, side))
    if clipped_read:
        return unique_surface_displacement(peaks)
    if len(shifts) < 2 or len({s[2] for s in shifts}) < 2:
        return None
    dx, dy = np.asarray(shifts)[:, :2].T
    if np.ptp(dx) > max(2, layout.dx*.035) or np.ptp(dy) > max(2, layout.dy*.075):
        return None
    return round(float(np.median(dx))), round(float(np.median(dy)))


def unique_surface_displacement(peaks):
    """At least two distinct patches; one must be an exceptionally strong match."""
    valid = []
    for x, y, _, _ in peaks:
        nearby = [(px, py, index, score) for px, py, index, score in peaks
                  if max(abs(px-x), abs(py-y)) <= 2]
        if len({m[2] for m in nearby}) >= 2 and max(m[3] for m in nearby) >= .99:
            valid.append((x, y))
    if not valid or any(max(abs(x-valid[0][0]), abs(y-valid[0][1])) > 3 for x,y in valid):
        return None
    xy = np.median(valid, axis=0)
    return tuple(round(float(v)) for v in xy)


def nearby_board_fits(frame, reference):
    """Reacquire from current seams near a confirmed prior, without granting manual margins."""
    shrink = lambda start, end, step: range(-round(start), round(end)+1, step)
    delta = np.array(list(product(shrink(reference.dx*.24, reference.dx*.24, 2),
                                  shrink(reference.dy*.64, reference.dy*.64, 2),
                                  shrink(reference.dx*.07, reference.dx*.07, 2),
                                  shrink(reference.dy*.14, reference.dy*.14, 2))))
    guesses = delta + [reference.x, reference.y, reference.dx, reference.dy]
    x, y, dx, dy = guesses.T
    row, col = np.array(MANUAL_CORNERS).T
    old_x = reference.x + reference.dx * (col-row)
    old_y = reference.y + reference.dy * (col+row)
    max_x = np.max(np.abs(x[:, None] + dx[:, None]*(col-row) - old_x), axis=1)
    max_y = np.max(np.abs(y[:, None] + dy[:, None]*(col+row) - old_y), axis=1)
    within = ((max_x <= reference.dx*.31) & (max_y <= reference.dy*.69)
              & (47 <= dx) & (dx <= 99) & (dy >= .36*dx) & (dy <= .66*dx))
    if not np.any(within):
        return
    options = guesses[within]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    strength, support = seam_evidence(gray, options)
    rank = np.minimum(strength, 48) + 28*support - .19*max_x[within] - .15*max_y[within]
    passing = np.flatnonzero((strength >= 16) & (support >= .58))
    soil = soil_pixels(frame)
    layouts = []
    for i in passing[np.argsort(rank[passing])[::-1]]:
        candidate = BoardLayout(*map(float, options[i]), manual=reference.manual)
        clipped = not board_is_visible(candidate, frame)
        required = 21 if candidate.manual or not clipped else 23
        if (board_centers_are_safe(candidate, frame, clipped=clipped)
                and soil_support(soil, candidate) >= required
                and not any(nearby_plot_centers(candidate, other, horizontal=.04, vertical=.08)
                            for other in layouts)):
            layouts.append(candidate)
            yield candidate
            if len(layouts) >= 32:
                return


def manual_board_fit(frame, corners):
    """Fit a bounded isometric grid from four user-indicated tile centers."""
    height, width = frame.shape[:2]
    if (not isinstance(corners, (list, tuple)) or len(corners) != 4 or
            any(not isinstance(p, (list, tuple)) or len(p) != 2 or
                any(type(v) not in (int, float) for v in p) or
                not plot_center_is_safe(*p, width, height, manual=True) for p in corners)):
        return []
    points = np.array(corners, dtype=float)
    row, col = np.array(MANUAL_CORNERS).T
    sx, sy = col-row, col+row
    ones = np.ones(4)
    x, dx = np.linalg.lstsq(np.column_stack((ones, sx)), points[:, 0], rcond=None)[0]
    y, dy = np.linalg.lstsq(np.column_stack((ones, sy)), points[:, 1], rcond=None)[0]
    if not (44 <= dx <= 103 and .33*dx <= dy <= .70*dx):
        return []
    bound_x, bound_y = max(15, dx*.21), max(20, dy*.50)
    delta = np.array(list(product(range(-12, 13, 3), range(-20, 21, 2),
                                  range(-6, 7, 2), range(-6, 7, 2))))
    guesses = delta + [x, y, dx, dy]
    cx, cy, stepx, stepy = guesses.T
    ex = np.max(np.abs(cx[:, None] + stepx[:, None]*sx - points[:, 0]), axis=1)
    ey = np.max(np.abs(cy[:, None] + stepy[:, None]*sy - points[:, 1]), axis=1)
    eligible = ((ex <= bound_x) & (ey <= bound_y) & (47 <= stepx) & (stepx <= 99)
                & (stepy >= .36*stepx) & (stepy <= .66*stepx) & (700 < cy) & (cy < 1780))
    indices = np.flatnonzero(eligible)
    if not len(indices):
        return []
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    strength, support = seam_evidence(gray, guesses[indices])
    scores = np.minimum(strength, 45) + 28*support - .25*ex[indices] - .22*ey[indices]
    passing = np.flatnonzero((strength >= 16) & (support >= .58))
    soil = soil_pixels(frame)
    layouts = []
    for i in passing[np.argsort(scores[passing])[::-1]]:
        layout = BoardLayout(*map(float, guesses[indices[i]]), manual=True)
        if (board_centers_are_safe(layout, frame) and soil_support(soil, layout) >= 21
                and not any(same_plot_centers(layout, old, 5) for old in layouts)):
            layouts.append(layout)
            if len(layouts) == 8:
                break
    return layouts


def outline_residuals(layout, shape, outline):
    height, width = shape[:2]
    predicted = (max(0, layout.x - 6 * layout.dx), layout.y - layout.dy,
                 min(width, layout.x + 4 * layout.dx), min(height, layout.y + 9 * layout.dy))
    return tuple(abs(edge - expected) for edge, expected in zip(outline, predicted))


def layout_matches_outline(layout, shape, outline):
    return max(outline_residuals(layout, shape, outline)) <= max(42, layout.dx * .85)


def narrow_layouts_with_manual_outline(candidates, shape, outline):
    """Rank already verified previews; the outline never creates a grid."""
    ranked = [(sum(outline_residuals(layout, shape, outline)), layout, plots)
              for layout, plots in candidates if layout_matches_outline(layout, shape, outline)]
    if not ranked:
        return candidates
    ranked.sort(key=lambda item: item[0])
    best = ranked[0][0]
    return [(layout, plots) for distance, layout, plots in ranked if distance <= best + 28]
