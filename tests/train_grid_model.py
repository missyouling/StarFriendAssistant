"""Rebuild the Beta plot weights with python -m tests.train_grid_model."""

import json
from pathlib import Path

import numpy as np
from PIL import Image

from farm import FarmVision, VIRTUAL
from farm_grid_model import MODEL_FILE, plot_features


FIXTURES = Path(__file__).parent / 'fixtures'
ASSETS = FIXTURES.parents[1] / 'assets' / 'farm'
SCENES = {
    'empty': (3, ('grid_empty.png',)),
    'white': (3, ('grid_buds.png', 'grid_mature.png')),
    'pink': (4, ('grid_pink_mature.jpg',
                 *(path.name for path in sorted(FIXTURES.glob('grid_pink_animation_*.jpg'))),
                 *(path.name for path in sorted(FIXTURES.glob('grid_pink_evening_*.jpg'))))),
    'caravan': (5, ('garden_caravan.jpg',)),
    'full': (6, ('fully_unlocked_garden_board.jpg',)),
}


def collect_samples():
    vision = FarmVision(ASSETS)
    samples = {}
    for scene, (unlocked_rows, names) in SCENES.items():
        features, labels = [], []
        for name in names:
            with Image.open(FIXTURES / name) as source:
                if scene == 'full':
                    image = Image.new('RGB', VIRTUAL)
                    image.paste(source, (0, 1040))
                else:
                    image = source.convert('RGB')
            bx, by = vision.board_position(image)
            frame = vision.bgr(image)
            for row in range(6):
                for col in range(4):
                    features.append(plot_features(frame, bx + 90 * (col-row), by + 42 * (col+row)))
                    labels.append(1 if row < unlocked_rows else -1)
        samples[scene] = (np.asarray(features), np.asarray(labels))
    return samples


def fit(groups):
    features = np.concatenate([x for x, _ in groups])
    labels = np.concatenate([y for _, y in groups])
    center = features.mean(axis=0)
    scale = np.maximum(features.std(axis=0), .04)
    normalized = (features - center) / scale
    weights = np.linalg.solve(normalized.T @ normalized + 20 * np.eye(features.shape[1]),
                              normalized.T @ (labels - labels.mean())) / scale
    return weights, float(labels.mean() - center @ weights)


def main():
    groups = collect_samples()
    for scene, (features, labels) in groups.items():
        weights, bias = fit([data for name, data in groups.items() if name != scene])
        predicted = features @ weights + bias >= 0
        print(f'{scene}: {np.count_nonzero(predicted == (labels > 0))}/{len(labels)}')
    weights, bias = fit(list(groups.values()))
    (ASSETS / MODEL_FILE).write_text(json.dumps({'bias': bias, 'weights': weights.tolist()},
                                               indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
