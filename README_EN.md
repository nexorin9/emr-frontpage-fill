# Smart EMR Front-Page Auto-Fill

> A medical-record coder drags an inpatient record package into the window; within seconds the principal diagnosis, procedures and discharge status for the front page show up as candidates — each one carrying its source document, original sentence and line number. After the coder confirms every field, the form is submitted to the medical-record platform and the receipt returns the record number and version.

## What It Is & Who It Is For

`emr-frontpage-fill` pre-fills the **medical record front page** (the 40-plus-field summary form of an inpatient stay) for hospital medical-record coders, front-page quality-control staff, IT departments and insurance-office reviewers. The form normally takes 4–6 documents to settle field by field; this tool harvests structured export tables, discharge records and other documents in parallel and proposes candidate values with **jumpable evidence** (document + line number + character range). It produces **candidates and a fill-in form only** — no diagnostic or treatment advice, no automatic or proxy signing, and no model output enters the submitted payload before a human confirms it field by field. It runs as a resident desktop application (PySide6 window plus system tray) and also exposes a CLI operations channel for batch runs and troubleshooting.

## Core Capabilities

- **Reads one record package in a single pass** — structured export tables and discharge records are harvested in parallel, so several front-page fields yield candidates at once; dual-source fields are cross-checked (agreeing sources merge, conflicting ones are laid out side by side for a human).
- **Every candidate points back to the source** — document, line number and character range, with a hard check that the cited slice of the original text equals the quoted sentence; field → evidence → sentence is two steps away.
- **Evidence is re-validated against the current text** — when a package is re-delivered or the record is rewritten, the anchor is verified again on every replay, and a mismatch is stated explicitly instead of silently sliding the range to a "close enough" position.
- **"Not present" and "failed to retrieve" stay distinct** — a value genuinely absent from the source and a harvesting failure are different states; failures never masquerade as empty values and never mutate data silently.
- **Two code sets never mix** — when the package carries the insurance settlement list, its principal diagnosis is reference-only and never back-fills the front page; conflicting values are laid out side by side for a human to arbitrate, with the reason recorded in the per-field audit line.
- **The hardest field only gets candidates** — the model proposes a principal diagnosis with its rationale and citation (line number and character range), always flagged as an inference and registered in the pending-confirmation list; when the model is unreachable the tool returns source fragments and evidence positions only, and never selects, fills or submits.
- **Messy real-world data is accepted as-is** — GB18030 rare characters, multi-header sheets, merged cells, empty diagnosis fields, dirty rows and over-long values all read in; unreadable parts are recorded rather than guessed (a missing column voids that whole source and reports which columns were missing).

## Quick Start

Requires Python ≥ 3.10. The desktop form (PySide6) needs Windows 10/11 or a Linux desktop session; the CLI path also runs headless.

```bash
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
pip install -e .                     # put src/ on the path so the commands below run directly
cp .env.example .env                # copy the commented credential placeholders and fill in local values
```

Build the sample record package and verify the main path:

```bash
python3 scripts/build_demo_fixture.py                                  # generate a realistic sample package (GB18030 + multi-header)
python3 -m pytest tests/ -q                                            # run the test suite
python3 -m frontpage_fill.cli extract --case tests/fixtures/case_pack_demo --out out/   # package → candidates + trace
```

Launch the desktop application (import → confirm field by field → submit → receipt lands in the status bar):

```bash
python3 -m frontpage_fill
```

Configuration is environment-variable only — `.env.example` lists every credential slot (`CF_MODEL_*` for the model gateway, `CF_HIS_*` for the read-only HIS view, `CF_REPORT_*` for the report API, `CF_MPI_*` for front-page submission), and `python3 -m frontpage_fill.cli doctor` reports which are configured without printing any secret. Item-by-item notes, the full CLI reference and the error/degradation table are in the Chinese README.

## Repository Layout

| Path | Purpose |
|------|---------|
| `README.md` | Full product documentation (Chinese) |
| `requirements.txt`, `pyproject.toml` | Dependencies and packaging (src layout) |
| `.env.example` | Environment-variable placeholders — no real credentials |
| `theme.py`, `theme.qss`, `design-system/` | Design tokens and Qt styling (`python3 theme.py --check` self-check) |
| `src/frontpage_fill/` | Application code: data adapters, orchestration, extraction tools, guards, state, outbound submit, model gateway, UI |
| `scripts/` | Re-runnable scripts: sample package, gold-set regression, benchmark, end-to-end run, screenshot capture |
| `tests/` | Test suite plus `gold/` (human-labelled), `stress/` (generated) and `fixtures/` |
| `docs/` | Developer documentation: CLI reference, design tokens, architecture, output examples, integration specs, screenshots |
| `reports/`, `out/` | Run artifacts: gold-set confusion matrix, candidate CSV, extraction trace, receipts |

Full documentation: see README.md (Chinese).

---

## Follow Us

Scan the QR code to follow our official account for updates and community access:

![Follow Us](qrcode.jpg)