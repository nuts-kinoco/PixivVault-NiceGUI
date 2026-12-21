# Optimization integration evidence

- Base: `0fda0fe8ca54577fde00dfb704f9334ae9bf2de9`. Merged in order:
  `ece6624328532cfc791ef4812797000c5aec1691`,
  `c11a5febfaf51d38392449055766647e2a02b963`, and
  `445c6bf41aac03ac624cc65c75cef878dbd84303`; no merge conflicts.
- Offline tests: optimization and startup set **87 passed**; local-media,
  thumbnail, focus and bookmark regressions **131 passed** (one Starlette
  deprecation warning); added integration boundary tests **5 passed, 1 skipped**.
  The two Windows rename tests occur in both the 87 and final boundary runs.
  The skip is the symlink-creation test: this Windows account lacks permission.
- Windows S: is local NTFS. The cache owner blocked both parent and grandparent
  renames; after close, the same renames succeeded. An existing parent junction
  was rejected before the target cache directory was created. This is evidence
  for this host/filesystem, not a proof for every Windows filesystem.
- Code path: sampled identity is used only for non-fresh `thumb`/`cover` disk
  lookups. The added tests confirm complete source reads for `view`, `original`,
  fresh thumbnails and fresh views for both a regular file and a ZIP. Existing
  in-memory hits on non-fresh reads remain as on the base. The legacy quarantine
  and similarity code calls the `original` route; managed receipt preservation
  continues through its own full verification, not the thumbnail shortcut.
- Combined benchmark: `benchmark_thumb_integration.py`, real
  `DiskThumbnailCache`, 24 synthetic JPEGs, 640x480, 267,593 bytes each,
  8 workers, index built before timing, five fresh-memory warm runs; all 24
  items hit disk in every warm run and matched the cold output. Cold 68.42 ms;
  warm 25.96, 25.62, 25.55, 25.56, 26.09 ms; median **25.62 ms**. This is an
  isolated Python cache measurement, not UI paint time. The earlier ~700 ms
  benchmark's full conditions were not available in the authorized workspace,
  so equivalence and direct comparison have not been established.
- Native UI, broader filesystems, and an independent security review were not
  performed. There were no observed unrelated test failures in these runs.
