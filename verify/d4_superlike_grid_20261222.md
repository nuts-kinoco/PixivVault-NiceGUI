# D4 SuperLike shelf candidate: limited evidence

- Comparison base: `ba65af85d56bd8f126569391d47523b90a226970`.
- Candidate source Git blobs: `recommend_view.py` `c80f221ad5208b4fa99e4ced419f8049a1d50884`; `card_grid.js` `b4f9ed5a3e1b55a130e8dbfc32ff44b79ca8d3e5`.
- The same 289 anonymous, image-free frame values were rendered by the actual baseline and candidate `_render_shelf` methods. Counting NiceGUI descendants of that shelf produced 14,749 and 12 respectively. This is a Python element count, not a browser DOM, CPU, memory or Native performance measurement.
- `r5-19`: 33 passed across the new shelf and browser cases, saved-media failure and shelf-difference cases, Pixiv action hub, shared menu and bookmark tests. A fake Pixiv coordinator was used; no real Pixiv request was made.
- `r5-20`: 7 passed and 12 failed in `test_x_ctx_recommend_20261118.py` and `test_r5_recommend_parity_20261210.py`. These failures include lookups for per-card Python menu elements that are now Vue elements. Their original behavioral coverage has not yet been replaced or independently verified. No test was removed or weakened.
- `r5-17`: 7 passed in the focused anonymous shelf and headless browser tests, including an unavailable visual replacement, exact target binding, stale-token rejection, context menu and focus restoration. The image-free check does not prove actual saved-image display or exposure accounting.
- `r5-23`: 2 headless tests passed against the real recommendation controller and isolated temporary preferences, using anonymous, image-free frames. They exercise hide-with-reason and SuperLike dismissal through the visible menu, including undo. They do not replace the remaining failed tests' full coverage.
- `r5-24`: 1 headless test passed for the actual shelf's menu order and link attributes. `r5-25`: 1 headless test passed for the observed-state bookmark removal and unfollow choices through the existing Pixiv action coordinator with a fake writer. No external request was made.
- Status: one shelf only; not accepted. Other shelves, full regression, 10-minute timer measurement, all ten tabs, Native behavior and independent review remain outstanding.
