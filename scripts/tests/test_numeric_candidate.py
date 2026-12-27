"""Parity checks for bounded numeric inference and its artifact conversion."""

import json

import lightgbm
import numpy as np
import pytest

from scripts.export_numeric_candidate import convert, digest, encoded, export_booster
from services.numeric_booster import BACKEND, NumericBooster, load_numeric_booster


@pytest.mark.parametrize("use_missing,zero_as_missing", [(True, False), (True, True), (False, False)])
def test_numeric_inference_retains_native_missing_behavior(use_missing, zero_as_missing):
    random = np.random.default_rng(12)
    data = random.normal(size=(128, 2))
    y = data[:, 0] > 0
    data[::9, 0] = np.nan
    data[::11, 1] = 0
    native = lightgbm.train(
        {"objective": "binary", "verbosity": -1, "num_threads": 1, "min_data_in_leaf": 5,
         "use_missing": use_missing, "zero_as_missing": zero_as_missing, "sigmoid": 1.5},
        lightgbm.Dataset(data, label=y), num_boost_round=5,
    )
    numeric = NumericBooster(export_booster(native))
    probes = np.array([[np.nan, 0], [0, np.nan], [-1e-36, 1e-36], [-1, 1], [3, -3]])
    np.testing.assert_allclose(numeric.predict(probes), native.predict(probes, num_threads=1), atol=2e-15, rtol=0)


def test_converted_candidate_rebinds_all_model_files_without_touching_source(tmp_path):
    source = tmp_path / "native"
    source.mkdir()
    data = np.arange(12).reshape(-1, 1)
    native = lightgbm.train(
        {"objective": "binary", "min_data_in_leaf": 2, "verbosity": -1, "num_threads": 1},
        lightgbm.Dataset(data, label=data[:, 0] > 4), num_boost_round=2,
    )
    model = native.model_to_string().encode()
    url_contract = encoded({"scoring_backend": "lightgbm_native_booster"})
    paths = ["quick_url", "deep_url"]
    contract = {
        "version": "scythe_fusion_v2", "scoring_backend": "lightgbm_native_booster",
        "fusion_by_path": {path: {"artifact_file": path + ".txt", "artifact_sha256": digest(model)} for path in paths},
        "components_by_path": {path: {"url": {"artifact_file": "url.txt", "artifact_sha256": digest(model),
                                               "contract_file": "url.json",
                                               "contract_sha256": digest(url_contract)}} for path in paths},
    }
    files = {"feature_contract.json": encoded(contract), "url.json": url_contract,
             **{name + ".txt": model for name in paths + ["url"]}}
    for name, payload in files.items():
        (source / name).write_bytes(payload)
    (source / "checksums.sha256").write_text(
        "".join(f"{digest(payload)}  {name}\n" for name, payload in files.items()), encoding="utf-8"
    )
    target = tmp_path / "numeric"
    convert(source, target)
    assert not list(target.glob("*.txt"))
    assert (source / "deep_url.txt").read_bytes() == model
    new = json.loads((target / "feature_contract.json").read_text(encoding="utf-8"))
    assert new["scoring_backend"] == BACKEND
    descriptor = new["components_by_path"]["deep_url"]["url"]
    assert descriptor == new["components_by_path"]["quick_url"]["url"]
    assert digest((target / descriptor["contract_file"]).read_bytes()) == descriptor["contract_sha256"]
    assert digest((target / descriptor["artifact_file"]).read_bytes()) == descriptor["artifact_sha256"]
    portable = load_numeric_booster(target / descriptor["artifact_file"], ["Column_0"])
    np.testing.assert_allclose(portable.predict(data), native.predict(data, num_threads=1), atol=2e-15, rtol=0)
    with pytest.raises(ValueError, match="feature order"):
        load_numeric_booster(target / descriptor["artifact_file"], ["swapped"])
    with pytest.raises(FileExistsError):
        convert(source, target)


def test_numeric_loader_rejects_unbounded_or_invalid_tree():
    valid = {"format": BACKEND, "features": ["f"], "sigmoid": 1, "trees": [0.25]}
    for node in ([1, 0.0, "None", True, 1.0, 2.0], [0, float("nan"), "None", False, 1.0, 2.0]):
        with pytest.raises(ValueError):
            NumericBooster({**valid, "trees": [node]})
    tree = 0.0
    for _ in range(66):
        tree = [0, 0, "NaN", True, tree, 0]
    with pytest.raises(ValueError, match="limits"):
        NumericBooster({**valid, "trees": [tree]})
