# Utility changelog

## 0.1.3 - 2026-12-13

### Fixed

- Garmin FIT uploads no longer include metabolic age. Garmin Connect's FIT importer multiplies the year value by 31,556,926,000 ms/year and still displays it as years; omitting the field leaves it blank instead of nonsensical. Body age remains available in the local snapshot and reports.
- Added documentation for the parent's opt-in `scripts/repair_garmin_metabolic_age.py`: dry-run inventory, one-row pilot, strict timestamp/source/weight/body-fat matching, upload-first repair, and explicit bulk limit. Existing bad Garmin rows are not changed automatically.

## 0.1.2 - 2026-12-13

### Added

- Added an authenticated page-load checkbox that starts checked when the portal reports JogLog as running and acts as an opt-out for automatic Garmin synchronization. It can still be checked manually while JogLog is stopped because Garmin uses the existing shared credentials, not JogLog's runtime process.
- After each successful Xiaomi refresh, unsynced measurements are uploaded to Garmin in one standards-based FIT file. Weight, BMI, body-fat and hydration percentages, muscle and bone mass, basal metabolism, metabolic age, and visceral-fat rating follow the Garmin FIT field units and quantization; snapshot-only fat mass and skeletal muscle mass are omitted.
- Added private atomic `garmin_sync_state.json` storage so successful and duplicate uploads are not repeated. Garmin failures are sanitized and do not block snapshot creation or JogLog publication.

## 0.1.1 - 2026-12-12

### Changed

- The interactive Body tracker preview now places the 28-day trend first, folds Four weekly periods by default, and lets latest-composition cards select up to three metrics for the normalized chart and every summary/daily table. Selecting a fourth metric replaces the oldest; clicking a selected card deselects it. The dependency-free HTML retains a weight-only no-JavaScript fallback.

### Fixed

- The inclusive end date now refreshes to the current Asia/Shanghai date on each Gradio page load instead of retaining the subprocess launch date.

## 0.1.0 - 2026-12-04

### Added

- Added authenticated Gradio tabs for QR login, 28-day Xiaomi weight synchronization, body-tracker preview, and JogLog report refresh.
- Added a locked Python 3.12 worker using `mi-fitness==0.2.0`, isolated from macAPP's Python 3.10 portal.
- Added versioned JSON Lines worker protocol, bounded subprocess lifecycle, cancellation, concurrency protection, and sanitized errors.
- Added token staging and atomic token/snapshot promotion, with token-free body measurements stored outside the public static tree.

### Fixed

- Made QR login service events strictly JSON-serializable by removing raw `image_bytes`; Gradio now decodes the validated base64 PNG only at the UI boundary, preventing bytes-serialization failures when login starts.
