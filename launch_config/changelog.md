# Utility changelog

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
