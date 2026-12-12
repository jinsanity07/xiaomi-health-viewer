# Xiaomi Body Tracker utility

Version: `0.1.1`

This adapter exposes the Xiaomi Health weight workflow in macAPP at `/app/weijianwei/`. The portal and Gradio adapter use macAPP's Python 3.10 environment. Only the isolated worker uses this repository's locked Python 3.12 environment and `mi-fitness==0.2.0`.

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

The utility reports a setup error if the worker interpreter is absent. Gradio callbacks never install or update packages. `WEIJIANWEI_WORKER_PYTHON` can select a pre-provisioned interpreter on the server; it is not a browser input.

## Use

1. Open **Xiaomi QR Login**, select **Start QR login**, and scan the displayed image with the Xiaomi account flow. Confirmation can take up to five minutes. **Cancel login** stops and reaps the worker.
2. Open **Weight & Report**, choose an inclusive end date, and refresh. The field defaults to the current Asia/Shanghai date on every page load. One refresh operation retrieves 28 days of weight/body-composition measurements, including pagination when required.
3. Review the interactive Body tracker preview. Select up to three latest-composition cards to compare their normalized trends and per-metric summary, weekly, and daily tables; click a selected card to deselect it. The default action atomically regenerates JogLog from cached inputs, and cache-only retry is available when notebook publication fails.

Data comes from Xiaomi cloud and reflects the latest mobile-app synchronization. Refreshing does not synchronize the watch or phone directly.

## Runtime and security

- One server-side Xiaomi account is shared by this personal utility. Sensitive callbacks require an authenticated portal user; data is not partitioned per portal user.
- Default runtime state is under macAPP `data/.runtime/weijianwei/`. `WEIJIANWEI_RUNTIME_DIR` is a server/test override, not a Gradio input.
- The runtime directory is private. Tokens and snapshots use restrictive permissions and are excluded from git, portable packages, and `/static`.
- QR image bytes are shown only in the authenticated UI. Login URLs, tokens, account identifiers, raw SDK responses, and raw stderr are not displayed or logged.
- Login and refresh are serialized. Token auto-refresh operates on staging storage and is promoted atomically only after a valid fetch.
- Cloud failure preserves the last token, snapshot, and report. Report failure preserves the last report and any newly validated snapshot.
- Report rendering is offline and uses only the allowlisted, token-free `weight_snapshot.json`.
- The selected body metrics rendered into `joglog_report.html` inherit macAPP's current public `/static/*` visibility. Credentials and the raw snapshot remain private, but the published report is not a private storage location.

This is not an official Xiaomi open API. Revalidate the worker after changing the pinned SDK. No MCP tools or custom FastAPI routes are exposed.
