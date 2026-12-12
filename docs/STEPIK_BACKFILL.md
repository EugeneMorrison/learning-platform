# Reviewed Stepik image backfill

Use these commands on unpublished courses. Use a planned author-edit window and have editors reload before resuming work. A full-content save from an editor opened before the backfill can restore the old links after a successful write.

## Prepare a manifest

1. Run `python manage.py plan_stepik_image_backfill --course COURSE_UUID --max-blocks 100`. If the report has more results, pass its `continuation.next_after` as `--after` on the next page.
2. Review the current course content and select the exact occurrences to approve. Use findings marked `eligible_external` and `execution_supported: true`. A recorded import establishes block origin. Review each selected URL in the editor before including it. For an approved legacy block, run the planner with `--approve-legacy-block BLOCK_UUID`. The planner reports its origin as `approved_legacy`.
3. Copy the planner's course UUID and group the approved findings by block. Copy `block`, `lesson`, `block_type`, `provenance`, and `content_fingerprint` to the block entry. Copy `field`, `element`, and `reference_hash` for each approved occurrence. Use the following version 1 format. The IDs and hashes below are examples.

```json
{
  "schema_version": 1,
  "course": "00000000-0000-4000-8000-000000000101",
  "blocks": [
    {
      "block": "00000000-0000-4000-8000-000000000102",
      "lesson": "00000000-0000-4000-8000-000000000103",
      "block_type": "TEXT",
      "provenance": "recorded_import",
      "content_fingerprint": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "references": [
        {
          "field": "html",
          "element": 1,
          "reference_hash": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        }
      ]
    }
  ]
}
```

For a legacy block, `"provenance": "approved_legacy"` explicitly records its approval. Keep one entry per block and one entry per field and element. Omit unreviewed occurrences. Use the same Django secret and database for planning and execution because the content fingerprint is keyed and tied to the reviewed revision.

Save the manifest as UTF-8 JSON with or without a byte-order mark (BOM). Each run accepts up to 4 MiB including any BOM, 1,000 blocks, 10,000 occurrences in total, and 1,000 occurrences per block. The service also bounds content reads, elapsed work, distinct download URLs, and download bytes. Use small batches so blocked work is easy to review and retry.

## Validate and apply

```text
python manage.py backfill_stepik_images --course COURSE_UUID --manifest reviewed.json
python manage.py backfill_stepik_images --course COURSE_UUID --manifest reviewed.json --apply
```

The default command validates the full manifest against current content without downloading, acquiring service locks, or changing data. Every valid occurrence is reported as `skipped` with reason `dry-run`. Apply also validates the full manifest and starts only if every occurrence passes. The service then rechecks each block, respects restore and localization locks, and writes successful replacements conditionally.

| Exit code | Meaning |
| --- | --- |
| `0` | Validation passed, or every approved occurrence applied. |
| `2` | Invalid arguments or manifest, or the full review could not be validated. No apply was started. |
| `3` | Apply was incomplete. Some occurrences may have been committed. Lock contention can also defer the entire batch. |

Standard output contains one JSON report with the mode, phase, exit code, outcome counts, and per-occurrence status and reason. The report identifies references by hash. Django writes a short error to standard error for nonzero results. CLI syntax errors such as a missing required option use Django's usage output.

After exit `3` or a stale-review conflict, run the planner again for the affected course. Already localized occurrences are ineligible. Review the remaining eligible occurrences, keep the new fingerprints, and make a fresh manifest. A block with some successful replacements has a different content fingerprint even if a failed URL is still present. Validate the new manifest before applying it.
