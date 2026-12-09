# Talk to your Database (Text-to-SQL)

Ask questions in plain English and get SQL + results. Built with **Streamlit, Gemini and SQLite**.
It works across **multiple tables** (JOINs, subqueries) and can also change the database
(INSERT / UPDATE / DELETE / CREATE / ALTER / DROP) behind several safety layers.

<!-- Add a screenshot here: ![app screenshot](screenshot.png) -->

## Features
- English → SQL with Gemini; the schema (CREATE statements + sample rows) is read from the database automatically
- Multi-table support, including foreign keys
- Result tables and bar charts, generated-SQL view, query history
- **Write mode** (off by default, optional password) with:
  - dry run inside a transaction that is rolled back, so you see how many rows would change
  - three risk levels: read / normal / destructive (DROP, ALTER, UPDATE or DELETE without WHERE need you to type the table name)
  - automatic backup before every write, and one-click **Undo last write**
- Automatic retry: if the generated SQL fails, the error is sent back to Gemini once to fix it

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
python evaluate.py                 # with one retry
python evaluate.py --no-retry      # baseline
python evaluate.py --delay 10      # if you see 429 rate-limit errors
```
Questions with an empty `expected_sql` are ambiguous (e.g. "Who is the best student?") and are not scored.

### Results
Two scores: **strict** = rows must match exactly; **relaxed** = extra columns allowed (e.g. `SELECT *` instead of `SELECT NAME`).
Questions that hit an API error (like a 429 rate limit) are not counted as wrong.

| Setup | Strict | Relaxed |
|---|---|---|
| No retry | _ % | _ % |
| With retry | _ % | _ % |

### Failures I found
_Write 3-4 real examples here: the question, the wrong SQL, and why it was wrong._

## Design decisions
- **SELECT runs on a read-only connection**, so even a query like `WITH ... DELETE` cannot write.
- **Dry run + rollback** shows the effect of a write before it happens. SQLite DDL is transactional, so this works for CREATE/DROP/ALTER too.
- **Regex checks are not a full SQL parser.** They are one layer, together with the read-only connection, confirmations and backups. `ATTACH`, `PRAGMA`, `VACUUM` and `sqlite_*` tables are blocked.
- **Backups use SQLite's backup API**, which is safe on a database that is in use.
- **Logic is separate from UI** so the same code is used by the app and by the evaluation.

## Limitations
- Ambiguous questions are guessed, not clarified (planned: clarification step).
- Only SQLite. Do not deploy publicly with write mode on.