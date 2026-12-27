"""Evaluate bounded numeric binary trees without a native model parser."""

import json
import math
from pathlib import Path


BACKEND = "lightgbm_numeric_json_v1"
MAX_BYTES = 32 * 1024 * 1024
MAX_TREES = 4096
MAX_DEPTH = 64
MAX_NODES = 262144
ZERO_THRESHOLD = 1e-35


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("invalid numeric tree value")
    return float(value)


class NumericBooster:
    def __init__(self, document):
        if not isinstance(document, dict) or document.get("format") != BACKEND:
            raise ValueError("invalid numeric tree format")
        names = document.get("features")
        trees = document.get("trees")
        if (not isinstance(names, list) or not 1 <= len(names) <= 256
                or any(not isinstance(name, str) or not name for name in names)
                or len(set(names)) != len(names)
                or not isinstance(trees, list) or not 1 <= len(trees) <= MAX_TREES):
            raise ValueError("invalid numeric tree dimensions")
        sigmoid = _number(document.get("sigmoid"))
        if sigmoid <= 0:
            raise ValueError("invalid sigmoid scale")
        remaining = MAX_NODES

        def validate(node, depth):
            nonlocal remaining
            remaining -= 1
            if remaining < 0 or depth > MAX_DEPTH:
                raise ValueError("numeric tree exceeds limits")
            if type(node) in (int, float):
                return _number(node)
            if not isinstance(node, list) or len(node) != 6:
                raise ValueError("invalid numeric tree node")
            index, threshold, missing, default_left, left, right = node
            if (type(index) is not int or not 0 <= index < len(names)
                    or missing not in ("None", "NaN", "Zero") or type(default_left) is not bool):
                raise ValueError("invalid numeric split")
            return (index, _number(threshold), missing, default_left, validate(left, depth + 1),
                    validate(right, depth + 1))

        self.names = tuple(names)
        self.sigmoid = sigmoid
        self.trees = tuple(validate(tree, 0) for tree in trees)

    def probability(self, vector):
        if len(vector) != len(self.names):
            raise ValueError("invalid numeric tree feature count")
        values = tuple(float(value) for value in vector)
        if any(math.isinf(value) for value in values):
            raise ValueError("invalid numeric tree feature value")
        total = 0.0
        for node in self.trees:
            while isinstance(node, tuple):
                index, threshold, missing, default_left, left, right = node
                value = values[index]
                if math.isnan(value) and missing != "NaN":
                    value = 0.0
                is_missing = ((missing == "NaN" and math.isnan(value))
                              or (missing == "Zero" and abs(value) <= ZERO_THRESHOLD))
                node = left if (default_left if is_missing else value <= threshold) else right
            total += node
        score = self.sigmoid * total
        try:
            return 1 / (1 + math.exp(-score))
        except OverflowError:
            return 0.0

    def predict(self, rows, *, num_threads=1):
        return [self.probability(row) for row in rows]


def load_numeric_booster(path, feature_names, *, allow_generic=False):
    with Path(path).open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("numeric tree file exceeds limits")
    try:
        model = NumericBooster(json.loads(data))
    except (RecursionError, OverflowError) as exc:
        raise ValueError("invalid numeric tree file") from exc
    expected = tuple(feature_names)
    generic = tuple(f"Column_{i}" for i in range(len(expected)))
    if model.names != expected and not (allow_generic and model.names == generic):
        raise ValueError("numeric tree feature order mismatch")
    return model
