# D4 queue lower-edge check

- `r6-29` and `r6-30`: two headless browser cases each passed on the current tree using the actual QueueView and a text-only in-memory JobSnapshot. The latter supplies the designed long 403 guidance to the row through its existing reason lookup, with no job runner, image, network request, profile or STOP record.
- At 1280x800 and 640x400 CSS pixels (the latter represents the same layout dimensions at 200% scaling), the rendered reason could be scrolled completely inside both the list and viewport. This is a retention check, not an old-fail/new-pass reproduction or Windows Native 200% acceptance; theme CSS already had a scrollable view and expanded result row before this check.
- Real Native scaling, keyboard traversal, final queue controls and other long reasons remain to be verified against the original acceptance criteria.
