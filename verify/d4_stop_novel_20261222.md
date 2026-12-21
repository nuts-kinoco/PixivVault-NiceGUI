# D4 stop notice: novel and existing header evidence

- `r6-10`: 3 failures reproduced: process 429 omitted restart, catalog durable 403 looked like ordinary authentication, and unknown gate state looked like an ordinary failure.
- `r6-14`: 33 passed across novel lookup/catalog and existing D4 bookmark, stop, ranking and recommendation checks. The 403 status passes through a transient lookup field; durable job codes and stop records are unchanged.
- `r6-12`: 28 passed, 4 failed in `test_dots_learning_stop.py`. Those four expect HTTP codes in the compact heading; `test_d001_d002_ui_20261127.py` and `test_db_banner_context_20261214.py` assert exact compact headings without the codes, while the codes appear in `stop_reason`. This conflict has not been resolved or accepted; no existing assertion has been removed.
- Remaining: inventory and verify other stop screens and 10-tab combinations; these checks do not establish Native acceptance.
- `r6-15`: automation unknown-state distinction failed 1, confirmed-stop precedence passed 1. `r6-17`: 20 passed including existing automation metadata tests; confirmed stop still takes precedence over an unverified gate.
- `r6-18`: four new following-cache cases failed before the view accepted the actual snapshot. `r6-19`: 40 passed across the new cases and existing sync/view tests. The unknown, never-synced empty, synced-empty and retained-author states are distinct; no gate behavior changed.
- `r6-21`: 3 ugoira preview stop notices failed before the change. `r6-23`: 32 passed, including existing media view tests. `r6-22` exposed an outdated existing novel-view stub lacking the `library` keyword; it was updated without changing that test's assertions.
