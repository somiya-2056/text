import os
import sqlite3

import pandas as pd
import streamlit as st

from core import (
    DB_PATH,
    apply_write,
    check_sql,
    execute_script,
    generate_or_clarify,
    generate_sql,
    get_api_key,
    get_schema,
    list_backups,
    list_tables,
    read_table,
    restore_latest_backup,
    run_select,
)

WRITE_PASSWORD = os.getenv("WRITE_PASSWORD", "")  # optional: set in .env


def get_key():
    """API key from .env (local) or Streamlit secrets (cloud)."""
    key = get_api_key()
    if key:
        return key
    try:
        return st.secrets["GEMINI_API_KEY"]
    except Exception:
        return None


# ---- UI ----
st.set_page_config(page_title="Talk to your Database", page_icon="🗃️", layout="wide")
st.title("🗃️ Talk to your Database")
st.caption("Ask in plain English, or say what you want to change. Multiple tables, JOINs and CREATE / ALTER / DROP all work.")

api_key = get_key()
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

    use_clarify = st.toggle("Ask clarifying questions when a request is vague", value=True)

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


def pick_option(original, option):
    """The user chose one of Gemini's clarification options: refine the question and ask again."""
    st.session_state["question"] = f"{original} ({option})"
    st.session_state["auto_ask"] = True


st.write("**Try these:**")
cols = st.columns(len(EXAMPLES))
for col, ex in zip(cols, EXAMPLES):
    col.button(ex, on_click=set_question, args=(ex,), width="stretch")

question = st.text_input("Type your question or request:", key="question")

auto_ask = st.session_state.pop("auto_ask", False)

if (st.button("Ask", type="primary") or auto_ask) and question.strip():
    st.session_state.pop("clarify", None)
    try:
        with st.spinner("Gemini is thinking..."):
            if use_clarify:
                result = generate_or_clarify(question, api_key)
            else:
                result = {"action": "sql", "sql": generate_sql(question, api_key)}
        if result["action"] == "clarify":
            st.session_state.pop("pending_sql", None)
            st.session_state.clarify = {"question": question, **result}
            st.session_state.history.append({"q": question, "sql": "-- asked: " + result["message"]})
        else:
            st.session_state.pending_sql = result["sql"]
            st.session_state.pending_id += 1
            st.session_state.history.append({"q": question, "sql": result["sql"]})
    except Exception as e:
        st.session_state.pop("pending_sql", None)
        st.error(f"Could not get a response from Gemini: {e}")

# ---- Gemini asked a clarifying question
clarify = st.session_state.get("clarify")
if clarify:
    st.info(f"🤔 {clarify['message']}")
    if clarify["options"]:
        option_cols = st.columns(len(clarify["options"]))
        for oc, opt in zip(option_cols, clarify["options"]):
            oc.button(opt, on_click=pick_option, args=(clarify["question"], opt), width="stretch", key=f"opt_{opt}")
    st.caption("Or rewrite your question above and press Ask.")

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
                st.dataframe(df, width="stretch")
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
        st.dataframe(read_table(t), width="stretch")