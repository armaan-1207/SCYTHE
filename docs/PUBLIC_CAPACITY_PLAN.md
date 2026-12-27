# SCYTHE public launch and capacity plan

The Vercel dashboard is the first deployment. A stable HTTPS Docker backend is the next integration dependency. The v10 isolation boundary, report semantics, and model qualification remain release gates. Capacity is measured in simultaneous sessions and work per second, including the mix of quick scans, deep scans, uploads, email syncs, and report requests.

## Credit-backed staging rollout

- The out-of-pocket target is ₹1,000–₹2,000 per month, including storage, backups and network traffic. Prefer existing credits and use a dedicated Linux x86-64 VM for scheduled staging runs. Start sizing the load-test host at 4 vCPU and 16 GiB RAM. Confirm credits, SKU restrictions and ongoing costs before provisioning or promising an always-on launch host. Azure budget alerts report spending and do not stop it. [Azure budget documentation](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets)
- Use the team's `.xyz` coupon for the domain if its renewal cost fits. After registration, use separate hostnames for the dashboard and staging API. Keep staging behind access controls.
- The Azure retail API returned ₹10.31/hour for Central India Linux `Standard_D4as_v5` compute. That is about ₹7,528 for 730 hours or ₹206 for 20 hours, before storage, IP, traffic, tax and credits. Budget this SKU for scheduled staging only unless credits or a revised approved budget cover ongoing use. [Azure Retail Prices API](https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices)
- Keep staging separate from the current Compose stack. It uses fixed container, network and volume names, so a different Compose project name alone does not isolate it. Use independent credentials and isolated storage. Reach staging through trusted HTTPS, restrict access to test operators, and keep the sandbox, Redis, Postgres and Docker socket on private networks.
- Pass the branch CI suite and scan exact images before linking an authenticated Vercel preview to staging. Keep OAuth credentials on the backend. Run staged migrations, recovery rehearsal and controlled traffic before promoting proxy changes or opening signups. Record the target host, deployment digests and capacity evidence in the team handoff.

## Launch on one controlled Docker host

1. Start with a capped beta. The production overlay defaults to two shared browser slots per runner through `SCYTHE_SANDBOX_CONCURRENCY`. Measure the production-shaped stack on a dedicated staging host before raising this ceiling or changing worker counts. `/full` currently waits for isolated capture before dispatching deeper processing. Measure API thread and DB connection occupancy during that wait. Keep the existing endpoint contract and admit excess work before expensive capture starts. Use stable `429` for an individual quota and `503` for shared saturation, with a retry hint. Keep hard runner CPU, RAM and concurrency limits.
2. The initial production limits are 30 heavy admissions per user per 24-hour window, three outstanding jobs per user and 32 shared outstanding jobs. Full, stage-2, manual deep, file and email enqueue share the budget. Keep separate pre-auth IP controls for abuse and prevent spoofed forwarding headers. Test shared-NAT users and requests through Vercel and directly to Nginx. Keep quick and read traffic usable during heavy-work overload.
3. Track request and scan latency by path, oldest job age and queue length, browser slots and failures, memory/disk pressure, DB pool waits, Redis evictions, Gmail sync delay and backup restore age. Keep user IDs, URLs, mailbox addresses and credentials out of metric labels. Set alerts before opening signups.
4. Verify encrypted off-site backup and restoration, with a rollback drill. Validate Google sign-in and test mailbox sync separately. Keep `.eml` available while public Gmail approval is pending. Keep `MODEL_RELEASE_ENABLED=false` on new public staging until both model paths qualify.

## Measure before expanding access

- Use only a controlled staging host, provisioned test accounts and approved fixtures. Avoid third-party traffic by using controlled targets and bounded provider fixtures. Exercise normal traffic, sustained load, a sudden burst, slow providers, and worker or database interruption. Verify no cross-user access or duplicate incidents. Check that backlog drains and memory stabilizes after the burst.
- Record exact image and model versions, hardware, worker caps, rate limits, request mix and test duration. Report sustained requests and deep jobs per second, p50/p95/p99 request and completion times, `429` and `503` separately from unexpected errors, and peak resource utilization. Benchmark cold/cache-miss quick requests separately. A LightGBM inference microbenchmark omits the HTTP, queue, DB, Redis and enrichment paths and cannot support a service-throughput claim.
- Cap admissions below demonstrated capacity. Increase exposure after the representative mixed workload and recovery tests pass at the next tier. If deep work saturates first, reserve capacity for quick scanning and keep reports, sign-in and warnings available while deep admissions are limited.

Use `python scripts/staging_load.py --help` for the bounded HTTP test. Supply a dedicated staging origin, an operator-controlled scan fixture and test-account tokens kept outside Git. Collect scan completion times, queue metrics and resource usage separately. The first loopback health check returned HTTP 200 for all 60 requests at concurrency six. It exercised the existing Nginx endpoint only and provides no public capacity estimate.

### Launch burst acceptance

The launch target is 1,000 users and 20 simultaneous deep submissions. At least 19 of the 20 must have a usable, scored report within 60 seconds of first submission, including time waiting to retry and poll. Repeat the burst during a 60-minute mixed staging run. Keep the model's warm scoring latency separate from report completion.

Once the release is qualified, run the following against the private staging origin. Use 20 distinct staging accounts and their short-lived tokens. Use an operator-controlled HTTPS fixture whose query string can vary so each request runs a fresh scan.

```text
python scripts/staging_load.py --confirm-staging --deep-burst --origin <staging-origin> --fixture-url <controlled-fixture> --tokens-file <ignored-test-tokens.json> --release-manifest-sha256 <qualified-manifest-sha256> --output <unique-burst-report.json>
```

Pass `--ca-bundle` when staging uses a private CA. The script honors bounded `Retry-After` delays for 429 and 503, polls the accepted scan ID, and verifies that another test account receives 404. A late, failed or unscored report counts as a miss. A duplicate accepted scan ID or failed access check fails the burst. Placeholder reports support a plumbing test, which cannot satisfy this gate. The command measures one burst. Schedule repetitions alongside the existing mixed workload and retain the resource telemetry, version and cost evidence for the full hour.

## Scale out when measurements justify it

1. Split inference and heavy processing by workload. Set concurrency from measured memory per job and service time. Add an admission budget and scale on queue age as well as queue depth. Test quick-task latency while deep jobs run and while workers restart. Separate the Gmail workload if it delays scan jobs.
2. Replace the email directory walk with an owner-scoped Postgres index and stable cursor pagination. Use a deterministic backfill, dual-write and reconciliation checks before cutover. Make artifact transfer explicit before putting API and workers on different hosts. Keep sandbox writes in per-job local storage and publish verified private artifacts to object storage. Preserve ownership checks, integrity, retention, and deletion. Do not give browser jobs cloud artifact credentials.
3. Size database pools across all processes. Prove that retries, duplicate delivery, cache loss and failover work before moving to managed Postgres or Redis. Introduce mailbox due-time scheduling and fair claims with backoff. The current Gmail scheduler's 25-per-tick limit is a throughput cap. Failed or never-synced mailboxes can also starve others because selection orders null sync times first. Verify fairness before increasing the limit. Gmail push still requires renewing watches and catching up with history. [Google Gmail push guide](https://developers.google.com/workspace/gmail/api/guides/push)
4. Adopt a managed container platform only when multi-host operation, autoscaling and failure recovery justify it. Preserve the sandbox admission and network isolation controls on dedicated execution nodes. Put large-upload and WebSocket checks in the rollout gate for the chosen ingress. Keep Vercel serving the dashboard.

The deployment and model release checklist is in the [team handoff](SCYTHE_TEAM_RELEASE_HANDOFF.md). The capacity result must come from a mixed end-to-end staging run. [Locust documentation](https://docs.locust.io/en/stable/what-is-locust.html)

## Branch verification

The release-builder regression was reproduced locally and fixed by mocking only final staged verification while retaining the real policy checks. Local verification passed 197 script tests (one skipped), 444 backend and offline email tests (three skipped), and 21 sandbox tests. Changed-file lint, extension authentication checks, and the configured source-security scans passed. The corrected branch still requires a fresh GitHub Actions run before merge. [Historical failing run](https://github.com/armaan-1207/SCYTHE/actions/runs/51631308722)

## Private staging instance

Azure rejected South India under the subscription region policy. The private staging VM was provisioned in India South Central as `scythe-staging` in `scythe-staging-rg`, using `Standard_D4as_v4` with 4 vCPU, 16 GiB RAM and a 64 GB Standard SSD OS disk. Retail compute was ₹16.91/hour before storage, traffic, taxes or credits. The VM uses no public IP. Docker and Compose were installed and verified. Application secrets and a staging-only CA were generated on the VM. Use the Azure control plane for operations while this host is private. Check power state after deallocation. Storage charges may continue.

Before starting the runner, apply `scripts/setup_host_firewall.sh` to the actual sandbox subnet and verify that the runner passes its metadata isolation check. Reapply these rules after a host restart and verify again. The source checkout was kept in a root-only directory. Bind-mounted public dashboard assets and the PostgreSQL init script need read access inside their containers, so preserve readable modes on those files while keeping `.env` and private keys restricted. Azure denied the automatic shutdown schedule on this subscription. Use explicit deallocation after each staging session.

### First Azure staging result

All 11 enabled services started after the firewall rules and database bootstrap were corrected. The test used six concurrent clients, a private HTTPS listener on the VM, operator test accounts and a SCYTHE-owned Vercel fixture. Model release was disabled.

| Request | Count | HTTP results | p95 |
| --- | ---: | --- | ---: |
| Nginx health, separate run | 60 | 60 HTTP 200 | 17 ms |
| Scan history | 12 | 12 HTTP 200 | 88 ms |
| Quick scan | 12 | 12 HTTP 200 | 897 ms |
| Full scan submission | 6 | 2 HTTP 200, 4 HTTP 503 | 5.47 s |

The mixed run lasted 6.55 seconds and measured 4.58 HTTP requests per second. The original run counted HTTP responses and did not track report completion. The runner logs later showed four admissions rejected at the two-slot browser limit, corresponding to the four full-scan HTTP 503s.

### Full-scan backpressure

`POST /api/scans/full` now returns HTTP 503 with `Retry-After: 5` when the isolated runner rejects capture admission. The delay is guidance; the next request can still find both slots occupied. A client can wait at least the advertised delay, add jitter, and use a bounded retry count. After receiving a scan ID, poll that report instead of resubmitting the scan. A 503 without this hint can represent another capture failure. Each submission runs the v10 quick precheck before capture, so a repeated submission can create another quick-scan history entry even though rejected captures do not enqueue a deep job.

### Sustained private staging run

On 27 December 2026 IST, the rebuilt backend was exercised over VM-local HTTPS against the team’s Vercel fixture. The workload sent one quick or history request every two seconds for 120 seconds and one full scan every 20 seconds. The runner retained its two slots and model release was disabled.

| Path | Result | Latency |
| --- | --- | --- |
| Quick scans | 30 of 30 HTTP 200 | p95 439 ms |
| History | 30 of 30 HTTP 200 | p95 19 ms |
| Full scans | 6 of 6 accepted and completed | 13.0–14.2 s through readable risk report |

A separate six-client burst from the same IP produced three accepted full scans across 11 attempts. Five attempts received browser-capacity HTTP 503 with the five-second retry hint. Three attempts received HTTP 429 without a hint and stopped. One initially rejected request recovered and completed. The three burst reports took 115.6–121.1 seconds from the first attempt. All nine completed reports returned `UNKNOWN` with `is_placeholder=true`. All nine cross-account report requests returned 404.

The follow-up Nginx change adds `Retry-After: 6` to proxy-generated heavy-route rate-limit responses. An isolated local proxy test confirmed the hint and existing security headers on five rate-limit responses, and no proxy retry hint on six upstream authentication failures. The API exposes its retry hint to allowed cross-origin browser clients. With both changes deployed, a second six-client Azure burst completed all six reports across 15 attempts. The client allowed at most five attempts per scan with staggered waits. Every rejected attempt had guidance: six HTTP 503 responses advertised five seconds and three HTTP 429 responses advertised six seconds. Reports took 164.7–168.3 seconds including retries and returned `UNKNOWN` with `is_placeholder=true`. All six cross-account report requests returned 404.

These results support the tested paced workload and show that bounded retries can recover this burst. The nearly three-minute burst completion makes the tested workload unsuitable as an interactive latency target. Resource peaks, public shared-network behavior, longer soak runs and qualified-model capacity still require measurement.

### Ten-minute private staging run

The follow-up used the same private Azure VM, fixture and two runner slots with model release disabled. It sent 200 quick requests, 200 history requests and 40 full scans, one full scan every 15 seconds. All 440 submissions returned HTTP 200 on the first attempt. Quick and history p95 were 438.1 ms and 16.5 ms. All 40 full reports reached `risk_fusion_done` with `UNKNOWN` and `is_placeholder=true`. Report completion p95 was 13.16 s, including polling. All 40 cross-account report requests returned 404.

Across 49 host samples, available memory stayed above 13,316 MiB. Sampled peak memory was 479 MiB for the ordinary worker, 390 MiB for the API and 274 MiB for an individual isolated browser container. The API, proxy, runner and worker recorded zero container restarts. Measurements reflect a single fixture and source IP, with interval sampling that can miss short spikes. The run did not measure production model scoring or establish maximum throughput. The VM was deallocated after testing.
