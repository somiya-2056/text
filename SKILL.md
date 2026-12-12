---
name: text-to-sql
description: Converts plain-English questions into validated SQLite queries and runs them on a local .db file. Retries automatically when a query fails. Use when the user asks to query a SQLite database in natural language.
---

# Text-to-SQL

## Requirements
- Python 3.10+
- Install dependencies: `pip install -r requirements.txt` (pydantic, google-generativeai)
- A Gemini API key set as `GEMINI_API_KEY`

## How to use
1. Ask the user for the path to their SQLite database.
2. Read the schema first: `python scripts/text_to_sql.py --db <path> --schema`
3. Run the question: `python scripts/text_to_sql.py --db <path> --question "<question>"`
4. The script generates the SQL, validates it with Pydantic, executes it, and retries up to 3 times on errors.
5. Show the user the generated SQL and the result rows.

## Safety
- Default mode is read-only (SELECT only).
- Never run INSERT, UPDATE, DELETE or DROP unless the user explicitly asks for write mode with `--write`.