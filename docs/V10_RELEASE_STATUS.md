# SCYTHE v10 release verification

The public release is pending model qualification and a successful sustained staging test. The launch target is 1,000 users and 20 simultaneous deep submissions. At least 19 of 20 must receive a scored report within 60 seconds of the first submission, including retries and queue time.

## v10 workflow and evidence

| Requirement in PROJECT_v10.pdf | Implementation and release check |
| --- | --- |
| Extension quick scan, cache and badge, pages 1–2 and 12 | Quick scan API and extension navigation. Verify a new scan and a cache hit, authentication, history, and expected badge or warning. |
| Browser evidence, parallel analysis and consistency, pages 3–5 and 7–9 | Stage 2, isolated capture, Celery and fusion. Verify a report after both analysis tasks, and verify timeout and worker recovery. |
| Result delivery and alerting, pages 2 and 6–7 | WebSocket and alert pipeline. Verify report ownership, warning severity and incident deduplication. Unavailable scoring stays UNKNOWN. |
| Email intake and parallel analysis, pages 10–11 | Email investigation tasks and consistency callback. Verify Gmail consent, sync, reconnect and disconnect on a test mailbox. Exercise .eml independently. |
| Manual URL and file scans, page 13 | Manual scan services. Verify quick and deep reports and file intake separately. The phishing detector does not qualify file malware detection. |

## Model comparison

The archived v33 report recorded 97.37% deep recall on an evaluation where all 2,050 phishing records came from one source. Benign records came from CISA or Tranco. Archived v26, v31, v32 and v33 reports bind the same holdout digest. Their historical results cannot establish independent qualification for the next release. The earlier v30 component metrics also use a different task and cohort.

On the grouped v34 experiment with 124 phishing and 485 benign records, deep fusion detected 59 phishing records and quick fusion detected 48 at operating points that met the Wilson false-positive cap. Deep recall was 47.58% and its Wilson lower bound was 39.00%. The deep ROC-AUC of 0.9709 describes ranking across thresholds. It does not measure recall at the required false-positive limit.

A separate matched development run used the same 663 records for URL, quick and deep scoring. At the allowed false-positive bound, URL alone caught 60 of 178 phishing records (33.7%), quick fusion caught zero, and deep fusion caught 51 (28.7%). Among the 655 records with visual scores, the visual component caught 8 of 171 phishing records. Deep fusion had the highest ranking score on all 663 records (ROC-AUC 0.971), while URL alone caught more phishing at the accepted false-positive bound. These are experimental results. The different split prevents interpreting the two v34 runs as a direct regression.

The follow-up false-positive constrained comparison used the same paired assignments and URL training inventory as the 609-record grouped experiment. At the approved bound, the deep interaction model caught 59 of 124 phishing records, the regularized model caught 49, and the shallow model caught 37. Both quick models caught 48. Selecting by recall at the approved bound kept the existing winning model on this split. Neither path qualified, and this experiment supplies no new holdout evidence.

The character TF-IDF challenger used the same 26,366 URL training records and 609 grouped validation records. The vocabulary and IDF were fitted on training URLs. Balanced logistic regression with C of 0.1, 1 and 10 caught 0, 1 and 4 of 124 phishing records at the approved bound. The existing lexical LightGBM caught 48 with the same 485 benign records and zero observed false positives. Keep LightGBM as the URL baseline. The reproducible diagnostic and metrics are in the workspace under `audit-output/v10-url-tfidf-comparison`.

The visual head comparison used cached 512-dimensional embeddings from the same grouped split. Of 609 validation records, 591 had usable embeddings, including 117 phishing and 474 benign. Across C values 0.01, 0.1, 1 and 10, the head caught at most one phishing record at the approved false-positive bound. The visual-only comparison is conditional on embedding availability. Results are under `audit-output/v10-visual-head-comparison`.

The four archived pilot journals contain three pending captures, all benign. The 55 failed phishing attempts include 36 that resolved to a non-public address, 11 other unsafe URL failures and eight capture service failures. The isolation checks must remain in place. These journals do not contain a backlog of accepted phishing captures. The current 3,042 paired records include 621 phishing and 2,421 benign, leaving a shortfall of at least 3,379 phishing and 1,579 benign records against the per-class minimum, plus 2,000 records of either class to reach 10,000.

The interim 985-record count used the old qualification exclusion file, which contains historical training domains. That file prevents training overlap during evaluation. It is unsuitable as a training exclusion list. The corrected inventory binds the two distinct archived release holdouts and blocks 7,083 domains and 5,590 image hashes. The corrected replay retained 3,042 pairs before Phish360 exclusions. The local files `protected-historical-evaluation.json` and `role-corrected-inventory-before-phish360.txt` under `audit-output/phish360-exclusion-restore` preserve those checks.

The next eligible candidate must clear development gates and freeze before collecting the independently reviewed holdout. The last preflight found an unsupported registration format and was missing four bindings. Use the [fresh registration instructions](model_release_templates/README.md) to supply the review decisions, quarantine records, reviewer attestation and candidate freeze.

The grouped trainer now records the SHA-256 of each source manifest, the capture row number and the checksum of each embedding it uses. Both primary manifests must be present. The local inventory replay bound 3,487 rows before final grouping and deduplication, including 3,289 usable embeddings.

Phish360 recovery read all 10,748 URL records from the publisher archive and produced 10,619 canonical URLs and 8,865 domain exclusions. The local inventory is in `audit-output/phish360-exclusion-restore/phish360-exclusions.json`. Applying it with the corrected historical holdout inventory left 2,851 eligible development pairs, including 562 phishing and 2,289 benign. The inventory check returned the expected failure against the approved counts and wrote no candidate. At least 3,438 phishing and 1,711 benign pairs are needed to reach the class minimums, plus another 2,000 pairs of either class to reach 10,000.

The legacy data review compared all 23 v32 and v33 shard archives with the active manifests. Every one of the 784 v32 and 1,409 v33 shard URLs was already represented. The trainer also reads the 1,320-row `salvaged_reextracted` manifest. Screening the 10,508 original VM2 rows against protected domains and image hashes, label conflicts, existing captures, HTTP status, and screenshot integrity and quality yielded zero additional pairs. A separate URL-only screen identified 189 phishing and 4,194 benign candidates across 2,903 registrable domains. These are provisional candidates pending source and original split verification. The local aggregate reports are `legacy-vm2-reuse-audit.json` and `legacy-vm2-url-only-audit.json` under `audit-output/phish360-exclusion-restore`. The 947-row v20 GPU input archive contains split labels and screenshot identities but lacks URLs and capture signals in its records index. It requires an original capture join before evaluation overlap can be established.

## Deployment gates

The host verifier rejected v33 with `qualification_holdout_previously_scored`. The older local container had accepted it. The local API and Celery worker were rebuilt, the old model worker was stopped, and the local Compose environment now disables release scoring. The loopback HTTPS infrastructure check and the 22-check local email workflow passed. Live Google consent and scoring with a newly qualified bundle still require separate verification.

- The [earlier standard CI](https://github.com/armaan-1207/SCYTHE/actions/runs/52120295925) and [earlier image and browser run](https://github.com/armaan-1207/SCYTHE/actions/runs/52118296723) apply to their recorded revisions. Verify both suites for the release revision and record image IDs. The active local stack must be checked separately.
- The private Azure staging run completed 40 paced deep scans with 13.16 seconds p95, with model scoring disabled. A separate six-client burst required about 165–168 seconds including retries. The VM was deallocated at the start of this implementation. Follow the [capacity protocol](PUBLIC_CAPACITY_PLAN.md) on a dedicated host and require the expected qualified bundle in scored reports.
- Verify the Vercel preview against the authenticated backend before opening public access. Supply the OAuth configuration through the backend and complete live sign-in and mailbox checks. See [Google's Gmail scope requirements](https://developers.google.com/workspace/gmail/api/auth/scopes).
- Include compute, storage, backups, traffic, taxes and credit expiry in the cost estimate. Spending above ₹2,000 per month after credits requires owner approval. Rehearse restoration and rollback before changing public traffic.
