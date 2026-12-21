# D4 related regression evidence

- `r6-42`: 226 passed, 5 failed, 1 intentionally skipped (the opt-in 10-minute measurement was already executed as `r6-32` and `r6-34`). Four failures are the pre-existing compact-heading conflict described in `d4_stop_novel_20261222.md`.
- The fifth was an existing recommendation adapter test that did not install the now-required read-operation owner. `r6-43`: all 7 tests in that module passed after the fixture established the owner; an additional assertion verifies that reader failures still propagate. The gate was not altered. The adapter, policy, and old test were unchanged relative to `0f28c9b1` before this correction.
- The real saved-image and Native acceptance remain unverified. The image-generating/native-profile/STOP-record fixture in `test_bookmark_native_startup_20261130.py` was not run under this task's constraints; its stale per-card Python-element checks still need an approved equivalent preserving its full wire and state assertions.
