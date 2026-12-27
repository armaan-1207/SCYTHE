"""Convert trusted, unfrozen development boosters to portable numeric inference."""

import argparse
import hashlib
import json
from pathlib import Path
import sys

import lightgbm


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "containers/backend"))
from services.numeric_booster import BACKEND, NumericBooster, MAX_DEPTH  # noqa: E402


def export_booster(booster):
    model = booster.dump_model()
    objective = model["objective"].split()
    if (objective[0] != "binary" or booster.num_model_per_iteration() != 1
            or model.get("average_output") or len(objective) != 2 or not objective[1].startswith("sigmoid:")):
        raise ValueError("numeric export requires ordinary binary boosting")

    def export_node(node, depth=0):
        if depth > MAX_DEPTH or "leaf_coeff" in node:
            raise ValueError("numeric export requires bounded constant-leaf trees")
        if "leaf_value" in node:
            return node["leaf_value"]
        if node.get("decision_type") != "<=":
            raise ValueError("numeric export does not support categorical splits")
        return [node["split_feature"], node["threshold"], node["missing_type"], node["default_left"],
                export_node(node["left_child"], depth + 1), export_node(node["right_child"], depth + 1)]

    exported = {"format": BACKEND, "features": model["feature_names"],
                "sigmoid": float(objective[1].split(":", 1)[1]),
                "trees": [export_node(tree["tree_structure"]) for tree in model["tree_info"]]}
    NumericBooster(exported)
    return exported


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(document):
    return (json.dumps(document, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")


def convert(source, output, *, shadow=False):
    files = {}
    for line in (source / "checksums.sha256").read_text(encoding="utf-8").splitlines():
        checksum, name = line.split(maxsplit=1)
        if Path(name).name != name or ":" in name or name in files:
            raise ValueError("invalid candidate manifest")
        data = (source / name).read_bytes()
        if digest(data) != checksum:
            raise ValueError("candidate checksum mismatch")
        files[name] = data

    def replace(descriptor):
        old = descriptor["artifact_file"]
        if old != Path(old).name or digest(files[old]) != descriptor["artifact_sha256"]:
            raise ValueError("candidate artifact binding mismatch")
        if old not in converted:
            new = Path(old).stem + ".numeric.json"
            if new in files:
                raise ValueError("numeric artifact name collision")
            payload = encoded(export_booster(lightgbm.Booster(model_file=str(source / old))))
            files[new] = payload
            converted[old] = (new, digest(payload))
        descriptor["artifact_file"], descriptor["artifact_sha256"] = converted[old]

    converted = {}
    if shadow:
        contract = json.loads(files["feature_contract.json"])
        if contract.get("status") != "experimental_only" or contract.get("scoring_backend") != "lightgbm_native_booster":
            raise ValueError("expected an experimental native shadow bundle")
        descriptor = {"artifact_file": "classifier.txt", "artifact_sha256": digest(files["classifier.txt"])}
        replace(descriptor)
        contract["scoring_backend"] = BACKEND
        files["feature_contract.json"] = encoded(contract)
        return write_output(output, files, converted)

    component_contracts = {}
    contract = json.loads(files["feature_contract.json"])
    if (contract["version"] != "scythe_fusion_v2" or contract["scoring_backend"] != "lightgbm_native_booster"
            or set(contract["fusion_by_path"]) != {"quick_url", "deep_url"}):
        raise ValueError("expected an unfrozen two-path native candidate")
    for descriptor in contract["fusion_by_path"].values():
        replace(descriptor)
    for components in contract["components_by_path"].values():
        descriptor = components["url"]
        name = descriptor["contract_file"]
        if name not in component_contracts:
            if digest(files[name]) != descriptor["contract_sha256"]:
                raise ValueError("URL contract binding mismatch")
            original = json.loads(files[name])
            if original["scoring_backend"] == "lightgbm_native_booster":
                original["scoring_backend"] = BACKEND
            component_contracts[name] = original
        original = component_contracts[name]
        if original["scoring_backend"] == BACKEND:
            replace(descriptor)
            files[name] = encoded(original)
            descriptor["contract_sha256"] = digest(files[name])
    contract["scoring_backend"] = BACKEND
    files["feature_contract.json"] = encoded(contract)
    return write_output(output, files, converted)


def write_output(output, files, converted):
    for name in converted:
        del files[name]
    manifest = "".join(f"{digest(data)}  {name}\n" for name, data in sorted(files.items()))
    output.mkdir(parents=True, exist_ok=False)
    for name, data in files.items():
        (output / name).write_bytes(data)
    (output / "checksums.sha256").write_text(manifest, encoding="utf-8", newline="\n")
    return digest(manifest.encode("utf-8"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trusted_candidate", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--shadow", action="store_true", help="convert an experimental shadow bundle")
    args = parser.parse_args()
    print(convert(args.trusted_candidate, args.output, shadow=args.shadow))
