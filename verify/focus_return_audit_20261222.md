# Focus dismissal inventory, 2026-12-22

Static enumeration of construction sites; an entry here is not a runtime pass.
The common dialog and menu dismissal methods have browser tests; individual product paths still need their own acceptance evidence.

| Kind | Source | Owner |
|---|---|---|
| dialog | automation_dialog.py:277 | build |
| dialog | duplicate_view.py:137 | trash_dialog |
| dialog | duplicate_view.py:218 | confirm_dialog |
| dialog | duplicate_view.py:242 | restore_dialog |
| dialog | failed_records_view.py:493 | _confirm_remove |
| dialog | job_views.py:724 | confirm_clear_failures |
| dialog | job_views.py:809 | _bulk_delete_event |
| dialog | job_views.py:1239 | _action_event |
| dialog | learning_reset.py:46 | __init__ |
| dialog | library_filter_panel.py:257 | open_calendar |
| dialog | native_profile_view.py:85 | __init__ |
| dialog | native_profile_view.py:503 | _open_move_dialog |
| dialog | novel_save_view.py:411 | __init__ |
| dialog | preferences_view.py:294 | __init__ |
| dialog | preferences_view.py:739 | _confirm_visual_clear |
| dialog | preferences_view.py:1137 | _uri_prompt |
| dialog | premium_gate_view.py:59 | __init__ |
| dialog | ranking_card_menus.py:83 | _build_hidden_overlay |
| dialog | ranking_view.py:282 | open_calendar |
| dialog | recommend_view.py:116 | __init__ |
| dialog | recommend_view.py:1028 | _build_management |
| dialog | shared_get_recovery_view.py:59 | __init__ |
| dialog | shell.py:361 | _build_db_banner |
| dialog | shell.py:509 | _show_account_switch |
| dialog | similar_view.py:55 | __init__ |
| dialog | stop_migration_view.py:43 | __init__ |
| dialog | stop_recovery_view.py:100 | __init__ |
| dialog | ugoira_view.py:108 | __init__ |
| dialog | unfollowed_authors_view.py:71 | __init__ |
| dialog | unified_download_view.py:592 | _build_details_dialog |
| dialog | view_history_view.py:89 | __init__ |
| menu | artwork_viewer.py:74 | __init__ |
| menu | card_context_menu.py:40 | build_context_menu |
| menu | failed_records_view.py:150 | __init__ |
| menu | ranking_card_menus.py:65 | _build_hide_manager |
| menu | recommend_view.py:987 | _build_management |
| menu | saved_folder_button.py:29 | __init__ |
| menu | unified_download_view.py:467 | _build_tools |

The AST inventory contains 31 dialog and 7 Python menu constructors. The artwork viewer binds the shared menu handler to a context menu created through `card_context_menu`; card-grid menus also have a JavaScript implementation.

Custom dismissible surfaces reviewed by source search: `candidate_tags.js` (manual popover); `card_grid.js` (card menu); `artwork_viewer.py` and `verified_image.js` (viewer/loading overlays); `author_browse_view.py`; `request_status_view.py`; `learning_toast.py` and `action_controls.py` (notifications); `shell.py` (cookie banner); `bookmark_view.py` (noninteractive preview). This is a source inventory, not proof of every dismissal path.

New observed failures: ranking, saved-folder, and failed-record menu mouse/Escape returned focus to the internal Quasar helper span; candidate-tag popover outside click failed to return to its trigger. The shared menu and candidate popover controllers were changed. Tests cover the corresponding paths and preserving an explicitly chosen outside input.

Integrated candidate test: **93 passed in 156.53s**, including 86 focus cases and
seven startup/cache cases in `tests/test_startup_media_no_images.py`. The latter
exercise actual priority scheduling, background chunking/cancellation, and
receipt cache matching without artwork or image files. Tests ran headlessly
with Python socket auditing propagated to child processes and browser network
requests limited to loopback. The focus parent is `30c3faa543d001f07023a08337cc3d420d5f0935`;
the startup parent is `786fe32b4f1a354a5d221678db16eec5f61a8b84`.

Native UIA, a full per-constructor behavior matrix, and independent acceptance remain
unverified. Every test in `tests/test_startup_media_optimization.py` uses the
synthetic-work or image helpers and was not run under the active restriction;
the seven image-free cases are narrower and do not establish full startup acceptance.
