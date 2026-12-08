from dotenv import load_dotenv
load_dotenv()

import os
import sqlite3
import streamlit as st
import google.generativeai as genai

api_key = os.getenv("GEMINI_API_KEY")
genai.configure(api_key=api_key)


def get_gemini_response(question, prompt):
    model = genai.GenerativeModel("gemini-3.5-flash-lite")
    response = model.generate_content([prompt[0], question])
    return response.text.strip()


def clean_sql(sql_text: str) -> str:
    cleaned = sql_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


def read_sql_query(sql, db):
    connection = sqlite3.connect(db)
    cursor = connection.cursor()
    cursor.execute(sql)
    data = cursor.fetchall()
    connection.commit()
    connection.close()
    return data


prompt = [
    """You are an expert in converting English questions to SQL query!
    The SQL database has the name STUDENT and has the following columns - NAME, CLASS, SECTION, MARKS

    For example, if the question is "What is the name of the student who scored the highest marks?",
    the SQL query would be SELECT NAME FROM STUDENT ORDER BY MARKS DESC LIMIT 1;

    If the question is "What is the average marks of students in class A?",
    the SQL query would be SELECT AVG(MARKS) FROM STUDENT WHERE CLASS='A';

    Also, the SQL code must not have ``` in the beginning or end and must not include the word sql in the output."""
]

st.set_page_config(page_title="Text to SQL", page_icon=":guardsman:", layout="wide")
st.header("Gemini App to Retrieve SQL Data")
question = st.text_input("Enter your question here:", key="input")
submit = st.button("Ask the question")

if submit and question:
    raw_sql = get_gemini_response(question, prompt)
    sql_query = clean_sql(raw_sql)
    print("Generated SQL:", sql_query)
    data = read_sql_query(sql_query, "student.db")
    st.subheader("The Response is")
    for row in data:
        print(row)
        st.header(row)