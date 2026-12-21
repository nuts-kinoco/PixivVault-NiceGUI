# Focus return: candidate evidence

- Base: 5145732bf8834b0b5f6c66c47095daad3d365a15, branch `fix/pv-focus-return`.
- The data-free queue fixture executes a completed 7/7 job in memory. A DOM
  observer records `document.activeElement` in the first frame after the
  confirmation disappears. On the base, cancel and Escape both recorded
  `BODY` (2 failed); the old eventual-focus assertion alone passed both.
- The candidate passes the same two cases and the added removed-opener and
  confirmed-deletion cases. The latter checks a surviving queue control.
- Final candidate: 70 passed, 138.12s, with Python 3.13 and headless Chromium.
  The six test files were `test_a5_nonviewer_focus_browser.py`,
  `test_f2_5_dialog_opening_focus.py`, `test_f2_5_menu_opening_focus.py`,
  `test_f2_4_preferences_focus_browser.py`,
  `test_fix2_recommend_menu_focus_browser.py`, and
  `test_menu2_recommend_escape_browser.py`. Pytest used `-p no:cacheprovider`
  and an isolated basetemp; the Python socket audit and browser routing,
  DNS and proxy restrictions blocked non-loopback traffic. The audit was
  propagated to Python child processes; a child external DNS probe was denied.
- Static inventory (corrected by AST on 2026-12-22): 31 `managed_dialog` call sites and seven Python menu or
  context-menu constructors. Custom JavaScript menus and viewer overlays also
  exist. This inventory is not an exhaustive behavioral acceptance sweep.
- Native UC-0283, every product overlay and an independent review remain
  unverified. Headless browser success does not establish Native acceptance.
