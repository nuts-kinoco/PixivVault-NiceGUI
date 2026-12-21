# D4 SuperLike: mapping of the 12 migrated checks

Candidate before these test changes: `bff0b62de74b9d2b027e951abec3511e4d6e8705`.
`r6-2` ran both original test modules and the real headless CardGrid browser suite: **28 passed**.
No original expected action, order, effect, token, focus or undo assertion was removed. The
old Python `ui.menu_item` nodes do not exist for the migrated shelf. For that shelf the test helper
reads the real grid payload, opens a real `_RecommendGridBinding` session and sends its real event
with the emitted epoch, card key, menu sequence and action token. It awaits the actual background
task. Unmigrated shelves continue to use their original NiceGUI menu items. The browser tests exercise
the actual Vue/Quasar menu; the helper does not stand in for browser rendering or focus.

| Previously failing check | Preserved verification |
| --- | --- |
| `test_superlike_menu_keeps_the_original_items_and_the_existing_save_action` | Exact order, optional save, href and author-link test IDs through grid payload; browser `test_actual_shelf_displays_optional_save_and_open_entries` and `test_actual_shelf_preserves_menu_order_and_link` verify rendered order and link. |
| `test_former_inline_actions_are_reachable_on_the_same_menu` | Original required items remain in the menu and outside inline buttons; Vue IDs are checked in payload and the browser verifies the rendered card, menu and IDs. |
| `test_hide_items_write_the_shared_hidden_data` | Same controller state changes and undo visibility, now through grid event dispatch. |
| `test_management_menu_and_lists_stay_available_when_all_recommendations_are_hidden` | Same hide, management, restore and empty-list assertions through real controller and menu events. |
| `test_management_restore_consumes_visible_undo[authors-…-superlike-11]` | Same concurrent restore, single revision, undo and reloaded-card assertions. |
| `test_management_restoring_another_row_keeps_last_hide_reversible` | Same two hides, restore and concurrent undo assertions. |
| `test_boost_tag_search_queue_and_prefer` | Same author registration, tag, queue, delayed save and SuperLike withdrawal checks. |
| `test_recommend_queue_reports_a_definite_refusal_after_success` | Same accepted target and subsequent definite-refusal notices. |
| `test_bookmark_and_follow_menu_items_keep_the_existing_action_selection[False-operations0]` | Same action tokens, add/follow targets and visible outcome with the actual `PixivActionButtons` and fake coordinator; browser also exercises an add. |
| `test_bookmark_and_follow_menu_items_keep_the_existing_action_selection[True-operations1]` | Same action tokens, removal/unfollow targets and outcome; browser `test_actual_shelf_preserves_remove_and_unfollow_actions` exercises both. |
| `test_dismiss_item_withdraws_only_from_superlike_shelf` | Same SuperLike-only withdrawal and hidden-work check; browser `test_actual_controller_dismiss_and_undo` covers visible menu and undo. |
| `test_shelves_keep_order_and_card_actions_are_in_the_menu` | Same shelf order, empty text, menu identity, no inline action group and bookmark action ID via grid data; real browser checks rendered card and menu. |

Additional browser checks cover pointer and keyboard menu entry, Escape focus, reason-dialog focus,
hide-with-reason and undo, and disabled actions. Image-free tests do not establish saved-image
verification, actual exposure accounting, Native behavior or overall acceptance. The separate
`test_bookmark_native_startup_20261130.py` imports the old menu helper and remains to be checked in
the broader regression; passing this 12-check mapping is not a claim about that suite.

## Grouped shelf migration

- `test_hide_with_reason_item_opens_reason_dialog_without_hiding`: the actual grid-origin ID is now asserted against the dialog, and the unchanged hidden-state assertion remains. The browser tests exercise dialog focus restoration.
- `test_items_without_their_prerequisites_are_disabled_and_keyboard_opens_menu`: all original enabled/disabled assertions remain; the server checks the real opened grid session. `test_certain_shelf_shift_f10_menu_and_focus` now exercises Shift+F10, the rendered disabled entry, Escape and focus in a headless browser instead of invoking a Python listener on an element that no longer exists.
- `r6-6`: grouped shelves 3 failed before migration. `r6-8`: 39 passed after migration across focused, original recommendation parity and browser tests. The existing grouped shelf controls remain Python-managed, and a CardGrid is created per open group; total element reduction and Native acceptance across the full data set remain unmeasured.
- Additional CardGrid migrations: `test_formal3_f13.py` now checks the real binding/session per work; `test_recommend_trigger_is_overlaid_on_each_actual_shelf_card` checks the 4px top/right anchor, keyboard menu, Escape and focus in the browser for both shelf kinds. The menu is a shared client-side overlay, so it is no longer a Python child of each tile. `test_recommendation_visual.py` now compares actual grid ID plus stable card keys while retaining the expansion/fold/changed-shelf identity and exposure-worker assertions. `r6-35`: 2 failures and 2 passes (stale Python lookup and missing thumbnail test ID); `r6-36`: 4 passed. `r6-37`: 3 stale Python lookups failed; `r6-38`: 3 passed, including both background exposure failure paths. No image was created.
- `r6-40`: the offscreen recommendation grid requested a thumbnail immediately, unlike the previous `loading=lazy` path. `r6-41`: 3 browser tests passed, including zero requests while the anonymous frame was far outside the scroll viewport and one request after scrolling it near. The response contained no image and no external service was contacted; the recommend layout now retains lazy loading, while other CardGrid layouts are unchanged.
