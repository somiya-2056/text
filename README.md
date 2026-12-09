# Talk to your Database (Text-to-SQL)

Ask questions in plain English and get SQL + results. Built with **Streamlit, Gemini and SQLite**.
It works across **multiple tables** (JOINs, subqueries) and can also change the database
(INSERT / UPDATE / DELETE / CREATE / ALTER / DROP) behind several safety layers.


## Features
- English → SQL with Gemini; the schema (CREATE statements + sample rows) is read from the database automatically
- Multi-table support, including foreign keys
- Result tables and bar charts, generated-SQL view, query history
- **Write mode** (off by default, optional password) with:
  - dry run inside a transaction that is rolled back, so you see how many rows would change
  - three risk levels: read / normal / destructive (DROP, ALTER, UPDATE or DELETE without WHERE need you to type the table name)
  - automatic backup before every write, and one-click **Undo last write**
- Automatic retry: if the generated SQL fails, the error is sent back to Gemini once to fix it
- **Clarifying questions**: for vague requests ("Who is the best student?") or data that does not exist ("students from Chennai"), Gemini asks instead of guessing, and offers clickable options. Can be switched off in the sidebar

## Project structure
| File | Purpose |
|---|---|
| `app.py` | Streamlit UI only |
| `core.py` | All logic: schema, Gemini call + retry, safety checks, execution, backup (no Streamlit, so it can be tested) |
| `evaluate.py` | Measures accuracy on `test_questions.csv` |
| `seed_eval_db.py` | Creates `eval.db` (student, course, enrollment) for evaluation |
| `sql.py` | Creates the simple demo `student.db` |

## Run it
```bash
pip install -r requirements.txt
python sql.py                      # creates student.db
echo GEMINI_API_KEY=your_key > .env
streamlit run app.py
```
Optional `.env` values: `WRITE_PASSWORD=...`, `GEMINI_MODEL=...`.

## Evaluation
Accuracy is measured by comparing **query results**, not SQL text (the same answer can be written many ways).
```bash
python seed_eval_db.py
python evaluate.py                       # baseline, with one retry
python evaluate.py --no-retry            # baseline without retry
python evaluate.py --mode clarify        # with the clarification engine
python evaluate.py --delay 10            # if you see 429 rate-limit errors
```
The test set has 31 clear questions (easy / medium / hard, including JOINs and subqueries) and 11 ambiguous or
unanswerable ones. Questions that hit an API error (like a 429 rate limit) are not counted as wrong.

**Clear questions.** *Strict* = rows must match exactly. *Relaxed* = extra columns allowed (`SELECT *` instead of `SELECT NAME`).
*Over-asked* = the pipeline asked a clarifying question although the request was clear.

| Setup | Strict | Relaxed | Over-asked |
|---|---|---|---|
| Baseline, no retry | 27/31 = 87% | 31/31 = 100% | - |
| Baseline, with retry | 27/31 = 87% | 31/31 = 100% | - |
| With clarification | 26/30 = 87% | 30/30 = 100% | 0/30 |

**Ambiguous questions.** The right behaviour is to ask, not to guess.

| Setup | Asked a clarifying question |
|---|---|
| Baseline | 0/11 (it has no way to ask, so it always guesses) |
| With clarification | 10/10 asked, 0 guessed |

In the clarification run, 2 questions got a Gemini `503 UNAVAILABLE` (server busy) error. They are not counted as wrong,
so that run scored 30 of 31 clear and 10 of 11 ambiguous questions.

### What the results show
- **On clear questions Gemini made no real mistakes** (relaxed 100%), including JOINs, subqueries and "enrolled in both X and Y".
- **The clarification engine did not hurt clear questions** (0 over-asked, same strict/relaxed accuracy as the baseline).
- **It asked on every ambiguous question it was given.** It also noticed missing data on its own:
  "Show recent enrollments" (no date column), "students from Chennai" (no city column) and "attendance" (no such data).
  For "Delete the old records" it asked which records instead of producing a `DELETE`.

### Failures and problems I found
- **My first evaluation was wrong.** It reported 61% and 30% because Gemini rate-limit errors (429) were counted as wrong answers. Now API errors are reported separately (`API_ERROR`) and are not scored.
- **Extra columns.** For requests like "list all students in DEVOPS", Gemini often returns `SELECT *` or extra columns instead of only the names (4 to 6 of 31 questions per run). The rows are right, so I report strict and relaxed accuracy separately.
- **Not fully repeatable.** Even with temperature 0, the strict misses were on different questions in different runs (for example Q15 only in one run, Q13 and Q21 only in another). A small difference between two runs is noise.
- **Retry never mattered here.** Relaxed accuracy was 100% with and without retry, because no generated SQL failed to run. Retry helps when SQL errors, not when it runs and returns the wrong thing.

## Design decisions
- **SELECT runs on a read-only connection**, so even a query like `WITH ... DELETE` cannot write.
- **Dry run + rollback** shows the effect of a write before it happens. SQLite DDL is transactional, so this works for CREATE/DROP/ALTER too.
- **Regex checks are not a full SQL parser.** They are one layer, together with the read-only connection, confirmations and backups. `ATTACH`, `PRAGMA`, `VACUUM` and `sqlite_*` tables are blocked.
- **Backups use SQLite's backup API**, which is safe on a database that is in use.
- **Logic is separate from UI** so the same code is used by the app and by the evaluation.

## Limitations
- The test set is small (31 clear + 11 ambiguous questions) and Gemini already reaches 100% relaxed accuracy, so it can no longer separate better from worse setups. A harder test set (messier schemas, more tables) is needed.
- Which questions count as "ambiguous" is my own judgement (for example, "Show the popular courses" could also be answered with enrollment counts).
- Over-asking was measured only on clearly worded questions; borderline questions would test it better.
- Each setting was run once or twice, with one model, and results vary a little between runs.
- Clarification is prompt-based, so it can still guess or over-ask on other data.
- The evaluation covers read queries only, not INSERT / UPDATE / DELETE / DDL.
- Only SQLite. Do not deploy publicly with write mode on.