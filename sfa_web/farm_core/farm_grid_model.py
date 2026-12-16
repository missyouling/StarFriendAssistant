"""Local classifier for visually obscured, already aligned garden plots."""

import json
from pathlib import Path

import cv2
import numpy as np


MODEL_FILE = 'grid_model.json'
FEATURE_COUNT = 4 * 5 * (4 + 5)


def plot_features(frame, x, y):
    patch = cv2.resize(frame[y-35:y+29, x-40:x+40], (40, 32), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255
    hue, saturation, value = cv2.split(cv2.cvtColor(patch, cv2.COLOR_BGR2HSV))
    colors = np.stack(((hue < 28) & (saturation > 65) & (value > 35) & (value < 215),
                       (hue >= 35) & (hue <= 95) & (saturation > 60) & (value > 40),
                       (hue >= 143) | (hue < 6), saturation < 45, value < 40), axis=2)
    horizontal = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=1)
    vertical = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=1)
    edges = np.stack((abs(horizontal), abs(vertical), abs(horizontal + vertical) / 2,
                      abs(horizontal - vertical) / 2), axis=2)
    return np.concatenate([cells.reshape(4, 8, 5, 8, cells.shape[2]).mean(axis=(1, 3)).ravel()
                           for cells in (edges, colors)])


def visible_soil(frame, x, y):
    # Look between the two standard side samples for independent soil evidence.
    patch = frame[y+15:y+31, x-22:x+22]
    hue, saturation, value = cv2.split(cv2.cvtColor(patch, cv2.COLOR_BGR2HSV))
    soil = (hue < 28) & (saturation > 65) & (value > 35) & (value < 210)
    return float(soil.mean())


class PlotClassifier:
    def __init__(self, assets):
        data = json.loads((Path(assets) / MODEL_FILE).read_text(encoding='utf-8'))
        self.weights = np.asarray(data['weights'], dtype=np.float64)
        self.bias = float(data['bias'])
        if (self.weights.shape != (FEATURE_COUNT,) or not np.isfinite(self.weights).all()
                or not np.isfinite(self.bias)):
            raise ValueError('地块视觉模型权重无效。')

    def unlocked(self, frame, x, y):
        return (visible_soil(frame, x, y) >= .15 and
                plot_features(frame, x, y) @ self.weights + self.bias >= .55)
