# Import a Stepik step or lesson

In an owned lesson of an unpublished course, open **Импорт шага из Stepik**.
Use **Из файла .step** to upload one author export, or **По ссылке Stepik** to paste one
step URL. Review the excerpt, block type, settings and rendering notices. Only
**Импортировать шаг** appends an editable block at the end of the lesson.

## Import a complete or partial lesson from the course page

On your unpublished course page, open **Уроки → Импорт урока из Stepik**. Paste
the lesson link and choose **Проверить урок**. A link containing
`/lesson/123/step/2` selects the entire lesson in this form. The single-step
control inside the lesson editor still selects only step 2.

Both forms use the OAuth application and callback below. If consent is needed,
the course form returns to the same course. The preview shows the Stepik lesson
title and a row for each position in its ordered `steps` list. Each row gives
the Stepik type and the native block type or a specific problem. If Stepik
denies access to a source, the position is still shown and the type is unknown.

**Импортировать весь урок** appears when every step is ready. If only some
steps are ready, choose **Импортировать совместимые шаги…**. The Russian
confirmation dialog shows the lesson title, total and ready counts, and the
original position, Stepik type (when known), link and reason for every omission.
Temporary retrieval errors are identified separately. Choose **Отмена** and
**Проверить урок** later to retry them, or explicitly include them among the
skips. Canceling leaves the preview open. A preview with zero ready steps or
an invalid lesson title cannot be imported.

The local export of «Цикл while» now previews with all 17 steps ready, including
step 4 (`number`). Choose **Импортировать весь урок** for this source. Confirmation appends
one editable lesson. The ready blocks keep their original relative order and
receive consecutive local positions. In the lesson editor, open **Пропущенные
шаги Stepik** to revisit the linked source positions. The list records the
reasons observed at import time and remains available to the course owner
after editing, reloading or publishing. A later source change does not update
this record automatically.

The server checks the explicitly confirmed positions against the saved preview.
It saves the lesson, ordered blocks and owner-only creation history in one
transaction. The skipped-step list lives in that history. A preview expires after ten minutes.
If the confirmation response is interrupted, retry the same preview. After a
successful commit the receipt returns the created lesson for ten minutes.
A fresh preview starts a separate import.

## Local setup for «По ссылке Stepik»

1. Sign in to Stepik and create an OAuth application. Give it a recognizable name such as
   **УЧЁБУС local import**, select **Confidential** for client type and **Authorization code**
   for authorization grant type. Register this exact redirect URI, including the trailing slash:
   `http://localhost:8000/api/stepik/oauth/callback/`. [Stepik applications](https://stepik.org/oauth2/applications/) · [Official API instructions](https://help.stepik.org/article/64188)
2. Put the application's values in **`.env` next to `manage.py`**. This file is Git-ignored.
   Shell environment variables take precedence. The frontend build requires no credentials.

   ```dotenv
   STEPIK_CLIENT_ID=<your application client ID>
   STEPIK_CLIENT_SECRET=<your application client secret>
   STEPIK_REDIRECT_URI=http://localhost:8000/api/stepik/oauth/callback/
   ```

3. From `frontend/` run `npm run build`. From the project root start or restart Django with
   `venv\Scripts\python.exe manage.py runserver`. Sign in to УЧЁБУС at **http://localhost:8000**.
   The hostname and port matter because the editor login and callback browser cookie are origin-specific.
   Save outstanding editor changes before leaving for Stepik consent.

## What happens on a link import

The editor posts to `/api/lessons/<uuid>/import-stepik/link/`. Django requests read access
through Stepik's authorization-code flow. Stepik receives the public client ID. A single-use
state and an HttpOnly, SameSite=Lax browser cookie bind the callback to the initiating browser.
The callback redirects to the original lesson with an opaque one-time receipt. The signed-in
owner redeems it there. Django then exchanges the code with the client secret and fetches the
source using the author's bearer token. The access token and secret stay server-side.

For `https://stepik.org/lesson/123/step/2?unit=456`, Django reads `GET /api/lessons/123`,
takes the **second** ID from `lessons[0].steps`, then calls `GET /api/step-sources/<id>`.
A direct `https://stepik.org/step/<id>` starts with the source request. Stepik must permit
the signed-in account to read the author source. [Stepik's source export example](https://github.com/StepicOrg/Stepik-API/blob/master/examples/save_course_source.py)

The local server holds OAuth state and preview data in its in-memory cache for up to ten
minutes. It reuses the author's access token for its advertised lifetime up to one hour and
discards refresh tokens. Restarting the process clears these records. Confirmation consumes
the preview once and rechecks course ownership and publication inside the write
transaction. It saves the reviewed content even if the Stepik step subsequently changes.
Canceling or letting a preview expire leaves the blocks and edit history untouched.
An incompatible single step is rejected. For a lesson, each omission requires
the partial confirmation described above.
Django redacts callback query strings. The shipped nginx configuration also suppresses
callback request logging. For the HTTPS callback, server settings, lesson preview limits
and deployment smoke tests, see the [production release procedure](STEPIK_RELEASE.md).

`POST /api/lessons/<uuid>/import-stepik/` accepts multipart `file` and `mode`
(`preview`, the default, or `import`). Both modes require the owning AUTHOR and an
unpublished course. Preview writes nothing; import validates again and creates
the block and its edit-history entry in one transaction. Files are limited to
1 MiB and are not retained. Source IDs, activity, arbitrary metadata and checker
programs are not copied into native block content. New imports keep a small,
separate provenance record (see Phase 2 below); existing blocks are not backfilled.

`api.stepik_import.convert_step_source()` is independent of HTTP and persistence
and handles the author source for both file and link imports.

Theory imports Stepik's `block.text` into `TEXT.content.html`. Links, images,
code examples, and tables use the native rich-text renderer. Confirmed imports
localize supported Stepik images. Remaining external images depend on the
original host, and relative URLs resolve against УЧЁБУС. Editing can normalize
markup to the native editor schema.

Choice imports the question from `block.text` and reads the options in the
order recorded in the author's `block.source.options`. Each option must have
an explicit boolean `is_correct`. The importer maps those flags to the native
answer indices and maps `preserve_order` to the inverse of `shuffle_options`.
Single-answer grading requires one correct index. Multiple-answer grading
requires the exact set. The preview reports the mode, option count, and shuffle
setting. Multiple-answer quizzes can draw a subset for each attempt. The author edits
the full pool and sample size. The server draws the number of correct options uniformly
from the feasible range (at least one), samples without replacement, then sorts or
shuffles according to the source. It grades all and only the correct options in the
issued sample. Reloading an ungraded attempt retains its draw. An incorrect submission
can be retried with a fresh draw. [Stepik choice implementation](https://github.com/StepicOrg/stepik-plugins/blob/master/stepic_plugins/quizzes/choice/__init__.py)

Single-answer sampling, always-correct grading, option feedback and unknown rules
require manual review.

| Stepik type | Native block | Accepted variant |
|---|---|---|
| `number` | NUMBER | One or more explicit decimal answers, each with a finite, nonnegative absolute tolerance. The author can edit every pair. |
| `matching` | MATCH | Nonempty prompt and at least two explicit nonempty pairs. The left column follows `preserve_firsts_order`. Each side receives independent random IDs. |
| `sorting` | SORT | Nonempty prompt and at least two nonempty items in solution order. Each item receives a random ID. |
| `fill-blanks` | FILL | Typed inputs with literal accepted alternatives or dropdown-only exercises with explicit ordered options and correct flags, explicit case sensitivity, detailed per-gap feedback and all-or-nothing grading. Text between inputs can include paragraphs, line breaks, inline emphasis, code, preformatted code and images. An input can sit inside a sentence or formatted span. |
| `table` | TABLE | Nonempty prompt, empty separate description, plain axis labels and a complete rectangular boolean key. Radio/checkbox selection, row/column shuffle and survey settings are preserved. |

MATCH and SORT labels support plain text or the native label renderer's HTML:
`br`, `b`, `i`, `strong`, `em`, `strike`, `h1`–`h3`, `ol`, `li`, `ul`,
`blockquote`, `code`, and `abbr` with optional `title`. Other label attributes
require manual review. Formatted FILL templates open in the native editor with editable HTML and a live
preview. Edit the surrounding markup and keep each `{{answer|alternative}}` in
its intended position. Image dimensions are preserved during localization.
Learners see empty fields. Existing plain templates still treat markup as literal text.

Authors can edit the dropdown labels, one per line for each field. Correct labels stay in the private template.
FILL rejects mixed typed/dropdown input, ambiguous labels, partial credit, hidden per-gap feedback,
unsupported markup and answers that collide with native template delimiters.
TABLE rejects sampled subsets, rich axis labels and separate descriptions.
Preview explains the first incompatible setting. Rejection creates no block or history entry.

All imported HTML passes the same validation, including quiz option HTML.
The importer removes `border="1"`, `cellpadding="1"`, and `cellspacing="1"`
from tables. When this occurs, preview explains that native table styling applies.

### Numerical exercises

In the lesson editor choose **Добавить блок → Численная задача**, enter the
prompt, **Правильный ответ** and **Допустимая погрешность**, then save. Use zero
for an exact numerical match. **Добавить допустимый ответ** adds another
accepted range. The same native form opens after file upload, step link or
whole-lesson import. Apply the project's migrations with `python manage.py migrate`.

All nine numerical files inspected in the local Stepik export have a single
`block.source.options` entry. Both `answer` and `max_error` are strings. The
answers are integers (including zero and a negative integer) and every error
is `"0"`. Decimal and nonzero-tolerance behavior comes from Stepik's published
checker. An answer passes when the absolute decimal difference from any key
is at most that key's tolerance. Both endpoints count. The reference uses
50 significant digits for subtraction with no fixed number of fractional
places. [Stepik numerical checker](https://github.com/StepicOrg/stepik-plugins/blob/master/stepic_plugins/quizzes/number/__init__.py)

The editor and student input send text unchanged. The grader removes ordinary
spaces even inside the number, normalizes common Unicode dashes/minus signs
and treats a comma as a decimal point. Surrounding whitespace, trailing zeroes,
an explicit sign and scientific notation are accepted. Embedded tabs, expressions,
NaN and infinities are invalid. For example, `−1 2,50` and `-125e-1` both mean
−12.5. УЧЁБУС accepts finite inputs up to 4096 characters with adjusted decimal
exponents between −999999 and 999999. Malformed numerical text receives an
incorrect verdict with a format hint. The student API and learner downloads
contain the prompt. Keys and tolerances stay in author content, author history,
and author-material exports. [Stepik decimal parser](https://github.com/StepicOrg/stepik-plugins/blob/master/stepic_plugins/utils.py)

Run `python manage.py test api.test_number_tasks` for decimal boundaries,
file/link parity, grading and export privacy. With the local export present,
the opt-in Chrome suite replays all 17 author sources from «Цикл while»
through the course-page preview and confirmation in a temporary test database.
It also checks independent native creation, author editing and learner submissions.

### Python exercises

Python exercises require the templates described below, 1–100 string input/output pairs, no test
archive, and exactly the AST of an empty `generate()` plus
`check(reply, clue): return reply.strip() == clue.strip()`. Comments and formatting
are immaterial; other executable checker code is rejected, never executed.

Native `exact` also uses `str.strip()` on both outputs: surrounding whitespace is
ignored, internal whitespace and line breaks are significant. The runner first
normalizes stdout CRLF to LF. Expected outputs containing CR are rejected for
manual review rather than silently rewritten. Visibility requires
an integer `samples_count` and exact equality of `options.samples` with that prefix
of `source.test_cases`. Every imported test has an explicit boolean visibility.
Missing or inconsistent evidence is rejected without changing the lesson.

For templates with directives, sections follow Stepik's dedent/strip convention.
The header and footer must compile independently. Cross-section statements and
future directives require manual review. The Python 3.12 starter in options must
match the parsed `::code` section.

A headings-only `source.templates_data` may contain blank lines and the headings
`::python3`, `::python3.10`, and `::python3.12`. Each heading may appear once
and `::python3.12` is required. Both `options.code_templates_header_lines_count`
and `options.code_templates_footer_lines_count` must explicitly give integer
`0` for `python3.12`. The importer then sets both wrappers to `""` and copies
the required string `options.code_templates["python3.12"]` verbatim, including
an empty string, a comment, or surrounding whitespace. The starter is editable
and can be saved empty.

The preview reports the declared base limits and the effective Python 3.12 limits
from options, alongside the local 5-second / 256-MiB per-test limits. Import does
not change the runner. Local grading stops at the first failure and records binary
correctness. Partial scoring, restricted attempts and multiple variants are
rejected. Authors should verify their exercises under the local limits.

Tests use synthetic theory and quiz data and `api/fixtures/stepik_synthetic.step`,
an invented exercise with a visible example, distinctive hidden test, header and footer. The optional local
reference test reads the git-ignored export without copying it. Run:

```text
python manage.py test api.test_stepik_import api.tests.StudentContentAndGradingTests api.tests.LessonNavigationTests api.tests.ReadAccessMatrixTests api.test_course_export api.test_course_downloads.DashboardExportTests.test_zip_complete_paid_content_and_author_protection api.test_course_downloads.DashboardExportTests.test_permissions_and_validation
cd frontend
node --test src/pages/LessonEditor.test.js
npm run build
```

After building the frontend, set `UCHEBUS_TEST_STEPIK_BROWSER=chrome` and run
`python manage.py test api.test_stepik_import.StepikEditorBrowserTests` from the
project root. This opt-in Playwright test uses installed Chrome and a temporary
Django test database to upload, edit, save, and reload a mixed lesson and both headings-only starters.

The live grading test requires a working Python 3.12 runner. It submits a correct
solution, an example-hardcoded solution, and a hidden-test runtime error through
the real runner. API tests check learner representations, edit-history/export
access, ownership, published courses, rejection rollback, and normal editing.
These check the application's disclosure boundaries; hidden Python wrappers run
in the student's process and are not a separate confidentiality sandbox.

Run `python manage.py test api.test_stepik_link` for OAuth binding, access failures,
single-use confirmation and file/API grading parity. The editor's opt-in Chrome suite
also exercises consent, return, preview, import, edit and reload using a simulated Stepik
provider. These tests use synthetic data. A live Stepik grant requires the account-owner trial below.

## Manual test with your own Stepik course

1. Open your unpublished УЧЁБУС lesson at `http://localhost:8000`. Note the last block.
2. Choose **Импорт шага из Stepik → По ссылке Stepik**, paste the URL of one supported step
   you can edit on Stepik, then click **Проверить ссылку**. If prompted, click
   **Авторизоваться на Stepik** and grant access with your course-admin account.
3. On return to the same lesson, compare the preview with your Stepik step. The last block
   should still be the one you noted. Click **Импортировать шаг** once.
4. Edit the appended block, save and reload. Verify your change and that exactly one block was added.

## Live trial for 4.3 and, or, not

In the latest author preview of lesson `2186160`, step 7 timed out during connection
or request transmission. It had passed earlier, and step 4 recovered. Step 8 was
ready as MATCH. Step 3 returned a dropdown FILL source and step 10 a sampled quiz.
The local export has ten dropdowns in step 3 and a five-of-25 pool in step 10.
Its step 8 has an empty prompt and still fails local validation.

A transient GET may make two additional attempts, after 0.25 and 0.75 seconds,
with four additional requests available across the whole lesson. Recoverable
transport failures, incomplete bodies and HTTP 408, 429, 500, 502, 503 or 504
qualify. A longer Retry-After takes precedence up to two seconds. If Stepik
requests a longer wait, the preview reports the failure for a later recheck.
Authorization, invalid JSON, incorrect source structure and compatibility errors
return immediately. The OAuth code exchange runs once.

1. With the updated backend and frontend, open the unpublished course, choose
   **Импорт урока из Stepik**, paste `https://stepik.org/lesson/2186160` and
   click **Проверить урок**. Check for 14 ready, including FILL at 3, MATCH at
   8 and QUIZ at 10. A persistent transport failure shows its position and stage.
2. Confirm **Импортировать весь урок** once. In the new lesson compare the dropdowns
   at step 3 with Stepik and check the full answer pool and sample size at step 10.
3. In the learner view, submit one wrong dropdown and check per-field feedback.
   For step 10 check that only five options appear, in their original relative
   order. Retry after an incorrect answer, select every correct option in the
   new sample, then reload to see the saved result.

## Phase 2: image inventory and import provenance

These stages do not download images, change URLs, localize historical content,
or synchronize with Stepik. `convert_step_source()` remains pure and network-free.

### Read-only inventory

`api/stepik_media/references.py` enumerates `img[src]` in the native fields below.
It parses HTML attributes, never searches all JSON strings for URLs, and does
not mutate its input. Field paths such as `options[2]` use zero-based indices;
element numbers count parsed start tags within that field from one.

| Native type | Inspected fields |
|---|---|
| TEXT | `html` |
| QUIZ | `question`, `options[]` |
| CODE, SORT, MATCH, TABLE, NUMBER | `prompt` |
| FILL | `prompt`; `template` only when `template_format == 'html'` |

All native QUIZ options are HTML-rendered. The converter escapes plain Stepik
options, so escaped literal `<img>` text is not enumerated. The component also
accepts `quiz_options_html=False` for callers with genuinely plain options.
FILL answers inside `{{...}}` are masked before parsing; ambiguous delimiters
produce an unscanned diagnostic. Plain FILL templates, code, tests, labels,
literal answers and explanations are not interpreted as HTML.

The command requires explicit scope. Replace the sample UUID placeholders:

```bash
python manage.py inventory_stepik_images --course COURSE_UUID
python manage.py inventory_stepik_images --lesson LESSON_UUID --format json
python manage.py inventory_stepik_images --block BLOCK_UUID --block ANOTHER_BLOCK_UUID
python manage.py inventory_stepik_images --all-current --max-blocks 500 --max-seconds 30 --format json
python manage.py inventory_stepik_images --course COURSE_UUID --hostname ucarecdn.stepik.net
python manage.py inventory_stepik_images --all-current --local-origin https://uchebus.ru
```

Repeated UUIDs within a scope are ORed; course, lesson and block scopes are
intersected. Hostname filters match exact case-insensitive hosts without DNS
lookups. Limits apply to the inspected scope before hostname filtering.

Defaults are 1,000 blocks, 10,000 findings (references plus diagnostics), 65,536
characters per field, 1 MiB JSON per block, 32 MiB total JSON and 30 seconds.
Flags are `--max-blocks`, `--max-findings`, `--max-field-chars`,
`--max-content-bytes`, `--max-total-bytes`, `--max-seconds`. Oversized content is
not fetched from SQLite; blocks are read one at a time in UUID order. Time is
checked between blocks, not enforced as a hard process deadline. A block that
exceeds the remaining findings budget is reported as unscanned, not partially
counted. Check `complete`, `stop_reason` and diagnostics before using counts as
totals. This bounded inventory is not a resumable backfill command.

Categories are `external` (absolute HTTP/S), `protocol-relative`, `relative`,
`local`, and `unsupported`. Local means a configured media/static path, or that
path at an explicitly supplied local origin (absolute origins in MEDIA_URL or
STATIC_URL are also recognized). Other absolute same-site paths remain external.
Protocol-relative URLs stay in their own category. Classification is syntactic:
it does not assert that a local file exists or that a URL is safe to download.
`srcset`, lazy image attributes, picture/source/SVG, CSS image references and
other unexpected constructs produce diagnostics; they are not expanded into
supported references or fetched. The CSS check is diagnostic, not a CSS parser.

JSON output includes occurrence and distinct-reference counts, hostname counts,
affected block/lesson/course counts, field locations and provenance status.
Distinct references use SHA-256 of the exact parsed attribute value, including
query and fragment. Reported URLs remove all query strings, fragments and URL
credentials; unsupported schemes are withheld. Different signed URLs can thus
have the same display but different `reference_key` values. Paths can still
contain sensitive information: keep reports in private operator storage, not
public media, tickets or Git. Reports never contain FILL answers or raw HTML.

`confirmed_import` means the block has a direct-import record, even when a file
had no source IDs. `identity_status` independently indicates API verification,
file assertions or missing identity. A block without a record is an
`unverified_candidate`, regardless of hostname, title, date or order. Neither a
Stepik CDN URL nor `Course.stepik_id` proves import provenance. Candidate reports
require author review before any future backfill. Missing provenance tables are
reported explicitly, allowing inventory before migration; the command never
creates/migrates a database. No network or media-storage APIs are used.

This command inventories current blocks only, not edit history, saved learner
snapshots or message contexts. It does not verify remote formats, byte sizes,
availability or access permissions. There is no raw-URL reporting switch.

### Minimal source tracking

Migration `0031_stepik_import_source` creates only `StepikImportSource`. It has
no data migration, rewrites no existing content and assigns no legacy origins.
Apply it through the normal reviewed migration procedure before using the new
import code; never run it against an active development database for testing.

The block UUID is the one-to-one primary key. The record contains method
(`link`/`file`), import timestamp, nullable positive 64-bit step/lesson/course
IDs and original lesson position, converter version (`1`), and identity status:

- `api_verified`: identity obtained from the authenticated API retrieval. A
  source step ID is required; lesson context comes from the resolved lesson
  list, or the API source's explicit metadata for direct step links.
- `file_asserted`: at least one valid identity value is present in the file;
  these values have not been independently verified with Stepik.
- `unknown`: a file supplies no valid identity values. The direct import itself
  is known, but its source identity is not.

Only explicit integer `id`, `lesson`, `position`, and `course` values are read.
Booleans, numeric strings, zero/negative and out-of-range values are omitted.
Course identity is preserved only when an already retrieved response explicitly
provides a single course ID. No additional requests discover course membership.
`Course.stepik_id`, unit IDs and filenames are never used as substitutes.

Step IDs are indexed but not unique: repeated imports into different blocks
are legitimate. A composite lesson/position index supports later source lookup.
Database checks enforce positive-or-null identifiers and valid method/status
combinations. These are provenance records, with no synchronization state or
source revision reconciliation.

Individual link previews cache `(content, report, identity)` privately. File
imports build identity from the submitted file after normal conversion. Lesson
previews retain `(kind, content, identity)` for each accepted source, with the
original position even when intervening steps are skipped. Provenance contributes
to the existing preview-size limit. Confirmation uses that reviewed payload
without refetching; source, block and existing creation history commit or roll
back together. Existing owner/draft checks, skip confirmation and lesson receipt
retry behavior are unchanged. Cache state remains process-local and temporary.

Deleting a block cascades to its provenance; its existing audit history is
retained according to current history behavior. Editing or moving a block keeps
the import origin, without asserting that its content still matches Stepik.
Native duplication deliberately creates no provenance record and does not create
an independently synchronized source. Historical origin reconstruction and
provenance lineage for copies are deferred. No provenance fields are added to
block content, creation snapshots, student serializers or exports. OAuth tokens
and raw author sources are never stored in the new table.

Before a later download stage, review the privacy consequence of the existing
public `/media/` behavior: copying a private Stepik image there would make its
local URL publicly retrievable. This stage does not change media access.

### Local verification

Focused suites: `api.test_stepik_media`, `api.test_stepik_provenance`.
Regression suites: `api.test_stepik_import`, `api.test_stepik_link`,
`api.test_stepik_lesson`, `api.test_number_tasks`. Run these through Django's
test runner, which uses a separate test database. The migration test additionally
uses a disposable SQLite database in a subprocess and compares existing table
rows before/after applying and reversing the additive migration.

Verification completed locally on 5 December 2026:

| Check | Result |
|---|---|
| New focused suites | 26 passed, zero failures/errors |
| Final focused + Stepik regression run | 76 passed, 10 opt-in browser tests skipped, zero failures/errors |
| Recorded broader `api` + `backend` run | 681 passed, 11 opt-in browser tests skipped, zero failures/errors; subsequent inventory edge-case changes were covered by the final focused/regression runs |
| Migration consistency | `makemigrations --check --dry-run`: no changes detected |
| Original 838-source course replay | 771 accepted, 67 rejected; unchanged baseline |
| Whole-lesson replay | 57 lessons, 28 fully compatible; all accepted source IDs and original positions retained; largest confirmation payload 62,737 bytes |

The current local database was inventoried through a disposable copy: 48 blocks,
two distinct external references in two blocks, one lesson and one course. Both
hosts were `ucarecdn.stepik.net`; both references remained unverified candidates.
Inventory of converted accepted corpus sources found 71 distinct external
references across 34 steps, all on that hostname. No images were downloaded.

Applying migration 0031 to the disposable local database copy preserved every
existing row and left the provenance table empty. Django's normal post-migration
hooks added one content type and four permissions. Inventory results were
unchanged. The original database SHA-256 remained
`160270247b907bb8db82f817a4e795e0f140afbcabbaec34ca8242087ef2949e`.
No migration was applied to the active development database or production.

## Stage C: isolated private image downloader

Stage A/B was checkpointed locally as
`d94e741665a2239eebe3986da393b97152d3b2bb`
(`feat(stepik): add image inventory and persistent import provenance`). The final
checkpoint verification covered `api`, `backend`, and `runner.tests`: 731 passed,
17 skipped, zero failures/errors (496.718 seconds), including the ten opt-in
Chrome Stepik tests. The converter replay accepted 771 of 838 sources with socket
creation and DNS disabled. Migration dry-run and whitespace checks passed.

Stage C is an independent library; import views, conversion, provenance, HTML,
database schema, and permanent storage do not call it. No migration is needed.

```python
from api.stepik_media.downloader import download_image

with download_image("https://ucarecdn.stepik.net/example") as result:
    if "error" in result:
        category = result["error"]  # safe category; no source URL or exception text
    else:
        private_path = result["path"]
        # Read/consume here. This path and its directory are deleted on exit.
```

Success also returns `format` (PNG), `source_format`, `width`, `height`, `bytes`,
and the normalized file's `sha256`. Worker results include `processing_seconds`,
`memory_limit_enforced`, and Linux `peak_rss_bytes` (null on Windows). Failures
before worker startup need not contain diagnostics. The context owns the output;
the caller must close any open file handles before leaving it. Caller exceptions,
worker failures, and timeouts clean up temporary files. The source is removed
before yielding. There is no permanent-storage operation or URL rewriting.

Implementation files:

- `api/stepik_media/downloader.py`: admission, private temporary directory,
  subprocess supervision, total deadline, ownership and cleanup.
- `api/stepik_media/image_worker.py`: minimal isolated interpreter entry point,
  Linux resource limits, categorized results without remote error text.
- `api/stepik_media/image_validation.py`: URL policy, pinned TLS connection,
  bounded streaming, byte-based image validation and normalization.
- `api/test_stepik_downloader.py`: synthetic transport, validation, and real
  subprocess tests. `SimpleTestCase` prohibits database queries.

### Security and limits

Only ASCII HTTPS URLs on exact hostname `ucarecdn.stepik.net` are admitted;
protocol-relative references become HTTPS. Port 443 is allowed. Other hosts,
ports, credentials, fragments, control characters, backslashes, and relative
paths are rejected. Percent-encoded paths/queries are passed through without
logging. No cookies, OAuth tokens, Authorization headers or proxy configuration
are used. Redirects and HTTP content encoding are rejected.

DNS is resolved once inside the supervised worker. Every returned address must
be public IPv4 or conservative native global IPv6; private/special/tunnel
addresses and mixed public/private answers fail closed. The first approved
numeric address is used directly, with no second DNS resolution, fallback, or
retry. The connected peer must match it. TLS uses the default validating SSL
context with the original Stepik hostname for certificate verification and SNI.
The worker environment omits application secrets, proxy variables and TLS
overrides. Isolated startup also excludes user site configuration and `.pth`
startup hooks; only trusted application dependencies and worker code are added.

| Limit | Enforcement |
|---|---|
| Download | 5 MiB, streamed in chunks of at most 64 KiB |
| Normalized output | 5 MiB, checked before each write |
| Decoded dimensions | At most 8,000,000 pixels; each axis at most 8192 |
| Total processing | Parent's 15-second deadline includes startup, DNS, TLS, download and validation; kill and reap on timeout |
| Linux worker address space | `RLIMIT_AS` 256 MiB; allocation failures reject the image |
| Additional Linux limits | 5 MiB `RLIMIT_FSIZE`, 15 seconds `RLIMIT_CPU`, no core dumps, 15-second alarm |
| Temporary disk | At most 10 MiB of image data per worker; source and normalized output can coexist |

Private per-job directories use OS temporary storage outside the repository and
configured public media/static roots. POSIX directories are owner-only; Linux
files use umask 077. Windows uses the user's temporary-directory ACLs. A
nonblocking lock admits one context per application process (`busy` otherwise).
Future callers must also avoid concurrent imports across application processes;
this stage adds no global scheduler or cross-process admission service.

Only static PNG, JPEG and WebP bytes are accepted. Pillow performs format
verification and a full decode with truncated-image loading disabled and
decompression-bomb warnings treated as errors. Additional PNG termination and
WebP container checks reject cases tolerated by the decoder. Animated content,
SVG, unsupported formats, invalid images, excessive dimensions and invalid color
profiles are rejected. Format checks do not trust extensions or HTTP MIME types.

EXIF orientation is applied to the pixels (quarter-turns exchange width/height).
Transparency is retained; output is lossless PNG without resizing or additional
lossy encoding. ICC-tagged images are converted to sRGB before profile removal;
essential PNG gamma/chromaticity/sRGB hints are retained. Author, text, EXIF and
other unnecessary metadata are omitted. Unsupported multichannel 16-bit PNG is
rejected instead of silently reducing precision; ordinary 16-bit grayscale is
preserved, except combinations requiring unsupported color/transparency
conversion. Some exotic ICC/mode combinations also fail closed.

Typical error categories are `unsafe_url`, `unsafe_dns`, `unsafe_peer`, `dns`,
`tls`, `network`, `redirect`, `http_status`, `invalid_response`,
`content_encoding`, `truncated_download`, `download_size`, `invalid_image`,
`animated`, `dimensions`, `unsupported_color_depth`, `color_profile`,
`output_size`, `resource_limit`, `deadline`, `worker_failure`, `temporary_storage`,
`unsafe_temporary_directory`, and `busy`. A worker terminated by the OS can only
be reported generically as `worker_failure`. Callers must handle categories as
failures, without depending on diagnostic fields being present.

### Verification and remaining boundaries

Run `api.test_stepik_downloader` plus the existing media, provenance, import,
link, lesson and number-task suites with a disposable test database. Tests use
synthetic images and mocked transport; no private Stepik asset is downloaded.
They cover public address validation, mixed DNS answers, numeric-address pinning,
default TLS verification/SNI, bad certificates, peer mismatch, redirects,
stream limits, fidelity, metadata, decoder limits, cleanup, and deadline-driven
termination during DNS, transfer and processing. The real worker PID must match
the supervised PID, including on Windows (where the venv launcher is bypassed).

Final local verification on 6 December 2026:

- Focused downloader suite: 25 passed, one Linux-only test skipped, zero
  failures/errors (30.792 seconds).
- Final downloader + media/provenance/import/link/lesson/number regressions:
  101 passed, eleven skipped, zero failures/errors (55.555 seconds). Skips are
  the Linux-only test and ten opt-in browser tests.
- `makemigrations --check --dry-run` against a disposable database directory:
  no changes detected. Whitespace checks cover tracked and new files.
- The active development database SHA-256 remains
  `160270247b907bb8db82f817a4e795e0f140afbcabbaec34ca8242087ef2949e`.

An earlier combined run was not green: it had one worker startup failure while
the interpreter launch arguments were being changed and one Chrome navigation
timeout. The final focused/regression runs above verify the completed worker
change. Nine of the ten Chrome tests passed in that earlier run; the timeout was
in `test_dropdown_and_sampled_quiz_author_and_student` at the initial editor
navigation (`Page.goto`, 30 seconds).
The isolated retry of that Chrome test passed in 55.705 seconds with no test or
application changes. Thus all ten Chrome scenarios have passing results, though
the combined run itself remains recorded as failed rather than being described
as a clean browser-suite run.

Linux resource-limit assertions and an actual over-limit allocation test are
included but require Linux. This Windows workstation has neither installed WSL
nor a Docker CLI, so Linux enforcement remains unverified. Windows does not
enforce the 256 MiB memory ceiling. OS scheduling and process reaping can delay
the context's return beyond the processing deadline; this is not a hard real-time
API. Abrupt termination of the parent/host may leave private temporary files;
automatic orphan scanning is deliberately outside this stage.

Lossless PNG conversion can expand photographic JPEG/WebP beyond 5 MiB even
when the source fits the input limit; these images fail with `output_size`.
SHA-256 describes normalized bytes, not perceptual identity. No deduplication
store, live-CDN compatibility assertion or automatic retry is introduced.

Synthetic measurements on this Windows workstation (three runs per case,
6 December 2026) used real supervised interpreters with fetch replaced by a
local fixture copy. Peak working set was sampled through Windows
`GetProcessMemoryInfo`; this is physical working set, not Linux virtual-address
space. Source fixtures were generated outside the measured worker. The browser
regression suite was running concurrently, so timings include workstation load
and are not production estimates.

| Synthetic input | Maximum sampled worker MiB | Successful context-entry wall seconds | Result |
|---|---:|---:|---|
| Solid RGB PNG, 1600x1200 | 38.29 | 1.610–9.015 | 8,490-byte PNG |
| Seeded noise JPEG, 800x600 | 27.46 | 2.641–6.688 | 289,913-byte source to 1,440,484-byte PNG |
| Transparent WebP, 1600x1200 | 55.10 | 2.188–5.406 | 10,407-byte PNG |
| Solid RGB PNG, 4000x2000 (8M pixels) | 84.96 | 1.906–2.359 | 28,209-byte PNG |
| Seeded noise JPEG, 4000x2000 | 84.93 | — | One `output_size`; two `deadline` failures |

For the last row, the source was 4,808,780 bytes. The size rejection returned in
6.344 seconds; timeout calls returned in 16.594 and 21.015 seconds including
supervision/cleanup under load. All temporary directories were removed. These
measurements reinforce the need to validate Linux memory and timeout behavior
before integration. Ordinary 15-second supervision is not a guarantee that a
heavily loaded host will return control to its caller at exactly 15 seconds.

Before import integration, verify the limits in an isolated Linux environment
matching production and approve permanent storage/access control. Existing
`/media/` is publicly retrievable; this downloader must not be wired to it as an
implicit policy decision. Subsequent integration should retain partial-import
behavior and use the persisted provenance without overwriting author edits.

## Stage D: private image storage

```python
from api.stepik_media.downloader import download_image
from api.stepik_media.storage import ImageStorageError, store_image

with download_image(source_url) as result:
    if "error" not in result:
        key = store_image(course.pk, result)
```

`store_image()` accepts a local course UUID or its canonical string and the
successful Stage C result while its context is open. The returned internal key
is `courses/<course UUID>/<sha256>.png` relative to `STEPIK_IMAGE_ROOT`.
It is a filesystem key. Keep it server-side and pass only downloader results to
the store. The caller is responsible for course authorization. Failures raise
`ImageStorageError` with one of `invalid_course`, `invalid_result`,
`unsafe_path`, `integrity`, or `storage_io`.

The store verifies the byte count and SHA-256 while copying to a private staging
file. It flushes the contents before atomically adding the final name via a
hard link on the same filesystem. Concurrent duplicates succeed only if the
existing destination has the expected bytes. A conflicting file is left in
place for investigation. Identical bytes in separate courses have separate
files. The API never changes a published file. It rejects links at storage
directory entries and the destination, and checks for overlap with media and
static roots. On POSIX, storage directories are owner-only and files are mode
0600. On Windows, use a private parent directory with ACLs restricted to the
application account and trusted operators. Storage directories and their
parents must be controlled by trusted operators and the application.

The default root is `DB_DIR / "stepik-images"`, which resolves to
`/app/db/stepik-images` in Compose. This reuses the existing `db-data` volume
mounted by web and keeps private bytes outside `/app/media` and static roots.
There is no new volume, route, configuration variable, or database migration.
Keep the Compose `DB_DIR=/app/db` default and use a local filesystem that
supports hard links. Deploy the updated backup and restore scripts together
before enabling any storage caller. They archive published keys separately in
`stepik-images.tar.gz`. Docker backup and restore verification in an isolated
environment is mandatory before deploying Stage D. Follow the procedure in
[Backups](BACKUP.md).

An interruption can strand a private staging file, and an I/O error after the
atomic publish can leave a complete file in place. Retrying the same validated
image can reuse that complete file. Stage D has no disk quota or automatic
cleanup beyond removing each attempt's staging file. Serving, HTML rewriting,
import integration and historical backfill are outside this stage.

## Stage E1: authenticated image delivery

Use `/api/blocks/<block UUID>/stepik-images/<sha256>.png` as the root-relative
`img[src]` in the block's current HTML. Django uses the existing bearer JWT and
block read rules. The owning author and enrolled learners can read their lesson
content, including courses whose authors enrolled learners before publication.
The public lesson preview grants no image access. The endpoint checks for the
exact reference in the permitted block HTML and derives the storage course
from that block. It sends the stored PNG with `Cache-Control: private, no-store`,
`Vary: Authorization` and `nosniff`.

The React lesson viewer fetches these URLs using the existing Axios client,
including its JWT refresh flow, and displays the responses with temporary
browser blob URLs. A plain image request has no bearer header. Stage E2 writes
the stable URLs during imports. Stage E3.1 extends delivery to the author editor
and to options from a learner's issued sample.

Stage E3.2 adds private PNGs to offline course exports. Edit history, saved quiz
attempts and message snapshots can outlive a block or its image reference. The
endpoint returns 404 when the current reference is gone. Snapshot-aware access
and asset retention need their own integration.

## Stage E2: localization during confirmation

Confirmed `.step` file imports, individual link imports and whole-lesson link
imports attempt to copy supported `img[src]` images. The downloader still
admits only approved HTTPS references on `ucarecdn.stepik.net`. The importer
replaces only the `src` value of an image that was stored successfully. Other
markup, exercise data and source provenance stay intact. Stage E3.1 also
localizes sampled quiz options. Previews fetch no images.

Each confirmation shares a 60-second deadline, 32 distinct downloadable URLs
and 20 MiB of image response data across its accepted blocks. Duplicate URLs
share one attempt, including failed attempts. Downloads are sequential and
use a nonblocking OS lock at `STEPIK_IMAGE_ROOT/.localize.lock`. Web processes
must share that private filesystem and honor its locks. A busy server imports
the reviewed content with its external references intact. Worker deadlines and
body-read budgets are capped by the remaining operation allowance. An
interrupted transfer with unknown byte usage is charged its full allowance.
Worker cleanup and synchronous disk operations can extend wall-clock response
time beyond the deadline.

Failed or skipped copies retain the original reference. Import responses report
concise warnings without the source URLs. A completed whole-lesson receipt
replays its warnings without fetching again. Network and storage operations
finish before the database write transaction. Confirmation rechecks author
access and draft state under the existing locks and saves the reviewed blocks,
provenance and creation history together. A canceled or rolled-back save may
leave unreferenced private files for future cleanup.

## Stage E3.1: rendering and block compatibility

The author editor fetches private PNGs through the existing JWT client. TipTap
keeps the canonical URL in its document and uses the blob only in the rendered
node. Quiz options keep their editable text fields and show image previews.
The formatted fill preview also uses authenticated rendering.

Sampled quiz options are localized at confirmation. To render them, the learner
viewer sends its existing signed sample ticket in `X-Quiz-Sample`. The endpoint
accepts only images from that learner's current draw. For restored work, it
also accepts images still referenced by the block and present in the learner's
server-verified recorded draw. The server records the proof with new sampled
submissions and omits it from the progress response. The endpoint returns image
bytes and exposes neither pool indices nor answer keys. Public assets and
normal external links continue to render through their existing paths.

Duplicating a block rebinds its own private image URLs to the new block ID and
reuses the same course files. The duplicate stays usable after the source
block is edited or deleted. A same-course move keeps the block ID and storage
scope. Cross-course block and lesson updates reject private-image content.
Existing links to other blocks and older copies are outside this rebinding.

Public previews show a text placeholder for private images. Edit history and
question/message views load currently authorized images and use an unavailable
label when delivery is denied. Deleted or removed references and sampled
options in message snapshots without a verifiable draw can show that label.
Before deployment, confirm whether public previews should keep the placeholder
and whether history and messages should keep current-access-only rendering. A
public image or durable snapshot policy requires a separate authorized asset
workflow.

## Stage E3.2: offline course exports

MHTML embeds localized Stepik PNGs as MIME parts referenced by the archived
lesson HTML. STEP ZIP packages them under `assets/<sha256>.png`. Its unchanged
schema maps each original image URL to the packaged path in `course.json`.
The same mapping is used by the administrative folder export. Within each
artifact, identical PNGs share a single file or MIME part.

The exporter resolves only block-specific references present in the selected
learner or author snapshot. It reads and verifies the PNG in that course's
private storage. It uses no image HTTP requests or authentication credentials.
Private images count toward the existing dashboard asset and output limits.
MHTML shows a labeled placeholder for missing or invalid images. STEP records
an explicit null in the asset map. Administrative exports containing private
images require an output directory outside the public media and static roots.

Accept these temporary limitations before deployment:

- Public previews use placeholders for private imagery. Public display of an
  image would require a separately approved public asset.
- History, recorded answers and messages rely on current references and access.
  Removed or deleted references and unverifiable sampled options can show an
  unavailable label. Older copies that still point to the original block may
  also have unavailable images in exports.
- Cross-course moves of blocks or lessons with private image references are
  rejected. Same-course moves preserve the references.

Historical retention, garbage collection and backfill remain separate work.
