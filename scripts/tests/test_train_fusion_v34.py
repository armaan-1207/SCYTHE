import json

import numpy as np
import pytest

from scripts import train_fusion_v34 as trainer


def records(n=70):
    generator = np.random.default_rng(42)
    for i in range(n):
        url = f"https://site{i}.example.com/" if i < 3 else f"https://domain{i}.com/"
        domain = trainer.legacy.registrable_domain(url)
        label = (i // 3 if i < 3 else i) % 2
        vec = generator.normal(size=512)
        vec /= np.linalg.norm(vec)
        yield dict(canonical_url=url, registrable_domain=domain, label=label, source="fixture",
                   supervision="fixture", capture_id=f"capture{i}", captured_at_utc="2026-01-01T00:00:00Z",
                   visual_available=True, embedding=vec, image_sha256=f"{i:064x}", scan_signals={})


def empty_guard(tmp_path):
    protected = tmp_path / "protected.jsonl"
    protected.write_text("", encoding="utf-8")
    return trainer.legacy.HoldoutGuard(protected)


def test_grouped_loader_binds_capture_and_embedding_bytes(tmp_path):
    image_hash = "a" * 64
    embedding = tmp_path / f"{image_hash}.npy"
    np.save(embedding, np.full(512, 1 / np.sqrt(512)))
    embedding_hash = trainer.legacy.sha256_file(embedding)
    row = {
        "capture_id": "fixture",
        "canonical_url": "https://example.com/",
        "label": 0,
        "image": {"sha256": image_hash},
        "visual_available": True,
        "embedding": {"path": embedding.name, "sha256": embedding_hash},
    }
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("\n" + json.dumps(row) + "\n", encoding="utf-8")
    guard = empty_guard(tmp_path)
    result = trainer.legacy.load_multimodal_records(tmp_path, guard, tranco_path=None, preserve_groups=True)
    assert result[0]["capture_binding"] == {
        "manifest": str(manifest),
        "manifest_sha256": trainer.legacy.sha256_file(manifest),
        "line": 2,
        "embedding_sha256": embedding_hash,
    }
    embedding.write_bytes(embedding.read_bytes() + b"changed")
    assert not trainer.legacy.load_multimodal_records(tmp_path, guard, tranco_path=None, preserve_groups=True)


def test_additional_capture_manifest_is_bound_and_required(tmp_path):
    extra = tmp_path / "new-run"
    extra.mkdir()
    manifest = extra / "manifest.jsonl"
    img = extra / "capture.png"
    img.write_bytes(b"fixture image bytes")
    manifest.write_text(json.dumps({"capture_id": "new", "canonical_url": "https://example.com/",
                                    "label": 0, "image": {"path": img.name,
                                    "sha256": trainer.legacy.sha256_file(img)}}) + "\n", encoding="utf-8")
    guard = empty_guard(tmp_path)

    result = trainer.legacy.load_multimodal_records(
        tmp_path, guard, tranco_path=None, preserve_groups=True, additional_dirs=(extra,),
    )

    assert result[0]["capture_id"] == "new"
    assert result[0]["capture_binding"]["manifest_sha256"] == trainer.legacy.sha256_file(manifest)
    with pytest.raises(FileNotFoundError, match="Required capture manifest missing"):
        trainer.legacy.load_multimodal_records(tmp_path, guard, additional_dirs=(tmp_path / "missing",))
    img.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Capture image checksum failed"):
        trainer.legacy.load_multimodal_records(tmp_path, guard, additional_dirs=(extra,))
    with pytest.raises(ValueError, match="Capture image checksum failed"):
        trainer.legacy.load_multimodal_records(extra, guard, require_capture_images=True)


def test_recover_archived_link_count_without_changing_other_signals(tmp_path):
    row = {"capture_id": "old", "canonical_url": "https://example.com/", "label": 0,
           "browser_features": {"dom": {"links": None, "link_count": 0}},
           "scan_signals": {"browser_dom_link_count": None, "browser_dom_link_count_available": 0,
                            "consistency_score": None, "consistency_score_available": 0}}
    (tmp_path / "manifest.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    guard = empty_guard(tmp_path)
    original = trainer.legacy.load_multimodal_records(tmp_path, guard)[0]
    recovered = trainer.legacy.load_multimodal_records(tmp_path, guard, recover_archived_link_counts=True)[0]

    assert original["scan_signals"] == row["scan_signals"]
    assert recovered["scan_signals"] == {**row["scan_signals"], "browser_dom_link_count": 0,
                                          "browser_dom_link_count_available": 1}


def test_phish360_inventory_requires_matching_url_domains_and_archive_binding(tmp_path):
    path = tmp_path / "exclusion.json"
    inventory = {
        "purpose": "Phish360 URL-model training exclusion",
        "archive_sha256": "a" * 64,
        "source_count": 10_748,
        "urls": ["https://example.com/"],
        "registrable_domains": ["example.com"],
    }
    path.write_text(json.dumps(inventory), encoding="utf-8")
    assert trainer.read_phish360_exclusions(path) == inventory
    for change in ({"registrable_domains": ["example.org"]}, {"archive_sha256": ""}, {"source_count": 1}):
        path.write_text(json.dumps({**inventory, **change}), encoding="utf-8")
        with pytest.raises(ValueError, match="Incomplete or invalid"):
            trainer.read_phish360_exclusions(path)


def test_protected_inventory_accepts_release_canonical_url_field(tmp_path):
    guard = empty_guard(tmp_path)
    trainer.apply_protected_inventory(guard, {
        "canonical_urls": ["https://www.example.org/holdout"],
        "image_sha256": ["A" * 64],
    })
    assert guard.is_url_blocked("https://example.org/another-page")
    assert guard.is_image_blocked("a" * 64)
    with pytest.raises(ValueError, match="invalid exclusion inventory"):
        trainer.apply_protected_inventory(guard, {"canonical_urls": "https://example.org/"})


def test_dependencies_are_connected_before_deduplication_and_conflicts_are_excluded(tmp_path):
    paired = list(records())
    paired[0]["campaign_group"] = paired[20]["campaign_group"] = "campaign"
    paired[20]["image_sha256"] = paired[22]["image_sha256"]
    paired[22]["visual_group"] = paired[24]["visual_group"] = "visual"
    supplements = [{
        "url": paired[24]["canonical_url"], "label": 1, "source": "other", "supervision": "other",
    }]
    retained, urls, conflicts, groups = trainer.inventory(paired, supplements, empty_guard(tmp_path))
    assert len({groups[paired[i]["registrable_domain"]] for i in (0, 20, 22, 24)}) == 1
    assert len(retained) == len(paired) - 2
    assert conflicts == [paired[24]["canonical_url"]]
    assert all(row["source"] == "fixture" for row in urls)


def test_www_aliases_preserve_paired_url_and_quarantine_conflicting_labels(tmp_path):
    paired = list(records())[3:5]
    aliases = [row["canonical_url"].replace("https://", "https://www.") for row in paired]
    supplements = [
        {"url": url, "label": label, "source": "history", "supervision": "feed"}
        for url, label in zip(aliases, [1 - paired[0]["label"], paired[1]["label"]])
    ]

    retained, urls, conflicts, _ = trainer.inventory(paired, supplements, empty_guard(tmp_path))

    assert set(conflicts) == {aliases[0], paired[0]["canonical_url"]}
    assert [row["canonical_url"] for row in retained] == [paired[1]["canonical_url"]]
    assert [row["url"] for row in urls] == [paired[1]["canonical_url"]]


def test_outer_partition_prevents_reusing_urls_on_held_domains(tmp_path):
    paired = list(records())
    supplements = [
        {"url": row["canonical_url"] + "past", "label": row["label"], "source": "history", "supervision": "proxy"}
        for row in paired
    ]
    retained, urls, _, _ = trainer.inventory(paired, supplements, empty_guard(tmp_path))
    train, validation, url_train = trainer.split_development(retained, urls, 42)
    assert not {row["group"] for row in validation} & {row["group"] for row in [*train, *url_train]}
    assert {row["label"] for row in validation} == {0, 1}
    assert len(train) + len(validation) == len(retained)


def test_url_supplements_require_observed_nonsynthetic_provenance(tmp_path):
    source = tmp_path / "urls.jsonl"
    base = {"source": "sample", "observed_at": "2026-01-01T00:00:00Z", "supervision": "feed"}
    source.write_text(json.dumps({**base, "observed_url": True, "synthetic": True}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-synthetic"):
        list(trainer.supplement_rows([source]))
    source.write_text(json.dumps({**base, "observed_url": True, "synthetic": False}), encoding="utf-8")
    assert len(list(trainer.supplement_rows([source]))) == 1


def test_fold_local_components_never_fit_held_group(monkeypatch, tmp_path):
    paired = list(records())
    retained, urls, _, _ = trainer.inventory(paired, [], empty_guard(tmp_path))
    train, validation, url_train = trainer.split_development(retained, urls, 42)
    indices = {row["canonical_url"]: i for i, row in enumerate(retained)}
    outer = {indices[row["canonical_url"]] for row in validation}
    group_by_index = {indices[row["canonical_url"]]: row["group"] for row in retained}
    seen_predictions = set()

    class Booster:
        def __init__(self, **kwargs):
            self.booster_ = self

        def fit(self, feats, labels, **kwargs):
            self.training = set(feats[:, 0])
            assert not self.training & outer
            assert set(labels) == {0, 1}

        def predict(self, feats):
            scored = set(feats[:, 0])
            assert not {group_by_index[i] for i in scored} & {group_by_index[i] for i in self.training}
            if scored != outer:
                assert not seen_predictions & scored
                seen_predictions.update(scored)
            return np.full(len(feats), .5)

    monkeypatch.setattr(trainer.lgb, "LGBMClassifier", Booster)
    monkeypatch.setattr(trainer.legacy, "extract_url_matrix", lambda urls: np.array([[indices[url]] for url in urls]))
    _, _, url_oof, visual_oof, val_url, val_visual, _, params, _, comparison = trainer.fold_local_components(
        train, url_train, validation, 42,
    )
    assert set(url_oof) == set(visual_oof) == {row["canonical_url"] for row in train}
    assert set(val_url) == set(val_visual) == {row["canonical_url"] for row in validation}
    assert (params["n_estimators"], params["num_leaves"]) == (200, 15)
    assert len(comparison["url"]) == 2
    assert [row["C"] for row in comparison["visual"]] == [.01, .1, 1., 10.]


def test_url_provenance_weighting_controls_source_mass_and_balances_labels():
    paired = np.array([True, True, False, False, False, False])
    labels = np.array([0, 1, 0, 0, 0, 1])
    weights = trainer.url_training_weights([{"paired": bool(flag)} for flag in paired], labels, .5)
    assert weights[paired].sum() == pytest.approx(3)
    assert weights[~paired].sum() == pytest.approx(3)
    for flag in (paired, ~paired):
        assert weights[flag & (labels == 0)].sum() == pytest.approx(1.5)
        assert weights[flag & (labels == 1)].sum() == pytest.approx(1.5)


def test_fpr_bound_diagnostic_excludes_ties_at_benign_boundary():
    labels = np.r_[np.zeros(484), np.ones(3)]
    scores = np.r_[.7, .7, np.zeros(482), .8, .7, .6]
    result = trainer.operating_point_at_fpr_limit(labels, scores)
    assert result["max_false_positives"] == 0
    assert result["fp"] == 0 and result["tp"] == 1
    assert result["fpr_wilson_upper"] <= .01


def test_fpr_bound_diagnostic_reports_when_even_zero_false_positives_fail():
    result = trainer.operating_point_at_fpr_limit(np.array([0, 1]), np.array([.2, .8]))
    assert result["feasible"] is False
    assert result["zero_false_positive_wilson_upper"] > .01


def test_fusion_selection_prefers_recall_at_the_allowed_false_positive_bound():
    def metrics(recall, pr_auc, deployable=False, feasible=True):
        return {
            "deployment_threshold": deployable,
            "validation_pr_auc": pr_auc,
            "operating_point_at_fpr_limit": {"feasible": feasible, "recall": recall},
        }

    key = trainer.fusion_selection_key
    assert key(metrics(.60, .88)) > key(metrics(.30, .96))
    assert key(metrics(.30, .88)) > key(metrics(.95, .99, feasible=False))
    assert key(metrics(.85, .88, deployable=True)) > key(metrics(.90, .96))


def test_near_duplicate_groups_connect_distinct_domains_before_split(tmp_path, monkeypatch):
    paired = list(records())
    base = (1 << 255) | (1 << 140)
    fingerprints = {paired[4]["canonical_url"]: base, paired[6]["canonical_url"]: base ^ 15,
                    paired[8]["canonical_url"]: base ^ 255}
    monkeypatch.setattr(trainer, "screenshot_fingerprint",
                        lambda row: fingerprints.get(row["canonical_url"]))
    retained, _, _, groups = trainer.inventory(paired, [], empty_guard(tmp_path), group_near_duplicates=True)
    assert len(retained) == len(paired)
    assert len({groups[paired[i]["registrable_domain"]] for i in (4, 6, 8)}) == 1
    assert groups[paired[10]["registrable_domain"]] != groups[paired[4]["registrable_domain"]]


def test_validation_comparison_does_not_count_missing_visual_scores_as_safe():
    paired = [{"canonical_url": str(i), "label": i % 2} for i in range(6)]
    scores = np.array([.2, .7, .3, .8, .4, .9])
    url = dict(zip((row["canonical_url"] for row in paired), scores))
    report = trainer.compare_validation_scores(paired, url, {"0": .2, "1": .9}, scores, scores)
    assert report["all_paired"]["scores"]["visual_component"] == {"available": 2}
    aligned = report["visual_available"]["scores"]
    assert aligned["visual_component"]["roc_auc"] == aligned["deep_fusion"]["roc_auc"] == 1.0
