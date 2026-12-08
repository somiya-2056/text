from dotenv import load_dotenv
load_dotenv() 
import streamlit as st
import os
import google.generativeai as genai
import sqlite3

genai.configure(api_key=os.environ.getenv("GEMINI_API_KEY"))