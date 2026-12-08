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
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
WRITE_PASSWORD = os.getenv("WRITE_PASSWORD", "")  # optional: set in .env

READ_OPS = ("select",)
WRITE_OPS = ("insert", "update", "delete")
BLOCKED_WORDS = r"\b(drop|alter|attach|detach|pragma|create|vacuum|truncate)\b"


def get_api_key():
    key = os.getenv("GEMINI_API_KEY")
    if key:
        return key
    try:  # Streamlit Cloud secrets
        return st.secrets["GEMINI_API_KEY"]
    except Exception:
        return None


# ------------------------------------------------------------- database ----
def list_tables(db):
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    conn.close()
    return [r[0] for r in rows]


def get_schema(db):
    """Read the schema + a few sample rows so the model sees real values."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    parts = []
    for t in list_tables(db):
        cols = conn.execute(f'PRAGMA table_info("{t}")').fetchall()
        col_text = ", ".join(f"{c[1]} {c[2]}" for c in cols)
        samples = conn.execute(f'SELECT * FROM "{t}" LIMIT 3').fetchall()
        parts.append(f"Table: {t}\nColumns: {col_text}\nSample rows: {samples}")
    conn.close()
    return "\n\n".join(parts)


def read_table(db, table):
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    df = pd.read_sql_query(f'SELECT * FROM "{table}"', conn)
    conn.close()
    return df


# ------------------------------------------------------------------ LLM ----
SYSTEM_PROMPT = """You convert English requests into exactly ONE SQLite statement.

Rules:
- Output ONLY the SQL. No explanation, no markdown fences, no word "sql".
- Use only the tables and columns in the schema below.
- Allowed statements: SELECT, INSERT, UPDATE, DELETE. Never DROP, ALTER, CREATE, PRAGMA.
- UPDATE and DELETE must always have a WHERE clause.
- Compare text case-insensitively, e.g. WHERE NAME = 'swara' COLLATE NOCASE.
- Use the real values you see in the sample rows (e.g. CLASS is 'Data science', not 'A').

Examples (for a table student(NAME, CLASS, SECTION, MARKS)):
Q: Who scored the highest marks?
A: SELECT NAME, MARKS FROM student ORDER BY MARKS DESC LIMIT 1;
Q: Average marks of Data science students
A: SELECT AVG(MARKS) FROM student WHERE CLASS = 'Data science' COLLATE NOCASE;
Q: Add a student Riya in DEVOPS section B with 90 marks
A: INSERT INTO student (NAME, CLASS, SECTION, MARKS) VALUES ('Riya', 'DEVOPS', 'B', 90);
Q: Set Swara's marks to 40
A: UPDATE student SET MARKS = 40 WHERE NAME = 'Swara' COLLATE NOCASE;
Q: Remove Garvik
A: DELETE FROM student WHERE NAME = 'Garvik' COLLATE NOCASE;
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
def check_sql(sql):
    """Validate the generated SQL. Returns (operation, cleaned_sql) or raises ValueError."""
    s = sql.strip().rstrip(";").strip()
    if not s:
        raise ValueError("Khaali query aayi.")
    if ";" in s:
        raise ValueError("Sirf ek statement allowed hai.")
    if "--" in s or "/*" in s:
        raise ValueError("SQL comments allowed nahi hain.")
    if re.search(BLOCKED_WORDS, s, re.I):
        raise ValueError("Is query me blocked keyword hai (DROP/ALTER/CREATE/PRAGMA...).")
    op = s.split()[0].lower()
    if op not in READ_OPS + WRITE_OPS:
        raise ValueError(f"{op.upper()} allowed nahi hai.")
    if op in ("update", "delete") and not re.search(r"\bwhere\b", s, re.I):
        raise ValueError(f"{op.upper()} me WHERE zaroori hai, warna saari rows badal jayengi.")
    return op, s


def run_select(sql):
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)  # read-only
    try:
        return pd.read_sql_query(sql, conn)
    finally:
        conn.close()


def dry_run_write(sql):
    """Run the write inside a transaction, count affected rows, then roll back."""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute(sql)
        n = cur.rowcount
        conn.rollback()
        return n
    finally:
        conn.close()


def apply_write(sql):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(BACKUP_DIR, f"student_{stamp}.db")
    shutil.copy2(DB_PATH, backup_path)

    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute(sql)
        n = cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} | {n} row(s) | {sql}\n")
    return n, backup_path


# ------------------------------------------------------------------- UI ----
st.set_page_config(page_title="Talk to your Database", page_icon="🗃️", layout="wide")
st.title("🗃️ Talk to your Database")
st.caption("English me poochho ya batao kya change karna hai. Gemini SQL banayega.")

api_key = get_api_key()
if not api_key:
    st.error("GEMINI_API_KEY nahi mili. `.env` file me `GEMINI_API_KEY=...` daalo.")
    st.stop()
if not os.path.exists(DB_PATH):
    st.error(f"`{DB_PATH}` nahi mila. Pehle `python sql.py` chalao.")
    st.stop()

if "history" not in st.session_state:
    st.session_state.history = []

# ---- sidebar
with st.sidebar:
    st.header("⚙️ Settings")
    write_mode = st.toggle("Write mode (INSERT / UPDATE / DELETE)", value=False)
    can_write = write_mode
    if write_mode and WRITE_PASSWORD:
        pw = st.text_input("Write password", type="password")
        can_write = pw == WRITE_PASSWORD
        if pw and not can_write:
            st.error("Galat password")
    if write_mode and can_write:
        st.info("Har write se pehle automatic backup banega (`backups/` folder).")

    with st.expander("Database schema"):
        st.code(get_schema(DB_PATH))

    st.subheader("🕑 History")
    if st.session_state.history:
        for item in reversed(st.session_state.history[-10:]):
            st.markdown(f"**{item['q']}**")
            st.code(item["sql"], language="sql")
    else:
        st.caption("Abhi kuch nahi poocha.")

# ---- example questions
EXAMPLES = [
    "Who scored the highest marks?",
    "Show all students in DEVOPS",
    "Average marks per class",
    "Add a student Riya in DEVOPS section B with 90 marks",
]


def set_question(text):
    st.session_state["question"] = text


st.write("**Try karo:**")
cols = st.columns(len(EXAMPLES))
for col, ex in zip(cols, EXAMPLES):
    col.button(ex, on_click=set_question, args=(ex,), use_container_width=True)

question = st.text_input("Apna sawal / request likho:", key="question")

if st.button("Ask", type="primary") and question.strip():
    try:
        with st.spinner("Gemini SQL bana raha hai..."):
            sql = clean_sql(get_gemini_response(question, get_schema(DB_PATH), api_key))
        st.session_state.pending_sql = sql
        st.session_state.history.append({"q": question, "sql": sql})
    except Exception as e:
        st.session_state.pop("pending_sql", None)
        st.error(f"Gemini se response nahi mila: {e}")

# ---- show / run the pending query
sql = st.session_state.get("pending_sql")
if sql:
    st.subheader("Generated SQL")
    st.code(sql, language="sql")

    try:
        op, sql = check_sql(sql)
    except ValueError as e:
        st.error(f"Blocked: {e}")
    else:
        if op in READ_OPS:
            try:
                df = run_select(sql)
                st.subheader("Result")
                if df.empty:
                    st.info("Koi row nahi mili.")
                else:
                    st.dataframe(df, use_container_width=True)
                    if (
                        len(df.columns) == 2
                        and len(df) > 1
                        and pd.api.types.is_numeric_dtype(df.iloc[:, 1])
                    ):
                        st.bar_chart(df.set_index(df.columns[0]))
            except Exception as e:
                st.error(f"Query chalane me error: {e}")
        else:
            if not can_write:
                st.warning("Ye query database badlegi. Sidebar se **Write mode** on karo.")
            else:
                try:
                    n = dry_run_write(sql)
                    st.warning(f"⚠️ Ye **{op.upper()}** query **{n} row(s)** ko affect karegi.")
                    c1, c2, _ = st.columns([1, 1, 4])
                    if c1.button("✅ Confirm", type="primary"):
                        affected, backup = apply_write(sql)
                        st.success(f"Ho gaya! {affected} row(s) affected. Backup: `{backup}`")
                        st.session_state.pop("pending_sql", None)
                    if c2.button("❌ Cancel"):
                        st.session_state.pop("pending_sql", None)
                        st.rerun()
                except Exception as e:
                    st.error(f"Query chalane me error: {e}")

# ---- current data
with st.expander("📋 Current data"):
    for t in list_tables(DB_PATH):
        st.markdown(f"**{t}**")
        st.dataframe(read_table(DB_PATH, t), use_container_width=True)