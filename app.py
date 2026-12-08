import glob
import os
import re
import shutil
import sqlite3
from datetime import datetime

import pandas as pd
import streamlit as st
import google.generativeai as genai
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------- config ----
DB_PATH = "student.db"
BACKUP_DIR = "backups"
LOG_FILE = "write_log.txt"
MAX_BACKUPS = 20
MAX_STATEMENTS = 10
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
WRITE_PASSWORD = os.getenv("WRITE_PASSWORD", "")  # optional: set in .env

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
    key = os.getenv("GEMINI_API_KEY")
    if key:
        return key
    try:  # Streamlit Cloud secrets
        return st.secrets["GEMINI_API_KEY"]
    except Exception:
        return None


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
Q: Create an enrollment table linking students and courses
A: CREATE TABLE enrollment (ENROLL_ID INTEGER PRIMARY KEY AUTOINCREMENT, STUDENT_ROWID INTEGER NOT NULL REFERENCES student(rowid), COURSE_ID INTEGER NOT NULL REFERENCES course(COURSE_ID) ON DELETE CASCADE);
Q: Add a student Riya in DEVOPS section B with 90 marks
A: INSERT INTO student (NAME, CLASS, SECTION, MARKS) VALUES ('Riya', 'DEVOPS', 'B', 90);
Q: Add a FEES column to student
A: ALTER TABLE student ADD COLUMN FEES INTEGER;
Q: Remove Garvik
A: DELETE FROM student WHERE NAME = 'Garvik' COLLATE NOCASE;
Q: Delete the course table
A: DROP TABLE course;
"""


@st.cache_resource
def get_model(api_key, name):
    genai.configure(api_key=api_key)
    return genai.GenerativeModel(name)


def get_gemini_response(question, schema, api_key):
    model = get_model(api_key, MODEL_NAME)
    prompt = f"{SYSTEM_PROMPT}\nSchema:\n{schema}\n\nRequest: {question}"
    return model.generate_content(prompt).text.strip()


def clean_sql(text):
    s = text.strip()
    s = re.sub(r"^```(?:sql)?\s*", "", s, flags=re.I)
    s = re.sub(r"\s*```$", "", s)
    return s.strip()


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


def list_backups():
    return sorted(glob.glob(os.path.join(BACKUP_DIR, "*.db")))


def apply_write(statements):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(BACKUP_DIR, f"backup_{stamp}.db")
    shutil.copy2(DB_PATH, backup_path)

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
    shutil.copy2(latest, DB_PATH)
    os.remove(latest)
    return os.path.basename(latest)


# ------------------------------------------------------------------- UI ----
# ---- UI ----
st.set_page_config(page_title="Talk to your Database", page_icon="🗃️", layout="wide")
st.title("🗃️ Talk to your Database")
st.caption("Ask in plain English, or say what you want to change. Multiple tables, JOINs and CREATE / ALTER / DROP all work.")

api_key = get_api_key()
if not api_key:
    st.error("GEMINI_API_KEY not found. Add `GEMINI_API_KEY=...` to your `.env` file.")
    st.stop()
if not os.path.exists(DB_PATH):
    sqlite3.connect(DB_PATH).close()  # empty database; you can create tables from the app

st.session_state.setdefault("history", [])
st.session_state.setdefault("pending_id", 0)

# ---- sidebar
with st.sidebar:
    st.header("⚙️ Settings")
    write_mode = st.toggle("Write mode (INSERT / UPDATE / DELETE / CREATE / DROP / ALTER)", value=False)
    can_write = write_mode
    if write_mode and WRITE_PASSWORD:
        pw = st.text_input("Write password", type="password")
        can_write = pw == WRITE_PASSWORD
        if pw and not can_write:
            st.error("Incorrect password")

    if can_write:
        st.info("A backup is created automatically before every write.")
        backups = list_backups()
        if backups:
            st.caption(f"Latest backup: `{os.path.basename(backups[-1])}`")
            if st.button("↩️ Undo last write"):
                name = restore_latest_backup()
                st.session_state.pop("pending_sql", None)
                st.success(f"Database restored from `{name}`.")

    with st.expander("Database schema", expanded=False):
        st.code(get_schema(), language="sql")

    st.subheader("🕑 History")
    if st.session_state.history:
        for item in reversed(st.session_state.history[-10:]):
            st.markdown(f"**{item['q']}**")
            st.code(item["sql"], language="sql")
    else:
        st.caption("Nothing asked yet.")

# ---- example questions
EXAMPLES = [
    "Who scored the highest marks?",
    "Create a course table with id, name and faculty",
    "Add a student Riya in DEVOPS section B with 90 marks",
    "Drop the course table",
]


def set_question(text):
    st.session_state["question"] = text


st.write("**Try these:**")
cols = st.columns(len(EXAMPLES))
for col, ex in zip(cols, EXAMPLES):
    col.button(ex, on_click=set_question, args=(ex,), use_container_width=True)

question = st.text_input("Type your question or request:", key="question")

if st.button("Ask", type="primary") and question.strip():
    try:
        with st.spinner("Gemini is generating SQL..."):
            sql = clean_sql(get_gemini_response(question, get_schema(), api_key))
        st.session_state.pending_sql = sql
        st.session_state.pending_id += 1
        st.session_state.history.append({"q": question, "sql": sql})
    except Exception as e:
        st.session_state.pop("pending_sql", None)
        st.error(f"Could not get a response from Gemini: {e}")

# ---- show / run the pending query
raw_sql = st.session_state.get("pending_sql")
if raw_sql:
    st.subheader("Generated SQL")
    st.code(raw_sql, language="sql")

    try:
        plan = check_sql(raw_sql)
    except ValueError as e:
        st.error(f"Blocked: {e}")
        plan = None

    if plan and plan["kind"] == "read":
        try:
            df = run_select(plan["statements"][0])
            st.subheader("Result")
            if df.empty:
                st.info("No rows found.")
            else:
                st.dataframe(df, use_container_width=True)
                if len(df.columns) == 2 and len(df) > 1 and pd.api.types.is_numeric_dtype(df.iloc[:, 1]):
                    st.bar_chart(df.set_index(df.columns[0]))
        except Exception as e:
            st.error(f"Error while running the query: {e}")

    elif plan and plan["kind"] == "write":
        if not can_write:
            st.warning("This query will change the database. Turn on **Write mode** in the sidebar.")
        else:
            # 1) dry run first (rolled back), so we know what WILL happen
            try:
                dry_counts, before, after = execute_script(plan["statements"], commit=False)
                dry_err = None
            except sqlite3.Error as e:
                dry_counts, before, after, dry_err = None, None, None, str(e)

            preview = st.container()

            # 2) confirmation controls
            typed_ok = True
            if plan["risk"] == "high":
                word = plan["confirm_word"]
                st.error(f"🔴 Destructive operation. Type `{word}` to continue.")
                typed = st.text_input("Confirm text", key=f"confirm_text_{st.session_state.pending_id}")
                typed_ok = typed.strip().lower() == word.lower()
            c1, c2, _ = st.columns([1, 1, 4])
            confirm = c1.button("✅ Confirm", type="primary", disabled=(dry_err is not None or not typed_ok))
            cancel = c2.button("❌ Cancel")

            if cancel:
                st.session_state.pop("pending_sql", None)
                st.rerun()
            elif confirm:
                try:
                    counts, backup = apply_write(plan["statements"])
                    st.success(f"Done! Backup: `{backup}` (you can undo it from the sidebar).")
                    st.session_state.pop("pending_sql", None)
                except sqlite3.Error as e:
                    st.error(f"The query failed, nothing was changed: {e}")
            else:
                with preview:
                    if dry_err:
                        st.error(f"This query will fail: {dry_err}")
                    else:
                        st.warning("Preview (nothing has been changed yet):")
                        for info, n in zip(plan["infos"], dry_counts):
                            label = f"**{info['op'].upper()}** `{info['target']}`"
                            if info["op"] in ("insert", "update", "delete"):
                                label += f" → {n} row(s) will be affected"
                            st.markdown(f"- {label}")
                        created = sorted(set(after) - set(before))
                        removed = sorted(set(before) - set(after))
                        if created:
                            st.markdown(f"- New tables/views: {', '.join(created)}")
                        if removed:
                            st.markdown(f"- Will be deleted: {', '.join(removed)}")

# ---- current data
with st.expander("📋 Current data (all tables)"):
    tables = list_tables()
    if not tables:
        st.caption("No tables yet.")
    for t in tables:
        st.markdown(f"**{t}**")
        st.dataframe(read_table(t), use_container_width=True)