# Xiaomi Body Tracker utility

Version: `0.1.3`

This adapter exposes the Xiaomi Health weight workflow in macAPP at `/app/weijianwei/`. The portal and Gradio adapter use macAPP's Python 3.10 environment. Only the isolated worker uses this repository's locked Python 3.12 environment and `mi-fitness==0.2.0`. Garmin synchronization runs in the macAPP adapter through the existing `garminconnect` dependency and JogLog's shared authentication helper.

## Provision

From this utility directory:

```bash
uv python install 3.12
uv sync --frozen
```

When this repository is mounted as a macAPP submodule:

```bash
git submodule update --init --recursive utilities/guowuyuan/bumen/weijianwei
uv sync --project utilities/guowuyuan/bumen/weijianwei --frozen
```
 update the lastest commit
```bash
From the macAPP repo root, run:

cd /path/to/macAPP

# Check for local work first; this checkout has unrelated changes
git status

git fetch origin
git checkout aliyun
git pull --ff-only origin aliyun

# Update the submodule URL and check out the exact commit recorded by aliyun
git submodule sync --recursive
git submodule update --init utilities/guowuyuan/bumen/weijianwei

# Refresh Python environments
uv sync
uv sync --project utilities/guowuyuan/bumen/weijianwei --frozen

Verify the exact state:

git rev-parse --short HEAD
```

The utility reports a setup error if the worker interpreter is absent. Gradio callbacks never install or update packages. `WEIJIANWEI_WORKER_PYTHON` can select a pre-provisioned interpreter on the server; it is not a browser input.

## Use

1. Open **Xiaomi QR Login**, select **Start QR login**, and scan the displayed image with the Xiaomi account flow. Confirmation can take up to five minutes. **Cancel login** stops and reaps the worker.
2. Open **Weight & Report**, choose an inclusive end date, and refresh. The field defaults to the current Asia/Shanghai date on every page load. One refresh operation retrieves 28 days of weight/body-composition measurements, including pagination when required.
3. Leave **Sync new measurements to Garmin after Xiaomi refresh** checked to upload every snapshot measurement whose timestamp is not already in the private sync state. At page load the box starts checked only when `GET /api/utilities/status` reports JogLog as `running`; uncheck it to opt out. If JogLog is stopped, checking it manually still enables Garmin sync through the shared credentials.
4. Review the interactive Body tracker preview. Select up to three latest-composition cards to compare their normalized trends and per-metric summary, weekly, and daily tables; click a selected card to deselect it. The default action atomically regenerates JogLog from cached inputs, and cache-only retry is available when notebook publication fails.

Garmin receives one FIT file per sync containing all unsynced daily measurements. The FIT weight-scale profile is authoritative: weight, BMI, body-fat/hydration percentages, muscle/bone mass, basal metabolism, and visceral-fat rating use the FIT field's own unit and resolution. **Metabolic age is intentionally omitted**: Garmin Connect's FIT importer multiplies the year value by milliseconds-per-year and still labels the result "years" (for example 29 → 915150854000 years). The snapshot still retains body age for local reports, and basal metabolism is still sent. Xiaomi-only fat mass and skeletal muscle mass are not coerced into unrelated fields. Duplicate responses are treated as already synchronized; other failures leave the records pending for the next refresh.

Existing Garmin rows already showing the bogus metabolic age can be inspected and repaired with the parent's opt-in `scripts/repair_garmin_metabolic_age.py`. Default mode is a read-only dry-run; a pilot changes at most one strictly matched row, and bulk repair requires an explicit `--limit 0`. The tool matches timestamp, INDEX_SCALE source, weight, and body fat, uploads a corrected same-timestamp FIT first, and only then removes the old version. It never runs automatically.

Data comes from Xiaomi cloud and reflects the latest mobile-app synchronization. Refreshing does not synchronize the watch or phone directly.

## Runtime and security

- One server-side Xiaomi account is shared by this personal utility. Sensitive callbacks require an authenticated portal user; data is not partitioned per portal user.
- Default runtime state is under macAPP `data/.runtime/weijianwei/`. `WEIJIANWEI_RUNTIME_DIR` is a server/test override, not a Gradio input.
- The runtime directory is private. Tokens and snapshots use restrictive permissions and are excluded from git, portable packages, and `/static`.
- QR image bytes are shown only in the authenticated UI. Login URLs, tokens, account identifiers, raw SDK responses, and raw stderr are not displayed or logged.
- Login and refresh are serialized. Token auto-refresh operates on staging storage and is promoted atomically only after a valid fetch.
- Cloud failure preserves the last token, snapshot, and report. Report failure preserves the last report and any newly validated snapshot. Garmin failure does not block either operation and never exposes raw account, token, response, or filesystem details in the UI.
- Garmin authentication reuses JogLog's `data/config/.env` credentials and `GARMINTOKENS`/`~/.garminconnect` token cache. No Garmin secret is added to this submodule or its launch configuration.
- Garmin sync state contains only measurement timestamps and sync metadata in `data/.runtime/weijianwei/garmin_sync_state.json`. It is written atomically with mode 0600 and excluded from git, packages, and `/static`.
- `MACAPP_PORTAL_URL` selects the server-local status API origin and defaults to `http://127.0.0.1:8080`; `filesever.py` sets the actual listening port for children. Only the current portal `session_id` cookie is forwarded to that status endpoint, and status/proxy failures leave the checkbox unchecked without blocking page load.
- Report rendering is offline and uses only the allowlisted, token-free `weight_snapshot.json`.
- The selected body metrics rendered into `joglog_report.html` inherit macAPP's current public `/static/*` visibility. Credentials and the raw snapshot remain private, but the published report is not a private storage location.

This is not an official Xiaomi open API. Revalidate the worker after changing the pinned SDK. No MCP tools or custom FastAPI routes are exposed.
