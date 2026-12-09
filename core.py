"""Core logic for the text-to-SQL app. No Streamlit in here, so evaluate.py can import it."""
import functools
import glob
import json
import os
import re
import sqlite3
import time
from datetime import datetime

import pandas as pd
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

# ---------------------------------------------------------------- config ----
DB_PATH = os.getenv("DB_PATH", "student.db")
BACKUP_DIR = "backups"
LOG_FILE = "write_log.txt"
MAX_BACKUPS = 20
MAX_STATEMENTS = 10
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

# These can touch files/engine internals outside normal table work, so stay blocked.
BLOCKED = r"\b(attach|detach|pragma|vacuum|load_extension)\b"
NAME = r'[`"\[]?(\w+)[`"\]]?'
TARGET_PATTERNS = {
    "insert": r"insert\s+(?:or\s+\w+\s+)?into\s+" + NAME,
    "update": r"update\s+(?:or\s+\w+\s+)?" + NAME,
    "delete": r"delete\s+from\s+" + NAME,
    "create": r"create\s+(?:temp(?:orary)?\s+)?(?:unique\s+)?(?:table|index|view)\s+(?:if\s+not\s+exists\s+)?" + NAME,
    "drop": r"drop\s+(?:table|index|view)\s+(?:if\s+exists\s+)?" + NAME,
    "alter": r"alter\s+table\s+" + NAME,
}


def get_api_key():
    return os.getenv("GEMINI_API_KEY")


# ------------------------------------------------------------- database ----
def connect_ro():
    return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)


def list_tables():
    conn = connect_ro()
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    conn.close()
    return [r[0] for r in rows]


def get_schema():
    """Full CREATE statements (keys, foreign keys included) + 3 sample rows per table."""
    conn = connect_ro()
    objs = conn.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    parts = []
    for typ, name, sql in objs:
        text = f"{sql};"
        if typ == "table":
            samples = conn.execute(f'SELECT * FROM "{name}" LIMIT 3').fetchall()
            text += f"\n-- sample rows: {samples}"
        parts.append(text)
    conn.close()
    return "\n\n".join(parts) if parts else "(no tables in the database yet)"


def read_table(table):
    conn = connect_ro()
    df = pd.read_sql_query(f'SELECT * FROM "{table}" LIMIT 200', conn)
    conn.close()
    return df


# ------------------------------------------------------------------ LLM ----
SYSTEM_PROMPT = """You convert English requests into SQLite SQL.

Rules:
- Output ONLY SQL. No explanation, no markdown fences, no word "sql".
- SQLite dialect. Use only the tables and columns in the schema below (unless asked to create new ones).
- Allowed: SELECT (with JOINs, GROUP BY, subqueries, WITH), INSERT, UPDATE, DELETE,
  CREATE TABLE / INDEX / VIEW, DROP TABLE / INDEX / VIEW, ALTER TABLE.
- Never use ATTACH, DETACH, PRAGMA, VACUUM.
- A SELECT must be a single statement. Write requests may use several statements separated by semicolons.
- UPDATE and DELETE need a WHERE clause unless the user clearly asks for ALL rows.
- ALTER TABLE in SQLite only supports: RENAME TO, RENAME COLUMN, ADD COLUMN, DROP COLUMN.
- When creating related tables, add PRIMARY KEY and FOREIGN KEY ... REFERENCES constraints.
- Compare text case-insensitively: WHERE NAME = 'swara' COLLATE NOCASE.
- Use the real values you see in the sample rows.

Examples:
Q: Who scored the highest marks?
A: SELECT NAME, MARKS FROM student ORDER BY MARKS DESC LIMIT 1;
Q: Create a course table with id, name and faculty
A: CREATE TABLE course (COURSE_ID INTEGER PRIMARY KEY AUTOINCREMENT, COURSE_NAME TEXT NOT NULL, FACULTY TEXT);
Q: Add a student Riya in DEVOPS section B with 90 marks
A: INSERT INTO student (NAME, CLASS, SECTION, MARKS) VALUES ('Riya', 'DEVOPS', 'B', 90);
Q: Add a FEES column to student
A: ALTER TABLE student ADD COLUMN FEES INTEGER;
Q: Remove Garvik
A: DELETE FROM student WHERE NAME = 'Garvik' COLLATE NOCASE;
Q: Delete the course table
A: DROP TABLE course;
"""


@functools.lru_cache(maxsize=1)
def _client(api_key):
    return genai.Client(api_key=api_key)


class RateLimitError(Exception):
    """Gemini stayed busy (429 rate limit or 503 high demand) even after waiting."""


def ask_gemini(prompt, api_key, waits=(20, 40, 60), system=None, json_mode=False):
    """One call to Gemini. temperature=0 so results are repeatable (important for evaluation).
    On a 429 (rate limit) or 503 (server busy) it waits and tries again, up to len(waits) times."""
    for attempt in range(len(waits) + 1):
        try:
            resp = _client(api_key).models.generate_content(
                model=MODEL_NAME,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system or SYSTEM_PROMPT,
                    temperature=0,
                    response_mime_type="application/json" if json_mode else None,
                ),
            )
            return (resp.text or "").strip()
        except Exception as e:
            limited = any(t in str(e) for t in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE"))
            if not limited:
                raise
            if attempt == len(waits):
                raise RateLimitError(str(e)[:200]) from e
            print(f"Gemini is busy or rate limited. Waiting {waits[attempt]}s...", flush=True)
            time.sleep(waits[attempt])


def clean_sql(text):
    s = text.strip()
    s = re.sub(r"^```(?:sql)?\s*", "", s, flags=re.I)
    s = re.sub(r"\s*```$", "", s)
    return s.strip()


def build_prompt(question, schema):
    return f"Schema:\n{schema}\n\nRequest: {question}"


def generate_sql(question, api_key, retries=1):
    """Ask Gemini for SQL. If the SQL is blocked or fails when tested, send the error back
    to Gemini and let it fix the query (up to `retries` times)."""
    schema = get_schema()
    prompt = build_prompt(question, schema)
    sql = clean_sql(ask_gemini(prompt, api_key))
    for attempt in range(retries + 1):
        try:
            try_sql(sql)
            return sql
        except (ValueError, sqlite3.Error, pd.errors.DatabaseError) as e:
            if attempt == retries:
                return sql  # give up; the caller shows the error
            fix = (
                f"{prompt}\n\nYour previous SQL:\n{sql}\n\n"
                f"It failed with this error: {e}\n"
                "Return a corrected SQL statement only."
            )
            sql = clean_sql(ask_gemini(fix, api_key))
    return sql


# ------------------------------------------------------ clarification ----
CLARIFY_RULES = """
Respond with ONE JSON object and nothing else (this replaces the "Output ONLY SQL" rule above):
  {"action": "sql", "sql": "<the SQL>"}
or
  {"action": "clarify", "message": "<one short question for the user>", "options": ["<option 1>", "<option 2>"]}

Use "clarify" ONLY when the request cannot become one reasonable query without guessing:
- a word such as best, top, good, popular, recent, hardest or performing has no single obvious
  meaning in this schema (for example "best" could mean highest marks or best grades), or
- the request needs data that is NOT in the schema (for example city, attendance, dates), or
- a destructive change is requested without saying which rows ("delete the old records").
For a request that needs missing data, put what IS available in "options" or say it cannot be answered.
Do NOT clarify when the question names its own criterion, when a sensible default exists,
or when only the choice of columns to show is open. If the request is clear, return the SQL.
"""
SYSTEM_PROMPT_CLARIFY = SYSTEM_PROMPT + CLARIFY_RULES


def _parse_action(text):
    """Parse Gemini's JSON answer. If it is not valid JSON, treat the text as plain SQL."""
    try:
        data = json.loads(text)
        if isinstance(data, dict) and data.get("action") in ("sql", "clarify"):
            return data
    except (json.JSONDecodeError, TypeError):
        pass
    return {"action": "sql", "sql": text}


def generate_or_clarify(question, api_key, retries=1):
    """Like generate_sql, but Gemini may ask a clarifying question instead of guessing.
    Returns {"action": "sql", "sql": ...} or {"action": "clarify", "message": ..., "options": [...]}."""
    schema = get_schema()
    prompt = build_prompt(question, schema)
    data = _parse_action(ask_gemini(prompt, api_key, system=SYSTEM_PROMPT_CLARIFY, json_mode=True))
    if data["action"] == "clarify":
        return {
            "action": "clarify",
            "message": str(data.get("message") or "Could you be more specific?"),
            "options": [str(o) for o in (data.get("options") or [])][:4],
        }
    sql = clean_sql(str(data.get("sql", "")))
    for attempt in range(retries + 1):
        try:
            try_sql(sql)
            return {"action": "sql", "sql": sql}
        except (ValueError, sqlite3.Error, pd.errors.DatabaseError) as e:
            if attempt == retries:
                return {"action": "sql", "sql": sql}  # give up; the caller shows the error
            fix = (
                f"{prompt}\n\nYour previous SQL:\n{sql}\n\nIt failed with this error: {e}\n"
                'Return {"action": "sql", "sql": "<corrected SQL>"}.'
            )
            fixed = _parse_action(ask_gemini(fix, api_key, system=SYSTEM_PROMPT_CLARIFY, json_mode=True))
            sql = clean_sql(str(fixed.get("sql", "")))
    return {"action": "sql", "sql": sql}


# --------------------------------------------------------------- safety ----
def split_statements(sql):
    """Split on ';' but not inside quotes."""
    stmts, buf, quote = [], [], None
    for ch in sql:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == ";":
            s = "".join(buf).strip()
            if s:
                stmts.append(s)
            buf = []
        else:
            buf.append(ch)
    s = "".join(buf).strip()
    if s:
        stmts.append(s)
    return stmts


def strip_literals(s):
    return re.sub(r"'(?:[^']|'')*'", "''", s)


def target_of(bare, op):
    m = re.match(TARGET_PATTERNS[op], bare, re.I)
    return m.group(1) if m else None


def check_statement(s):
    bare = strip_literals(s)
    if "--" in bare or "/*" in bare:
        raise ValueError("SQL comments are not allowed.")
    m = re.search(BLOCKED, bare, re.I)
    if m:
        raise ValueError(f"`{m.group(1).upper()}` is blocked for safety.")

    first = bare.split()[0].lower()
    if first in ("select", "with"):
        return {"op": "select", "risk": "read", "target": None}

    if re.search(r"\bsqlite_\w+", bare, re.I):
        raise ValueError("SQLite's internal tables (sqlite_*) cannot be modified.")

    if first in ("insert", "update", "delete"):
        has_where = re.search(r"\bwhere\b", bare, re.I) is not None
        risk = "high" if (first in ("update", "delete") and not has_where) else "normal"
        return {"op": first, "risk": risk, "target": target_of(bare, first)}
    if first == "create":
        if not re.match(r"create\s+(?:temp(?:orary)?\s+)?(?:unique\s+)?(?:table|index|view)\b", bare, re.I):
            raise ValueError("Only CREATE TABLE / INDEX / VIEW is allowed.")
        return {"op": "create", "risk": "normal", "target": target_of(bare, "create")}
    if first == "drop":
        if not re.match(r"drop\s+(?:table|index|view)\b", bare, re.I):
            raise ValueError("Only DROP TABLE / INDEX / VIEW is allowed.")
        return {"op": "drop", "risk": "high", "target": target_of(bare, "drop")}
    if first == "alter":
        if not re.match(r"alter\s+table\b", bare, re.I):
            raise ValueError("Only ALTER TABLE is allowed.")
        return {"op": "alter", "risk": "high", "target": target_of(bare, "alter")}
    raise ValueError(f"{first.upper()} is not allowed.")


def check_sql(sql):
    """Validate generated SQL. Returns a plan dict or raises ValueError."""
    stmts = split_statements(sql)
    if not stmts:
        raise ValueError("The query is empty.")
    if len(stmts) > MAX_STATEMENTS:
        raise ValueError(f"At most {MAX_STATEMENTS} statements are allowed at a time.")
    infos = [check_statement(s) for s in stmts]

    if any(i["op"] == "select" for i in infos):
        if len(infos) > 1:
            raise ValueError("A SELECT cannot be combined with other statements.")
        return {"kind": "read", "statements": stmts, "infos": infos, "risk": "read", "confirm_word": None}

    highs = [i for i in infos if i["risk"] == "high"]
    names = {(i["target"] or "").lower() for i in highs}
    if highs and len(names) == 1 and highs[0]["target"]:
        confirm_word = highs[0]["target"]
    else:
        confirm_word = "CONFIRM"
    return {
        "kind": "write",
        "statements": stmts,
        "infos": infos,
        "risk": "high" if highs else "normal",
        "confirm_word": confirm_word,
    }


# ------------------------------------------------------------ execution ----
def run_select(sql):
    conn = connect_ro()  # read-only: even a sneaky "WITH ... DELETE" can't write here
    try:
        return pd.read_sql_query(sql, conn)
    finally:
        conn.close()


def _table_names(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return sorted(r[0] for r in rows)


def execute_script(statements, commit):
    """Run all statements in ONE transaction. commit=False => dry run (rolled back)."""
    conn = sqlite3.connect(DB_PATH, isolation_level=None)  # manual transaction control
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        before = _table_names(conn)
        conn.execute("BEGIN")
        counts = [conn.execute(s).rowcount for s in statements]
        after = _table_names(conn)
        conn.execute("COMMIT" if commit else "ROLLBACK")
        return counts, before, after
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def try_sql(sql):
    """Validate AND try the SQL without changing anything. Raises if it would fail."""
    plan = check_sql(sql)
    if plan["kind"] == "read":
        run_select(plan["statements"][0])
    else:
        execute_script(plan["statements"], commit=False)  # rolled back
    return plan


# ---------------------------------------------------------------- backup ----
def list_backups():
    return sorted(glob.glob(os.path.join(BACKUP_DIR, "*.db")))


def _copy_db(src_path, dst_path):
    """Copy a SQLite database safely with SQLite's own backup API (safe even if it is in use)."""
    src = sqlite3.connect(src_path)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def apply_write(statements):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(BACKUP_DIR, f"backup_{stamp}.db")
    _copy_db(DB_PATH, backup_path)

    counts, before, after = execute_script(statements, commit=True)

    with open(LOG_FILE, "a", encoding="utf-8") as f:
        for s in statements:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} | {s}\n")
    for old in list_backups()[:-MAX_BACKUPS]:
        os.remove(old)
    return counts, backup_path


def restore_latest_backup():
    files = list_backups()
    if not files:
        return None
    latest = files[-1]
    _copy_db(latest, DB_PATH)
    os.remove(latest)
    return os.path.basename(latest)