"""Build a v10 development candidate with an isolated outer validation partition."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit

import lightgbm as lgb
import numpy as np
from PIL import Image
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.model_selection import StratifiedGroupKFold

try:
    from . import train_fusion_v33 as legacy
except ImportError:
    import train_fusion_v33 as legacy


def screenshot_fingerprint(row):
    path = row.get("image_path")
    checksum = row.get("image_sha256")
    if not path or not checksum or not path.is_file() or legacy.sha256_file(path) != checksum:
        return None
    try:
        with Image.open(path) as image:
            if image.width * image.height > 16_000_000:
                return None
            thumbnail = np.asarray(image.convert("L").resize((17, 16), Image.Resampling.LANCZOS))
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    if thumbnail.std() < 8:
        return None
    return int.from_bytes(np.packbits((thumbnail[:, 1:] > thumbnail[:, :-1]).ravel()).tobytes(), "big")


def fingerprint_neighbors(fingerprints, distance=4):
    """Find close hashes using disjoint slices before checking Hamming distance."""
    bins = defaultdict(list)
    width = 256 // (distance + 1)
    mask = (1 << width) - 1
    for fingerprint in sorted(fingerprints):
        keys = [(i, (fingerprint >> (i * width)) & mask) for i in range(distance + 1)]
        for other in {value for key in keys for value in bins[key]}:
            if (fingerprint ^ other).bit_count() <= distance:
                yield fingerprint, other
        for key in keys:
            bins[key].append(fingerprint)


def url_inventory_key(url):
    """Collapse the www alias while retaining scheme, port, path and query."""
    parsed = urlsplit(url)
    return parsed._replace(netloc=parsed.netloc.removeprefix("www.")).geturl()


def inventory(paired, supplements, guard, *, group_near_duplicates=False):
    """Preserve connections before deduplicating repeated URLs or exact images."""
    parent = {}
    domain_keys = set()

    def find(key):
        parent.setdefault(key, key)
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    def connect(left, right):
        left, right = sorted((find(left), find(right)))
        parent[right] = left

    accepted = []
    fingerprints = set()
    for row in paired:
        domain = row["registrable_domain"]
        seed_url = row.get("seed_url")
        linked_urls = [url for url in [seed_url, *row.get("redirect_urls", ())] if url]
        image = row.get("image_sha256")
        if (guard.is_url_blocked(row["canonical_url"]) or any(guard.is_url_blocked(url) for url in linked_urls)
                or guard.is_image_blocked(image)):
            continue
        domain_key = ("domain", domain)
        domain_keys.add(domain_key)
        find(domain_key)
        for url in linked_urls:
            if (linked_domain := legacy.registrable_domain(url)):
                linked_key = ("domain", linked_domain)
                domain_keys.add(linked_key)
                connect(domain_key, linked_key)
        for kind, key in (("campaign", row.get("campaign_group")), ("image", image),
                          ("visual", row.get("visual_group"))):
            if key:
                connect(domain_key, (kind, key))
        if group_near_duplicates and (fingerprint := screenshot_fingerprint(row)) is not None:
            connect(domain_key, ("fingerprint", fingerprint))
            fingerprints.add(fingerprint)
            row = {**row, "visual_fingerprint": f"{fingerprint:064x}"}
        accepted.append(row)

    for left, right in fingerprint_neighbors(fingerprints):
        connect(("fingerprint", left), ("fingerprint", right))
    domain_groups = {key[1]: find(key) for key in domain_keys}
    group_names = {}
    for domain, root in sorted(domain_groups.items()):
        group_names.setdefault(root, domain)
    labels_by_url = {}
    labels_by_image = {}
    url_rows = []
    for row in [*accepted, *supplements]:
        url = legacy.normalize_url(str(row.get("canonical_url") or row.get("url") or ""))
        label = row.get("label")
        if label not in (0, 1) or isinstance(label, bool) or not url or guard.is_url_blocked(url):
            continue
        domain = legacy.registrable_domain(url)
        if not domain:
            continue
        labels_by_url.setdefault(url_inventory_key(url), set()).add(label)
        image = row.get("image_sha256")
        if image:
            labels_by_image.setdefault(image, set()).add(label)
        url_rows.append({
            "url": url, "label": label, "domain": domain, "image_sha256": image,
            "group": group_names.get(domain_groups.get(domain), domain),
            "source": row["source"], "supervision": row["supervision"],
            "observed_at": row.get("captured_at_utc") or row.get("observed_at"),
        })
    conflicting_url_keys = {url for url, labels in labels_by_url.items() if len(labels) > 1}
    image_conflicts = {image for image, labels in labels_by_image.items() if len(labels) > 1}
    conflicting_url_keys.update(url_inventory_key(row["url"]) for row in url_rows
                                if row["image_sha256"] in image_conflicts)
    conflicts = set()
    unique_urls = {}
    for row in url_rows:
        key = url_inventory_key(row["url"])
        if key in conflicting_url_keys:
            conflicts.add(row["url"])
        else:
            unique_urls.setdefault(key, row)
    seen_images = set()
    unique_paired = {}
    for row in accepted:
        url = row["canonical_url"]
        selected = unique_urls.get(url_inventory_key(url))
        image = row.get("image_sha256")
        if selected is None or selected["url"] != url or url in unique_paired or image in seen_images:
            continue
        unique_paired[url] = {**row, "group": selected["group"]}
        if image:
            seen_images.add(image)
    return list(unique_paired.values()), list(unique_urls.values()), sorted(conflicts), domain_groups


def supplement_rows(paths):
    """Accept observed, source-attributed URL evidence, including declared development proxies."""
    for path in paths:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                if (row.get("observed_url") is not True or row.get("synthetic") is not False
                        or not row.get("source") or not row.get("supervision")
                        or not row.get("observed_at")):
                    raise ValueError(f"Supplement lacks declared non-synthetic URL provenance: {path.name}")
                yield row


def grouped_folds(rows, seed):
    y = np.asarray([row["label"] for row in rows])
    groups = np.asarray([row["group"] for row in rows])
    if min(len(set(groups[y == label])) for label in (0, 1)) < 5:
        raise ValueError("Each class requires at least five connected groups")
    folds = list(StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=seed).split(y, y, groups))
    if any(set(y[train]) != {0, 1} or set(y[validation]) != {0, 1} for train, validation in folds):
        raise ValueError("Every grouped partition must contain both classes")
    return folds


def split_development(paired, urls, seed):
    train_idx, validation_idx = grouped_folds(paired, seed)[0]
    training = [paired[i] for i in train_idx]
    validation = [paired[i] for i in validation_idx]
    validation_groups = {row["group"] for row in validation}
    url_training = [row for row in urls if row["group"] not in validation_groups]
    return training, validation, url_training


def url_training_weights(rows, labels, paired_weight_share):
    """Balance labels within provenance strata without fitting weights on held rows."""
    if paired_weight_share is None or len({row["paired"] for row in rows}) == 1:
        return legacy.compute_balanced_class_weights(labels)
    paired_mask = np.asarray([row["paired"] for row in rows])
    weights = np.zeros(len(labels))
    for mask, share in ((paired_mask, paired_weight_share), (~paired_mask, 1 - paired_weight_share)):
        if set(labels[mask]) != {0, 1}:
            raise ValueError("Weighted URL provenance stratum lacks one label")
        weights[mask] = legacy.compute_balanced_class_weights(labels[mask]) * share * len(labels) / mask.sum()
    return weights


def fold_local_components(paired, urls, validation, seed, *, paired_weight_share=None):
    """Fit URL and visual components without any outer-validation data or inner held groups."""
    url_matrix = legacy.extract_url_matrix([row["url"] for row in urls])
    url_labels = np.asarray([row["label"] for row in urls])
    positions = {row["url"]: pos for pos, row in enumerate(urls)}
    url_groups = np.asarray([row["group"] for row in urls])
    outer_urls = [row["canonical_url"] for row in validation]
    if set(url_groups) & {row["group"] for row in validation} or any(url in positions for url in outer_urls):
        raise ValueError("Outer validation groups present in component training")
    url_scores, visual_scores = {}, {}
    params = dict(min_child_samples=20, learning_rate=.03, reg_lambda=2, random_state=seed, n_jobs=2, verbosity=-1)

    def fit_url(url_selected, trees, leaves):
        labels = url_labels[url_selected]
        if set(labels) != {0, 1}:
            raise ValueError("URL training fold lacks one class")
        url_model = lgb.LGBMClassifier(n_estimators=trees, num_leaves=leaves, **params)
        weights = url_training_weights([urls[i] for i in np.flatnonzero(url_selected)], labels, paired_weight_share)
        url_model.fit(url_matrix[url_selected], labels,
                      sample_weight=weights,
                      feature_name=list(legacy.FEATURE_NAMES_V4))
        return url_model.booster_

    def fit_visual(training, c_value):
        visible = [row for row in training if row["visual_available"]]
        if {row["label"] for row in visible} != {0, 1}:
            raise ValueError("Visual training fold lacks one class")
        visual_model = LogisticRegression(C=c_value, class_weight="balanced", max_iter=2000, random_state=seed)
        visual_model.fit(np.vstack([row["embedding"] for row in visible]), [row["label"] for row in visible])
        return visual_model

    def score_visual(model, rows):
        visible = [row for row in rows if row["visual_available"]]
        if not visible:
            return {}
        probs = model.predict_proba(np.vstack([row["embedding"] for row in visible]))[:, 1]
        return {row["canonical_url"]: float(p) for row, p in zip(visible, probs)}

    def metrics(labels, scores):
        return {"pr_auc": float(average_precision_score(labels, scores)),
                "at_fpr_limit": operating_point_at_fpr_limit(labels, scores)}

    def selection(entry):
        report = entry[2]
        return report["pr_auc"], report["at_fpr_limit"].get("recall", 0.0)

    outer_matrix = legacy.extract_url_matrix(outer_urls)
    outer_labels = np.asarray([row["label"] for row in validation])
    all_urls = np.ones(len(urls), dtype=bool)
    url_candidates = []
    for trees, leaves in ((200, 15), (300, 31)):
        model = fit_url(all_urls, trees, leaves)
        predictions = model.predict(outer_matrix)
        url_candidates.append(((trees, leaves), model, metrics(outer_labels, predictions), predictions))
    (trees, leaves), url_model, _, outer_predictions = max(url_candidates, key=selection)
    outer_scores = dict(zip(outer_urls, outer_predictions))

    visual_labels = np.asarray([row["label"] for row in validation if row["visual_available"]])
    if set(visual_labels) != {0, 1}:
        raise ValueError("Visual validation partition lacks one class")
    visual_candidates = []
    for c_value in (.01, .1, 1., 10.):
        model = fit_visual(paired, c_value)
        predictions = score_visual(model, validation)
        visual_candidates.append((c_value, model, metrics(visual_labels, np.asarray(list(predictions.values()))), predictions))
    c_value, visual_model, _, outer_visual = max(visual_candidates, key=selection)

    # Every training URL is scored out-of-fold. URL-only connected groups are
    # deterministically assigned to inner folds without consulting their labels.
    paired_folds = grouped_folds(paired, seed)
    fold_by_group = {paired[i]["group"]: fold
                     for fold, (_train, hold) in enumerate(paired_folds) for i in hold}
    url_fold = np.asarray([fold_by_group.get(group, int.from_bytes(sha256(group.encode()).digest()[:8], "big") % 5)
                           for group in url_groups])
    for fold, (train, hold) in enumerate(paired_folds):
        train_rows, hold_rows = [paired[i] for i in train], [paired[i] for i in hold]
        fold_url_model = fit_url(url_fold != fold, trees, leaves)
        fold_visual_model = fit_visual(train_rows, c_value)
        held_url_indices = np.flatnonzero(url_fold == fold)
        url_prob = fold_url_model.predict(url_matrix[held_url_indices])
        url_scores.update({urls[i]["url"]: float(p) for i, p in zip(held_url_indices, url_prob)})
        visual_scores.update(score_visual(fold_visual_model, hold_rows))
        if any(urls[positions[row["canonical_url"]]]["group"] != row["group"] for row in hold_rows):
            raise ValueError("Paired and URL component group assignments diverged")

    comparison = {"url": [{"trees": k[0], "leaves": k[1], **report} for k, _, report, _ in url_candidates],
                  "visual": [{"C": k, **report} for k, _, report, _ in visual_candidates]}
    return (url_model, visual_model, url_scores, visual_scores, outer_scores, outer_visual, c_value,
            {**params, "n_estimators": trees, "num_leaves": leaves}, url_labels, comparison)


def matrices(paired, url_rows, url_scores, visual_scores, contract):
    return legacy._build_fusion_matrix_and_labels(paired, url_rows, url_scores, visual_scores, contract)


def operating_point_at_fpr_limit(labels, scores):
    """Measure maximum recall under the same Wilson FPR bound used for release."""
    benign = scores[labels == 0]
    phishing = scores[labels == 1]
    low, high = -1, len(benign)
    while high - low > 1:
        mid = (low + high) // 2
        if legacy.wilson_interval(mid, len(benign))[1] <= .01:
            low = mid
        else:
            high = mid
    if low < 0:
        return {"feasible": False, "benign_records": len(benign),
                "zero_false_positive_wilson_upper": legacy.wilson_interval(0, len(benign))[1]}

    # The boundary score is excluded, including all ties with that score.
    boundary = np.sort(benign)[::-1][low]
    threshold = float(np.nextafter(boundary, np.inf))
    if not 0 < threshold < 1:
        return {"feasible": False, "benign_records": len(benign), "max_false_positives": low}
    tp = int(np.count_nonzero(phishing >= threshold))
    fp = int(np.count_nonzero(benign >= threshold))
    return {"feasible": True, "diagnostic_threshold": threshold,
            "max_false_positives": low, "tp": tp, "fn": len(phishing) - tp,
            "fp": fp, "tn": len(benign) - fp, "recall": tp / len(phishing),
            "recall_wilson_lower": legacy.wilson_interval(tp, len(phishing))[0],
            "fpr_wilson_upper": legacy.wilson_interval(fp, len(benign))[1]}


def fusion_selection_key(metrics):
    """Favor recall at the approved false-positive limit over overall ranking."""
    operating_point = metrics["operating_point_at_fpr_limit"]
    return (
        metrics["deployment_threshold"],
        operating_point["feasible"],
        operating_point.get("recall", 0.0),
        metrics["validation_pr_auc"],
    )


def fit_fusion(paired, training_matrix, validation, seed):
    deep, deep_y, _, deep_w, quick, quick_y, _, names = training_matrix
    val_deep, _, _, _, val_quick, val_labels, _, _ = validation
    params = dict(n_estimators=200, learning_rate=.03, random_state=seed, n_jobs=2, verbosity=-1)
    # Full and degraded deep views receive combined weight one per paired record.
    cursor = 0
    for row in paired:
        width = 3 if row["visual_available"] else 2
        deep_w[cursor:cursor + width] /= deep_w[cursor:cursor + width].sum()
        cursor += width
    if cursor != len(deep_y):
        raise ValueError("Deep view weights are misaligned")

    def fit(x, y, weights, eval_x, extra):
        model = lgb.LGBMClassifier(**params, **extra)
        model.fit(x, y, sample_weight=weights, feature_name=names)
        scores = model.booster_.predict(eval_x)
        metrics = legacy._select_oof_threshold(val_labels, scores)
        metrics["operating_point_at_fpr_limit"] = operating_point_at_fpr_limit(val_labels, scores)
        metrics["validation_pr_auc"] = float(average_precision_score(val_labels, scores))
        metrics["validation_roc_auc"] = float(roc_auc_score(val_labels, scores))
        return model.booster_, metrics

    quick_weights = legacy.compute_balanced_class_weights(quick_y)
    quick_variants = {
        name: fit(quick, quick_y, quick_weights, val_quick,
                  dict(num_leaves=leaves, min_child_samples=minimum, reg_lambda=penalty,
                       monotone_constraints=[1] + [0] * (len(names) - 1)))
        for name, leaves, minimum, penalty in (("regularized", 7, 30, 4), ("shallow", 3, 60, 8))
    }
    monotone = [1, 1] + [0] * (len(names) - 2)
    variants = {
        name: fit(deep, deep_y, deep_w, val_deep,
                  dict(num_leaves=leaves, min_child_samples=minimum, reg_lambda=penalty,
                       monotone_constraints=monotone))
        for name, leaves, minimum, penalty in (
            ("regularized", 7, 45, 4), ("interaction", 15, 15, 1), ("shallow", 3, 60, 8)
        )
    }

    def choose(candidates):
        selected = max(candidates, key=lambda key: fusion_selection_key(candidates[key][1]))
        booster, metrics = candidates[selected]
        return booster, {**metrics, "selected_variant": selected,
                         "comparison": {name: result[1] for name, result in candidates.items()}}

    return choose(quick_variants), choose(variants)


def compare_validation_scores(validation, url_scores, visual_scores, quick_scores, deep_scores):
    """Compare components and fusion on identical held records at the release FPR bound."""
    labels = np.array([row["label"] for row in validation])
    urls = [row["canonical_url"] for row in validation]
    visual_available = np.array([url in visual_scores for url in urls])
    scores = {
        "url_component": np.array([url_scores[url] for url in urls]),
        "visual_component": np.array([visual_scores.get(url, np.nan) for url in urls]),
        "quick_fusion": quick_scores,
        "deep_fusion": deep_scores,
    }
    report = {}
    for subset, mask in (("all_paired", np.ones(len(labels), dtype=bool)), ("visual_available", visual_available)):
        subset_labels = labels[mask]
        counts = Counter(map(int, subset_labels))
        entry = {"phishing": counts[1], "benign": counts[0], "scores": {}}
        for name, probabilities in scores.items():
            selected = probabilities[mask]
            available = np.isfinite(selected)
            metrics = {"available": int(available.sum())}
            if min(counts[0], counts[1]) and available.all():
                metrics.update(
                    pr_auc=float(average_precision_score(subset_labels, selected)),
                    roc_auc=float(roc_auc_score(subset_labels, selected)),
                    at_fpr_limit=operating_point_at_fpr_limit(subset_labels, selected),
                )
            entry["scores"][name] = metrics
        report[subset] = entry
    return report


def read_phish360_exclusions(path):
    inventory = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(inventory, dict):
        raise ValueError("Phish360 exclusion inventory must be a JSON object")
    urls = inventory.get("urls")
    domains = inventory.get("registrable_domains")
    digest = inventory.get("archive_sha256")
    if (inventory.get("purpose") != "Phish360 URL-model training exclusion"
            or inventory.get("source_count") != 10_748
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not isinstance(urls, list) or not urls
            or not isinstance(domains, list) or not domains
            or any(not isinstance(url, str) or legacy.normalize_url(url) != url for url in urls)
            or any(not isinstance(domain, str) or legacy.registrable_domain(domain) != domain for domain in domains)
            or len(set(urls)) != len(urls) or len(set(domains)) != len(domains)
            or len(urls) > inventory["source_count"]
            or {legacy.registrable_domain(url) for url in urls} != set(domains)):
        raise ValueError("Incomplete or invalid Phish360 URL/domain exclusion inventory")
    return inventory


def apply_protected_inventory(guard, protected):
    if not isinstance(protected, dict):
        raise ValueError("exclusion inventory must be a JSON object")
    keys = ("urls", "canonical_urls", "registrable_domains", "image_sha256")
    entries = {key: protected.get(key, []) for key in keys}
    if (not any(entries.values()) or any(not isinstance(value, list) for value in entries.values())
            or any(not isinstance(item, str) or not item for value in entries.values() for item in value)):
        raise ValueError("empty or invalid exclusion inventory")
    for raw_url in entries["urls"] + entries["canonical_urls"]:
        url = legacy.normalize_url(raw_url)
        domain = legacy.registrable_domain(url) if url else None
        if not url or not domain:
            raise ValueError("invalid exclusion URL")
        guard.urls.add(url)
        guard.www_stripped_urls.add(legacy.strip_www_url(url))
        guard.domains.add(domain)
    for domain in entries["registrable_domains"]:
        if not (canonical := legacy.registrable_domain(domain)):
            raise ValueError("invalid exclusion domain")
        guard.domains.add(canonical)
    for image in entries["image_sha256"]:
        if not re.fullmatch(r"[0-9a-fA-F]{64}", image):
            raise ValueError("invalid exclusion image checksum")
        guard.image_shas.add(image.lower())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--training-dir", type=Path, default=legacy.DEFAULT_TRAINING_DIR)
    parser.add_argument("--secondary-dir", type=Path, default=legacy.DEFAULT_V32_DIR)
    parser.add_argument("--additional-capture-dir", type=Path, action="append", default=[],
                        help="Repeat for additional development capture directories with a manifest.jsonl")
    parser.add_argument("--base-release", type=Path, default=legacy.DEFAULT_BASE_RELEASE)
    parser.add_argument("--protected-holdout", type=Path, action="append", required=True,
                        help="Repeat for all protected evaluation JSONL manifests")
    parser.add_argument("--protected-inventory", type=Path, action="append", default=[],
                        help="Repeat for protected JSON URL, registrable-domain and image SHA-256 inventories")
    parser.add_argument("--phish360-exclusions", type=Path,
                        help="Checksum-bound Phish360 URL and domain inventory from the original archive")
    parser.add_argument("--observed-url-corpus", type=Path, action="append", default=[])
    parser.add_argument("--paired-url-weight-share", type=float,
                        help="fraction of URL component fit weight for paired captures")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--experimental-small-cohort", action="store_true")
    parser.add_argument("--inventory-only", action="store_true",
                        help="Check release data eligibility and exit before fitting or writing a candidate")
    args = parser.parse_args(argv)
    if args.paired_url_weight_share is not None and not 0 < args.paired_url_weight_share < 1:
        parser.error("--paired-url-weight-share must be strictly between zero and one")
    if args.output.exists():
        parser.error("output must be a new candidate directory")
    if (not args.protected_inventory or not args.phish360_exclusions) and not args.experimental_small_cohort:
        parser.error("provide the protected-domain and Phish360 URL-training exclusion inventories")
    guard = legacy.HoldoutGuard(args.protected_holdout[0])
    for path in args.protected_holdout[1:]:
        exclusion = legacy.HoldoutGuard(path)
        for key in ("urls", "www_stripped_urls", "domains", "image_shas"):
            getattr(guard, key).update(getattr(exclusion, key))
    for path in args.protected_inventory:
        try:
            apply_protected_inventory(guard, json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            parser.error(f"{path.name}: {exc}")
    if args.phish360_exclusions:
        try:
            phish360 = read_phish360_exclusions(args.phish360_exclusions)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        guard.urls.update(phish360["urls"])
        guard.www_stripped_urls.update(map(legacy.strip_www_url, phish360["urls"]))
        guard.domains.update(phish360["registrable_domains"])
    for source in (args.training_dir, args.secondary_dir, *args.additional_capture_dir):
        if not (source / "manifest.jsonl").is_file():
            parser.error(f"required development manifest missing: {source / 'manifest.jsonl'}")
    try:
        paired = legacy.load_multimodal_records(
            args.training_dir, guard, args.secondary_dir, preserve_groups=True,
            additional_dirs=tuple(args.additional_capture_dir), require_capture_images=True,
            recover_archived_link_counts=True,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    paired, urls, conflicts, sorted_groups = inventory(
        paired, list(supplement_rows(args.observed_url_corpus)), guard, group_near_duplicates=True,
    )
    counts = Counter(row["label"] for row in paired)
    cohort_ready = len(paired) >= 10_000 and min(counts[0], counts[1]) >= 4_000
    print(json.dumps({"paired_counts": counts, "url_rows": len(urls), "groups": len(set(sorted_groups.values())),
                      "cohort_ready": cohort_ready, "label_conflicts": len(conflicts)}), flush=True)
    if args.inventory_only:
        return 0 if cohort_ready else 2
    if not cohort_ready and not args.experimental_small_cohort:
        return 2
    train, validation, url_train = split_development(paired, urls, args.seed)
    paired_training_urls = {row["canonical_url"] for row in train}
    url_train = [{**row, "paired": row["url"] in paired_training_urls} for row in url_train]
    (url_model, visual_model, train_u, train_v, val_u, val_v, c_value,
     url_params, url_labels, component_comparison) = fold_local_components(
        train, url_train, validation, args.seed, paired_weight_share=args.paired_url_weight_share,
    )
    contract = json.loads((args.base_release / "feature_contract.json").read_text(encoding="utf-8"))
    train_matrix = matrices(train, url_train, train_u, train_v, contract)
    val_url_rows = [{"url": row["canonical_url"], "label": row["label"], "domain": row["registrable_domain"]}
                    for row in validation]
    val_matrix = matrices(validation, val_url_rows, val_u, val_v, contract)
    # Pick the full view before any optional degraded variants.
    indices = np.cumsum([0, *[3 if row["canonical_url"] in val_v else 2 for row in validation[:-1]]])
    val_matrix = (val_matrix[0][indices], *val_matrix[1:])
    (quick, quick_meta), (deep, deep_meta) = fit_fusion(train, train_matrix, val_matrix, args.seed)
    validation_comparison = compare_validation_scores(
        validation, val_u, val_v, quick.predict(val_matrix[4]), deep.predict(val_matrix[0]),
    )
    validation_comparison["component_selection"] = component_comparison
    for metrics in (quick_meta, deep_meta):
        metrics["development_operating_point"] = metrics["deployment_threshold"]
        metrics["deployment_threshold"] = (
            metrics["deployment_threshold"] and cohort_ready and not args.experimental_small_cohort
        )
        metrics["development_cohort_ready"] = cohort_ready
    url_oof = [train_u[row["url"]] for row in url_train]
    url_metrics = {
        "total_urls": len(url_train), "n_trees": url_params["n_estimators"], "num_leaves": url_params["num_leaves"],
        "selected_candidate": "url_lgbm_grouped_v34",
        "oof_roc_auc": float(roc_auc_score(url_labels, url_oof)),
        "oof_pr_auc": float(average_precision_score(url_labels, url_oof)),
        "oof_brier": float(brier_score_loss(url_labels, url_oof)),
    }
    visual_artifact = {"classes": [0, 1], "coef": visual_model.coef_[0].tolist(),
                       "intercept": float(visual_model.intercept_[0])}
    visual_metrics = {"selected_C": c_value, "selected_candidate": "paired_mobileclip_balanced_lr_v34"}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as temp:
        staged = Path(temp) / "candidate"
        staged.mkdir()
        exclusion_path = staged / "trained_exclusions.json"
        legacy.export_trained_exclusions(exclusion_path, paired, urls)
        exclusions = json.loads(exclusion_path.read_text(encoding="utf-8"))
        exclusions["registrable_domains"] = sorted({*exclusions["registrable_domains"], *sorted_groups})
        (staged / "trained_exclusions.json").write_text(
            json.dumps(exclusions, indent=2) + "\n", encoding="utf-8",
        )
        provenance = {"seed": args.seed, "paired_counts": counts, "label_conflict_urls": conflicts,
                      "protected_inventories": {str(p): legacy.sha256_file(p)
                                                for p in [*args.protected_holdout, *args.protected_inventory]},
                      "phish360_exclusions_sha256": (
                          legacy.sha256_file(args.phish360_exclusions) if args.phish360_exclusions else None
                      ),
                      "supplements": {str(p): legacy.sha256_file(p) for p in args.observed_url_corpus},
                      "paired": [{key: row.get(key) for key in (
                          "capture_id", "captured_at_utc", "canonical_url", "seed_url", "label", "source", "supervision",
                          "group", "campaign_group", "visual_group", "visual_fingerprint", "image_sha256",
                          "redirect_urls", "capture_binding",
                      )} | {"split": split}
                                 for split, rows in (("training", train), ("validation", validation)) for row in rows],
                      "url_component_training": url_train, "paired_url_weight_share": args.paired_url_weight_share}
        (staged / "development_provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
        (staged / "validation_comparison.json").write_text(
            json.dumps(validation_comparison, indent=2) + "\n", encoding="utf-8",
        )
        report = legacy.write_candidate_bundle(staged, args.base_release, url_model, url_metrics, visual_artifact,
                                               visual_metrics, deep, deep_meta, quick, quick_meta, candidate_version=34)
        staged.rename(args.output)
    print(json.dumps({**report, "candidate_dir": str(args.output)}, indent=2))
    return 0 if quick_meta["deployment_threshold"] and deep_meta["deployment_threshold"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
