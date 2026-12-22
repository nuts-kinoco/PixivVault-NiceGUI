# PV-INTEG2 scoped integration verification

- 2026-12-22 JST: assignment started 22:30:09; integrated regression ran 22:32:36–22:32:46.
- Clean starting commit `9fae140997d1e25b8c523be3ae6f583a34f56306`, branch `integ/pv-i`.
- Source under test: `8520bd27f1733dc91bd68a35fd77fd0696ac34d4`. A following evidence-only commit does not change the product.
- Six local cherry-picks, no conflicts. Before → integrated: `c2afc354 → 008a34fb`; `a5c2903c → b24a8de1`; `1521212e → b4ab499c`; `a151fba2 → 4e509f1c`; `055f0525 → 7c724a13`; `7b35f895 → 8520bd27`. Stable patch IDs match each pair.
- Product files changed: `bootstrap.py` (creation-failure message only), `ui/library_view.py` (nonpositive page count handling only), `ui/theme.py` (contrast and focus CSS only).

## Results

| Check | Integrated result | Evidence |
|---|---|---|
| Backlog page boundary, first-profile creation notice, offline runtime | 5/5 + 4/4 + 2/2 | `backlog_*.stderr.txt` |
| AUTO22 isolated per-ID contract | 20/20 executable; UC-0230 and UC-0234 not run | `auto22_integrated.jsonl` |
| AUTO112 and baseline AUTO133 | 21/21 + 21/21 local assertions | `auto112.stdout.txt`, `auto133.stdout.txt` |
| HIG dark/light CSS | 8/8 static comparisons; state and focus selectors confirmed | `hig_static.json` |

Commands, exact raw hashes and inherited evidence equality are in `manifest.json`. The AUTO22 original ledger writer enforces the old product commit and was not run or altered. For this new revision, its existing single-ID test runner (`py -3.13 -IBS tests/auto22_local.py UC-xxxx`) was invoked separately for the same previously examined IDs; original statuses are unchanged. The original AUTO22 and UC0701 files match the original Git blobs. Their working copies can have CRLF conversion.

The independently rendered HIG result (34/34; 1280×800, no requests) comes from the HIG worktree, not this run. Source blob `2c3fe6795fd3df8d69cddfc55e644be1af77c320` matches byte for byte. Its measured rendered colors and the raw-token calculations in this directory are different methods, not interchangeable. The HIG report and measurement SHA-256 were verified: `d14c1c82b75df4372f434b2410e974e98c67541787dfae14711e0481d669a3b7`, `2a1bfdbfd4cd90dba1889d911972261c2125228d706ea55e5fc368af687481bf`.

No product, WebView, browser, server, real/synthetic artwork, real DB, external request, package, deployment, or push was used for the current regression. Production behavior and user acceptance are not inferred from these component checks. Original UC0701 browser results were retained, not rerun. Backlog's full started-offline application preservation remains unverified. No guard, authentication or transport diff was introduced by integration.

Rollback, if separately requested: keep this evidence; revert the integrated changes in reverse order (`8520bd27 7c724a13 4e509f1c b4ab499c b24a8de1 008a34fb`) in the dedicated integration branch only. The original commits remain in their source branches; do not reset another worktree.
