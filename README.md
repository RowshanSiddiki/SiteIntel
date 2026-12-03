# SiteIntel — Authentication and Construction Reports

SiteIntel is a modular construction-intelligence web application built with
Flask, server-rendered HTML, CSS, JavaScript, Flask-SQLAlchemy, and MySQL. It
includes CSRF-protected account registration/login/logout, a protected
dashboard, and authenticated daily construction report uploads with local OCR.
The existing datasets remain available as source material and are not used by
the application.

## Requirements

- Python 3.10+
- MySQL 8.x (or a compatible MySQL server)
- Tesseract OCR
- PDFium through the `pypdfium2` Python dependency for PDF reports
- MySQL credentials with permission to create `siteintel_db`, or a database
  administrator who can create it and grant the application user access

## Install

From the project root:

```sh
python3.13 -m venv .venv-py313
source .venv-py313/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
```

For this project, use `.venv-py313` when running the application or tests.
On macOS, install the local OCR executable separately:

```sh
brew install tesseract
```

The Python `pytesseract` package calls the Tesseract executable; it does not
download or install the OCR engine itself.

Edit `.env` locally. Set a random `SECRET_KEY` of at least 32 characters and
the `MYSQL_USER`, `MYSQL_PASSWORD`, `MYSQL_HOST`, and `MYSQL_PORT` for your
MySQL installation. Do not commit `.env`.

Example secret generation:

```sh
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

For local HTTP development, leave `SESSION_COOKIE_SECURE=false`. Set it to
`true` when the app is served over HTTPS.

## Initialize MySQL

The application database name is fixed as `siteintel_db`. Initialize the
database and `users` table without dropping existing data:

```sh
flask --app siteintel:create_app db-init
```

`db-init` connects to the MySQL server using the configured credentials,
executes `CREATE DATABASE IF NOT EXISTS siteintel_db`, then applies any
pending Alembic migrations. It does not delete or recreate the database. The
MySQL account needs database-creation privileges for this command.
Alternatively, an administrator can create the database and grant the
configured application user access before running the command.

To apply migrations to an existing database:

```sh
flask --app siteintel:create_app db upgrade
```

Migration history retains the original `ad5d0ec2fe8e` users-table revision.
The project foundation migration is a child revision that adds tables without
recreating or stamping over the existing users table.

Check connectivity:

```sh
flask --app siteintel:create_app db-check
```

## Start the application

From the repository root, with the virtual environment active and `.env`
configured:

```sh
flask --app siteintel:create_app run --host 127.0.0.1 --port 5001
```

Open <http://127.0.0.1:5001/>. The root redirects signed-out visitors to the
Register/Login page. The dashboard is at `/dashboard/` and requires an
authenticated session.

For development auto-reload:

```sh
flask --app siteintel:create_app run --debug --host 127.0.0.1 --port 5001
```

Do not use Flask's development server in production. Deploy behind a
production WSGI server and HTTPS, and set `SESSION_COOKIE_SECURE=true`.

## Authentication behavior

- Registration validates full name, email, password strength, and confirmation
  on both the client and server.
- Email is normalized to lowercase and unique in MySQL.
- Werkzeug scrypt password hashes are stored; raw passwords are never persisted.
- Login errors do not reveal whether an email address is registered.
- Flask-Login protects the dashboard and manages authenticated sessions.
- Flask-WTF CSRF protection applies to registration, login, and logout forms.
- Logout is a CSRF-protected POST request.

## Tests

Run the automated suite:

```sh
python -m unittest discover -s tests -v
```

Tests use an isolated in-memory SQLite database and cover authentication,
report API access controls, labeled-field extraction, and local Tesseract OCR.
They do not create or modify MySQL records.

## Daily construction report extraction

After login, create or open a project on the dashboard, then upload a
JPG/JPEG/PNG image or PDF in its workspace (maximum 10 MB, PDF maximum 20 pages).
An upload without a project through the existing API remains extraction only.
The browser previews the document and sends it to Flask with the CSRF token. The backend
verifies images, preserves the uploaded bytes and stores reports under the authenticated user's private
`instance/report_uploads/<user-id>/` directory with a random filename and
restrictive permissions. PDF pages are rendered locally with PDFium and passed
through the same local Tesseract OCR pipeline. It stores the extracted
text and labeled fields beside it. Project document previews require project access. The
current implementation does not provide report deletion or retention cleanup.

The extractor returns values written as `label: value` or `label=value`, and
also recognizes the 12 model inputs written as separator-less table rows
(for example `Rainfall 12 mm (forecast)` or `Weather risk Medium ...`). Numeric
rows need a recognized unit, which is converted to the model unit (cm/in to mm,
kg to tonnes, °F to °C, weeks to days); the matched line is kept as evidence.
Full OCR text is preserved for review. Printed text and clear tables work
best. Handwriting recognition is best-effort and depends on Tesseract. Reports
are stored per user; project members can review documents according to their access permissions.

API endpoints (all require an authenticated session and CSRF protection for
POST requests):

- `POST /api/reports/extract` — multipart upload (`image`, optional `project_id`);
  runs OCR, extracts labeled fields, and stores the report for its owner.
- `GET /api/reports/<report_id>` — retrieve the report data for its owner.

## ML predictions

The authenticated dashboard links to **ML Predictions** at `/dashboard/ml/`.
Choose a project to view the latest generated report alongside the prediction
forms, or select an older version. The forms prefill only verified structured
observations and allow editors to enter or correct values in the displayed
units. Missing and invalid fields are identified without supplying defaults;
each complete model runs independently. User-entered values are saved with the
report-specific prediction, not as verified report observations. Previously
automatic results based on unreviewed sources remain labelled. Only owners and
editors can run predictions, while viewers can see results. The existing direct
prediction API endpoints remain available.

The report viewer also lists model-related observations saved in the selected
report, with their original values, sources, dates, and review status. These
are reused from the existing OCR and review pipeline, which can use AI-powered
handwriting OCR when configured; viewing the list does not run a new AI analysis,
change form values, or run predictions. Check the recorded units and dates
before entering a value into a model form.

Each project has its own workspace with overview, reports, predictions, and
history. After uploading, select a report to review its
extracted fields, correct any mistakes, and confirm the information. The
original OCR text is retained; confirmed reviews and updated predictions are
stored as separate history entries. The current prediction is tracked separately
from its history so confirming unchanged inputs or reverting to an earlier
snapshot does not create duplicates. Project viewers may review reports but
only owners and editors may confirm changes. Existing records and expenses
remain in the database and project API.

Automatic mapping recognizes the model feature names and aliases such as
`Precipitation`, `Cement content`, and `Curing age` as labeled OCR fields,
ignoring spaces, underscores, hyphens, and letter case. Values for `cement`,
`slag`, and `water` must explicitly include `kg/m3` or `kg/m³`; `age` must
include days or weeks. Supported conversions also include kg to tonnes, cm or
inches to mm, and Fahrenheit to Celsius. For example:

```text
cement: 350 kg/m3
curing age (days): 28
rain_mm: 12 mm
Material Availability: Medium
```

The other numeric feature names imply their displayed units. Category values
must match the saved encoder categories. If no 30-day demand average is in the
current report, it is derived only when each of the preceding 30 calendar days
has an explicit, verified daily cement-consumption observation with a unit;
missing days are not assumed to be zero. Estimates, unrelated projects, and
unreviewed historical consumption are not used in that calculation. No external
weather source is configured, and no unrelated mix design or historical weather
is assumed to apply to the current pour. OCR can make mistakes, so review inputs
and model outputs before use.

Authenticated, CSRF-protected JSON endpoints:

- `POST /api/ml/cement-demand` — accepts `planned_pour_tonnes`,
  `site_rolling_mean_30`, `rain_mm`, and `avg_temp_c`; returns predicted
  consumption in tonnes.
- `POST /api/ml/concrete-strength` — accepts `cement`, `slag`, `water`, and
  `age`; returns predicted compressive strength in MPa.
- `POST /api/ml/delay-risk` — accepts `Material_Availability`,
  `Equipment_Availability`, `Weather_Risk`, and `Supplier_Delay`; returns
  class-1 probability, class, and a Yes/No label. The default classification
  threshold is `0.5`, configurable with the Flask `DELAY_RISK_THRESHOLD`
  setting. It is not an optimized threshold.

Model packages are loaded and cached by the centralized registry from the
root `pkl_files/` directory. The model pickle files are excluded from Git;
distribute them separately or through an appropriate model-artifact storage
mechanism so a fresh checkout can load the models.

The checked-in datasets remain available as source material. Prediction
responses are model outputs for the submitted values, not guarantees of
construction outcomes.

## Shared project data foundation

Projects are owned by a user. Owners have full project administration access;
invited project members have either `viewer` or `editor` access. Use
`get_accessible_project` from `siteintel.projects` to scope project retrieval
by the authenticated user's ID and requested permission; use
`get_owned_project` for owner-only administration. Project-owned
documents, construction records, expenses, and quotation items restrict
project deletion while data exists. Membership rows are removed with their
project.

The shared SQLAlchemy models are `Project`, `ProjectMember`, `Document`,
`ConstructionRecord`, `Expense`, and `QuotationItem`. Their schema is managed
through Flask-Migrate; run `flask db upgrade` after updating the application.
The prediction-history migration adds `document_predictions`, linked to the
existing project document and the user who created each prediction snapshot.
It preserves previous snapshots and enforces uniqueness for automatic runs.
Project-associated uploads create a `Document` row; existing unassociated
reports are not automatically attached to a project.

## Dashboard and project workspace

`/dashboard/` lists the user's projects (stats, search, status filter, sort)
and creates projects. Each project opens a workspace at
`/dashboard/projects/<id>/` with sections `ml-predictions`,
`document-assistant`, `expenses`, `ai-agent`, `communication`, `reports` and
`settings`. Access control is unchanged (inaccessible projects return 404).

Migration `6c1d4e7a9b20` adds `projects.location` and the `in_progress`
status. Apply it with `flask --app siteintel:create_app db upgrade` (back up
the database first).

The communication workspace is available at `#communication-module` in
`templates/project/communication.html`.

## Expenses & Bills (Phase 3)

The project workspace displays analytics derived from indexed project PDFs
and generated Daily Construction Reports. The existing document pipeline
extracts identifiable monetary figures into source-linked observations.
Editors must verify or ignore each figure without entering financial data;
review decisions can be revoked or revisited, and only confirmed figures
appear in calculations. Existing manual expenses are
preserved but excluded. Viewers cannot review figures.

The extractor is deliberately conservative: it requires explicit BDT, USD,
EUR, GBP or INR currency codes (or unambiguous ৳, ₹, € or £ symbols) and
recognizable cost, total, payment, budget or outstanding labels. Missing dates
and amounts are not guessed. Dates are taken from unambiguous ISO or
day-month-name document dates or the generated report date. OCR and
document formats vary, and extracted figures may be incomplete or incorrect.
Reviewers should check each source and ignore estimates or duplicate bills.
Quotation totals and payment schedules are not expenses. Verified invoice
totals and direct expenses count once; actual payments, delivery charges and
line items are displayed separately rather than added to invoice totals.
Unknown categories remain unclassified. Material components from quotations
are labeled as quoted, not actual spending.
Repeated processing of an unchanged document preserves review decisions;
changed figures require a new review. Repeated totals and delivery charges in
one document are deduplicated. Cross-document deduplication requires an
explicit matching document type, number and vendor; other possible duplicates
still require human review. Amounts in different currencies are never added
together.

The dashboard offers date, category and project filters, category and trend
charts, source links, and individual budgets when available. Figures without
dates do not appear in date-filtered views. AI insights require the existing
LLM settings to point to a numeric local loopback address (such as
`127.0.0.1`); proxies and redirects are disabled for these calls. No project
data is sent to a remote language model by this feature. Generated insights require review.
Use Document Assistant for PDFs and Report Builder for image-based source
reports; generated reports are indexed by the same RAG pipeline.

### Automatic daily reports

Report Builder accepts PDF, JPG and PNG files for a selected reporting date.
It stores the original files first, extracts them without requiring review, and
generates a report after all files for that date have processed successfully.
Failed files remain available for preview and retry. Duplicate file content
within the same project and date is reused. Adding new source documents or
explicitly generating a report creates a numbered version, even if the source
content is unchanged. Previous reports and PDFs remain available in Reports.
The Generate button guards against repeated clicks and rejects requests based on
an out-of-date version; refresh before retrying a conflicting request. Retry
processing does not create an identical version.

Extracted OCR values are unverified unless a human has reviewed the source.
Use Review beside an uploaded document on the Reports page to confirm or
correct its fields. Confirmation updates the current report as a new version,
so its structured observations and verification status reach ML predictions.
The prediction page identifies the report version and checked source documents.
Automatic predictions use that version's saved observation snapshot;
later reviews appear only in a newly generated report.
Documents with an explicit date different from the report date cannot supply
daily model inputs for that report. An older concrete mix design can supply
mix concentrations only when its reviewed observations identify it as an
approved specification and include explicit start and end dates covering the
report date. Historical report versions created after the selected report are
not used. A measured batch mass or volume is not itself a
concrete-mix concentration; a concentration can be calculated from a mass and
an explicit positive batch volume in the same source. Water volume is not
converted to mass without a stated density. Reviewed documents can be reopened for corrections. Multiline
rainfall observations retain qualifiers such as "after 3 PM" and are not
silently treated as daily rainfall totals.

Creating or updating a report automatically generates predictions from its saved
observations and eligible earlier report history. Each model runs independently;
missing or ambiguous evidence is available in the prediction explanation instead
of being guessed. Reuploaded copies of SiteIntel-generated PDFs are not treated
as independent sources of dated model inputs. A calculated
30-day demand average requires thirty verified daily consumption observations.
Existing manually entered project observations remain stored but are not used
to override a report snapshot.

The local OCR preprocessing supports dark-background documents. Existing
reports and saved OCR are not rewritten when extraction improves; newly
processed documents use the updated preprocessing. In Report Builder, choose
**Reprocess** beside an uploaded document to preview the newly extracted values
and text before confirming a save. Optionally generate a new report version
after saving. Existing reviewed observations remain unchanged and continue to
take precedence in reports; reprocessing does not verify new OCR. Existing
reports, predictions, and original files are retained. OCR can still contain
errors.
Analytics separates verified and unverified series. Only average temperature
and weather risk can be estimated, using respectively the mean and mode of at
least three earlier human-reviewed records from the same project. Estimates
are labeled separately and are excluded from factual charts and ML inputs.
Clearly identified invoice totals and daily-report expenses may appear in a
separate unverified series; confirmed finance figures remain separate.
Quotation totals and payment schedules are not treated as actual expenses.

Processing runs during the upload request; this deployment has no background
job queue. If processing is interrupted, use Retry processing to resume from
the saved originals. The versioning migration must be applied before using this
workflow.

Back up the database and run `flask --app siteintel:create_app db upgrade`.
Then run `flask --app siteintel:create_app finance-backfill` once to extract
reviewable figures from previously indexed documents. Newly processed or
reprocessed documents are handled automatically.

## Document Assistant (Phase 2)

Project-scoped document Q&A at `/dashboard/projects/<id>/document-assistant/`.
Users upload PDFs (agreement, quotation, specification, BOQ, other), which are
extracted per page (scanned pages fall back to the existing Tesseract OCR,
capped at `DOCUMENT_MAX_OCR_PAGES`), cleaned, chunked (about 1000 characters,
150 overlap, never crossing a page), embedded and stored in `document_chunks`.

- **Storage:** the existing `documents` table, with a `category` column that is
  NULL for Phase 1 daily reports. Report code only reads `category IS NULL`
  rows. Files live in `instance/project_documents/<project_id>/<uuid>.pdf`.
- **Retrieval:** local sparse hashed-term embeddings and BM25 ranking, with
  filename matching and limited construction-term query expansion. This is
  lexical retrieval rather than a semantic embedding model; it does not
  understand arbitrary synonyms. Only the requesting project's completed
  documents are searched. Existing indexes do not need to be rebuilt.
- **Answers:** if `LLM_MODEL` and `LLM_API_KEY` are set, any OpenAI-compatible
  chat endpoint (`LLM_BASE_URL`, default OpenAI) writes the answer from the
  retrieved passages. Citations come from the retrieved chunks, never the model
  text. Without an LLM, or if it fails, the top passages are shown with
  citations. Unsupported questions return the fixed "could not find sufficient
  information" message. In the Document Assistant, follow-up questions referring
  to the preceding topic reuse the last substantive question in the current
  page session; they still retrieve fresh project-scoped evidence.
- **Diagnostics:** debug logs record a question fingerprint, document and chunk
  counts, selected source names, pages and relevance scores, and rejection
  reasons. Raw questions and document passages are not logged. Debug logs can
  contain project document names and should be protected accordingly.
- **Settings (env):** `LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL`,
  `LLM_TIMEOUT_SECONDS`, `DOCUMENT_MAX_BYTES` (25 MB), `DOCUMENT_MAX_PAGES`
  (300), `DOCUMENT_MAX_OCR_PAGES` (20), `DOCUMENT_UPLOAD_ROOT`.
- **Shared retrieval interface** (`siteintel.documents.qa`; callers must
  authorise the project first): `search_project_documents(project_id, question)`,
  `answer_project_question(project_id, question)` and
  `get_document_sources(project_id, citations)`.
- **Migration:** `7d2e8f31b4c5` is additive (5 nullable `documents` columns and
  the `document_chunks` table). Back up, then run
  `flask --app siteintel:create_app db upgrade`.

Limitations: PDF only, processing runs inside the upload request, and the
"enough evidence" threshold is a heuristic.

## Project AI Agent (Phase 4)

The project-scoped AI Agent is available at
`/dashboard/projects/<id>/ai-agent/`. It uses the configured OpenAI-compatible
chat endpoint (including Groq) with structured function calls, and stores
conversations under both the authenticated user and project.

The read-only tools retrieve project overview facts, generated daily reports,
RAG-indexed document passages with source citations, current saved ML
predictions, expense and bill summaries, and daily-report progress comparisons.
The project-summary tool gathers these records for a grounded narrative. The
agent never runs or retrains ML models. It does not expose record creation,
editing, deletion, SQL, or shell tools, so it cannot change project data.

Agent answers render Markdown locally using Marked 18.4.0 and DOMPurify 3.5.0
in `static/vendor/`. Sanitization strips unsafe markup and images before
display; the bundled licenses are in the same directories. Source links remain
available alongside the project-data details.

The agent API is under `/api/projects/<id>/agent/`: `GET /conversations`,
`GET /conversations/<conversation_id>`, and `POST /chat`. It uses the existing
`LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL`, and `LLM_TIMEOUT_SECONDS` settings.
Migration `b7a1e2c9d410` adds the user- and project-scoped conversation table;
apply it with `flask --app siteintel:create_app db upgrade`.

## Email Assistant

Project owners and editors can manage contacts and save, edit, preview, and
delete unsent drafts. Project viewers can view contacts and drafts. Drafts retain
their recipient address even if the contact is removed. Users copy the subject
and message and send them manually from their own email application. There is no
email delivery or account-connection integration.

The generator, tone-based improver and project-update composer reuse the
configured `LLM_MODEL`, `LLM_API_KEY`, and `LLM_BASE_URL`. The generator also
uses project document retrieval. The configured provider receives the user's
request or pasted draft, project name and location where applicable, the selected
contact's name and role, and relevant document excerpts or recent report and
analytics data. Project-update evidence distinguishes verified and unverified
observations; missing data is not a basis for a factual claim.
Source links show material supplied to the model, not verified support for
every generated statement; users should check the draft and sources. When no
relevant sources are found, the composer warns the user and generates without
document evidence. The model may be unavailable or produce inaccurate text.
Generated text is not saved until the user saves it.

Migration `d4b6e812a730` adds `project_contacts` and `email_drafts`; back up
the database and run `flask --app siteintel:create_app db upgrade`. Drafts and
contacts are visible to project members. The AI Agent remains read-only.
