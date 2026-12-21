# Duet startup media follow-up

- Base: `9c8b05e8a86eaebf48d2ed01ac4508d3ef3b4c7d` on `fix/pv-focus-return`.
- Baseline reproductions: background error and interrupted chunk left startup
  ready (2 failures); an ugoira error skipped the next job (1 failure); the
  shell removed its notice before a background failure (1 failure). A priority
  snapshot exposed a deferred receipt (1 failure), and the corruption notice
  showed a final count while verification was pending (1 failure).
- Those six assertions pass on the candidate. The focused file also checks
  task cancellation, ugoira cancellation, export's full receipt verification,
  delayed corruption notification, final full-snapshot publication, and the
  shell's pending notice. No artwork or image was generated for these cases.
- During the follow-up, direct library, ugoira and export entry-point tests
  failed before the shared failure guard was added (3 failures); an in-flight
  export checkpoint also failed before checkpoint guarding (1 failure).
  The final suite passes those cases and verifies that a damaged ugoira item
  does not block a subsequent valid item.
- A later candidate still allowed a viewer page save to start after failure
  (1 failure), and raised after a source had already been saved instead of
  retaining its receipt and marking the projection failure (1 failure). The
  final suite passes these and page/GIF admission-race cases.
- Final run: **104 passed in 43.09s**. It included
  `test_duet_startup_media_boundary.py`, `test_startup_media_no_images.py`,
  `test_native_media_startup_20261219.py`, `test_rev42_startup_tab_parity.py`,
  `test_startup_direct_top_20261221.py`, `test_ui_common_accessibility.py`,
  `test_quality_focus_20261217.py`, `test_a5_nonviewer_focus_browser.py`,
  `test_retained_export_reasons_20261217.py`, and
  `test_rev3_partial_bookmark_projection.py`.
  Python socket auditing and Chromium routing/proxy restrictions blocked
  non-loopback access, including in spawned Python children.
- `test_startup_media_optimization.py` was not run: its fixtures generate
  synthetic works and images, which the task excludes. Its full image/receipt
  preservation scenarios, Native UI and independent acceptance remain
  unverified. The in-memory tests do not substitute for those checks.
