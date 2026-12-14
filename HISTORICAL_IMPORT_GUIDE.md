# TROY historical Instagram import — safe rollout

This add-on imports the missing items from the prepared saved-posts + one-DM export queue. It does **not** replace `sync_reels.py`, `sync_posts.py`, `reel-sync.yml`, the website, or the classifier.

## Queue prepared from your supplied repository ZIP

- 617 Reels
- 1,148 Posts
- 1,765 candidates total

The queue was filtered against the uploaded repository snapshot (`data/reels.json`: 3,807 unique Reels; `data/posts.json`: 3 unique Posts). The importer **checks the current JSON libraries again before every item**, so it safely skips anything already added after this queue was prepared.

## Important safety design

- Every Reel goes through `automation/sync_reels.py`'s existing `process()` function.
- Every Post goes through `automation/sync_posts.py`'s existing `process()` function.
- The existing processors check the shortcode before fetching Instagram media.
- No JSON records or cover files are fabricated from DM metadata. Media, previews, categories, and dates come from the established TROY processors.
- Each run processes only one numbered batch. The workflow refuses to run on `main` or any branch other than `feature/historical-bulk-import`.
- The workflow shares the existing sync concurrency lock so normal Telegram ingestion and the historical import do not write simultaneously.
- The full existing validator must pass before a batch is committed.

## Rollout steps

### Phase 1 — add the import tool (no library records are imported)

1. In GitHub Desktop, fetch/pull the latest `main`.
2. Create branch `feature/historical-import-tools` from `main`.
3. Copy the files from this patch into the matching paths in the repository. They are add-only files.
4. Install the test runner and run the tests locally: `python -m pip install pytest` then `python -m pytest -q automation/tests`.
5. Push the branch and create a PR to `main`. Review it: it should add only the `.github/imports` queue, importer, tests, workflow, and this guide. It must not change `data/reels.json`, `data/posts.json`, `index.html`, covers, or classifier files.
6. Merge this tooling-only PR. This places the manual workflow file on the default branch; no historical items have been imported yet.

### Phase 2 — import on an isolated feature branch

1. Pull the updated `main` and create `feature/historical-bulk-import` from it.
2. Open GitHub → Actions → **TROY Historical Instagram Bulk Import**.
3. Select branch `feature/historical-bulk-import`.
4. First run batch number `1`, batch size `25`, with **dry_run = true**. Confirm the log shows 25 planned items and no unexpected duplicates.
5. Run batch number `1` again with **dry_run = false**. Check that the run finishes, covers are created, categories look reasonable, and the validator passes.
6. Continue with batch numbers `2`, `3`, ... using the same batch size. Keep the batch size the same so the queue ranges remain stable. The default is 25; after observing a successful run and duration, you may choose a larger size up to 50, but large batches can hit Instagram throttling or GitHub job time limits.
7. If a batch reports extraction errors, rerun that same batch number. Items already successfully committed will be skipped; unresolved items will be attempted again. Review persistent failures separately rather than repeatedly hammering Instagram.
8. When all batches are complete, review the final library and open a PR from `feature/historical-bulk-import` to `main`. Ensure there are no deletions or changes to existing records, and that the validator passes.
9. Merge the import PR to publish the new library entries through the existing GitHub Pages deployment.

## Queue numbering

The queue has 1,765 entries. Batch size 25 gives 71 batches; batch 71 contains the final 15 entries. Batch size 50 gives 36 batches; batch 36 contains the final 15 entries. Keep one batch size for the entire import.

## Notes

- A candidate can still fail if the Instagram item was deleted, private, blocked, or its media cannot be fetched. The import process does not create a fake card for it.
- The original DM export includes two records without a usable post/Reel URL. They are not in the queue.
- The uploaded repository ZIP is the comparison baseline. The importer performs a second live-branch duplicate check at runtime, which is the final safeguard if the repo has changed since that ZIP was created.
