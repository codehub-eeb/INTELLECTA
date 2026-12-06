import os
import sqlite3
import uuid
import json
import html
import hashlib
import hmac
import secrets
import re
from datetime import datetime

import streamlit as st
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pypdf import PdfReader


# =========================================================
# INTELLECTA — CONFIGURATION
# =========================================================
st.set_page_config(
    page_title="INTELLECTA | Study Assistant",
    page_icon="intellecta-logo.png",
    layout="wide",
    initial_sidebar_state="expanded"
)

load_dotenv()
API_KEY = os.getenv("GEMINI_API_KEY")
MODEL_NAME = "gemini-3.5-flash-lite"
DB_NAME = "study_assistant.db"
LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "intellecta-logo.png")
client = None


# =========================================================
# DATABASE + SAFE MIGRATIONS
# =========================================================
def get_connection():
    conn = sqlite3.connect(DB_NAME, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def initialize_database():
    with get_connection() as conn:
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                created_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT,
                role TEXT,
                content TEXT,
                created_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                full_name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        # Preserve older installations that used "salt".
        user_columns = [row["name"] for row in cur.execute("PRAGMA table_info(users)").fetchall()]
        if "password_salt" not in user_columns:
            cur.execute("ALTER TABLE users ADD COLUMN password_salt TEXT")
            if "salt" in user_columns:
                cur.execute("UPDATE users SET password_salt = salt WHERE password_salt IS NULL")

        conv_columns = [row["name"] for row in cur.execute("PRAGMA table_info(conversations)").fetchall()]
        if "user_id" not in conv_columns:
            cur.execute("ALTER TABLE conversations ADD COLUMN user_id TEXT")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS quiz_attempts (
                attempt_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                topic TEXT NOT NULL,
                difficulty TEXT,
                total_questions INTEGER NOT NULL,
                correct_answers INTEGER NOT NULL,
                score REAL NOT NULL,
                attempted_at TEXT NOT NULL
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_conversations_user_id
            ON conversations(user_id)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_conversation_id
            ON messages(conversation_id)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_quiz_attempts_user_id
            ON quiz_attempts(user_id)
        """)
        conn.commit()


initialize_database()


# =========================================================
# AUTHENTICATION
# =========================================================
def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310000)
    return digest.hex(), salt.hex()


def verify_password(password, stored_hash, stored_salt):
    if not stored_hash or not stored_salt:
        return False
    try:
        salt = bytes.fromhex(stored_salt)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310000)
        return hmac.compare_digest(digest.hex(), stored_hash)
    except (ValueError, TypeError):
        return False


def create_user(full_name, email, password):
    full_name = full_name.strip()
    email = email.strip().lower()
    if not full_name:
        return False, "Please enter your full name."
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return False, "Please enter a valid email address."
    if len(password) < 8:
        return False, "Password must contain at least 8 characters."

    password_hash, password_salt = hash_password(password)
    try:
        with get_connection() as conn:
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()]
            if "salt" in columns:
                conn.execute("""
                    INSERT INTO users
                    (user_id, full_name, email, password_hash, password_salt, salt, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    str(uuid.uuid4()), full_name, email, password_hash,
                    password_salt, password_salt, datetime.now().isoformat()
                ))
            else:
                conn.execute("""
                    INSERT INTO users
                    (user_id, full_name, email, password_hash, password_salt, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    str(uuid.uuid4()), full_name, email, password_hash,
                    password_salt, datetime.now().isoformat()
                ))
            conn.commit()
        return True, "Account created successfully!"
    except sqlite3.IntegrityError:
        return False, "An account with this email already exists."


def authenticate_user(email, password):
    with get_connection() as conn:
        user = conn.execute("""
            SELECT user_id, full_name, email, password_hash, password_salt
            FROM users WHERE email = ?
        """, (email.strip().lower(),)).fetchone()

    if not user or not verify_password(password, user["password_hash"], user["password_salt"]):
        return None
    return {"user_id": user["user_id"], "full_name": user["full_name"], "email": user["email"]}


def update_user_profile(user_id, full_name, email):
    full_name = full_name.strip()
    email = email.strip().lower()
    if not full_name:
        return False, "Full name cannot be empty."
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return False, "Please enter a valid email address."
    try:
        with get_connection() as conn:
            conn.execute(
                "UPDATE users SET full_name = ?, email = ? WHERE user_id = ?",
                (full_name, email, user_id)
            )
            conn.commit()
        return True, "Profile updated successfully."
    except sqlite3.IntegrityError:
        return False, "That email address is already registered."


def change_user_password(user_id, current_password, new_password):
    with get_connection() as conn:
        user = conn.execute("""
            SELECT password_hash, password_salt FROM users WHERE user_id = ?
        """, (user_id,)).fetchone()
        if not user or not verify_password(current_password, user["password_hash"], user["password_salt"]):
            return False, "Your current password is incorrect."
        if len(new_password) < 8:
            return False, "New password must contain at least 8 characters."
        new_hash, new_salt = hash_password(new_password)
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "salt" in columns:
            conn.execute("""
                UPDATE users SET password_hash = ?, password_salt = ?, salt = ?
                WHERE user_id = ?
            """, (new_hash, new_salt, new_salt, user_id))
        else:
            conn.execute("""
                UPDATE users SET password_hash = ?, password_salt = ?
                WHERE user_id = ?
            """, (new_hash, new_salt, user_id))
        conn.commit()
    return True, "Password changed successfully."


# =========================================================
# CONVERSATION + ANALYTICS DATABASE FUNCTIONS
# =========================================================
def create_conversation(user_id=None):
    conversation_id = str(uuid.uuid4())
    created_at = datetime.now().strftime("%d %b %Y, %I:%M %p")
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO conversations (conversation_id, title, created_at, user_id)
            VALUES (?, ?, ?, ?)
        """, (conversation_id, "New conversation", created_at, user_id))
        conn.commit()
    return conversation_id


def save_message(conversation_id, role, content, user_id=None):
    with get_connection() as conn:
        owned = conn.execute("""
            SELECT 1 FROM conversations WHERE conversation_id = ? AND user_id IS ?
        """, (conversation_id, user_id)).fetchone()
        if not owned:
            raise ValueError("Conversation not found or access denied.")

        conn.execute("""
            INSERT INTO messages (conversation_id, role, content, created_at)
            VALUES (?, ?, ?, ?)
        """, (
            conversation_id, role, content,
            datetime.now().strftime("%d %b %Y, %I:%M %p")
        ))
        if role == "user":
            title = content.strip().replace("\n", " ")[:45] or "New conversation"
            conn.execute("""
                UPDATE conversations SET title = ?
                WHERE conversation_id = ? AND user_id IS ?
            """, (title, conversation_id, user_id))
        conn.commit()


def get_conversations(user_id=None):
    with get_connection() as conn:
        return conn.execute("""
            SELECT conversation_id, title, created_at FROM conversations
            WHERE user_id IS ? ORDER BY rowid DESC
        """, (user_id,)).fetchall()


def get_conversation_messages(conversation_id, user_id=None):
    with get_connection() as conn:
        return conn.execute("""
            SELECT m.role, m.content
            FROM messages m
            INNER JOIN conversations c ON m.conversation_id = c.conversation_id
            WHERE c.conversation_id = ? AND c.user_id IS ?
            ORDER BY m.id ASC
        """, (conversation_id, user_id)).fetchall()


def save_quiz_attempt(user_id, topic, difficulty, total, correct):
    score = round((correct / total) * 100, 2) if total else 0
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO quiz_attempts
            (attempt_id, user_id, topic, difficulty, total_questions,
             correct_answers, score, attempted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            str(uuid.uuid4()), user_id, topic, difficulty, total, correct,
            score, datetime.now().isoformat(timespec="seconds")
        ))
        conn.commit()
    return score


def get_quiz_attempts(user_id):
    with get_connection() as conn:
        return conn.execute("""
            SELECT topic, difficulty, total_questions, correct_answers,
                   score, attempted_at
            FROM quiz_attempts WHERE user_id = ?
            ORDER BY attempted_at DESC
        """, (user_id,)).fetchall()


# =========================================================
# SESSION STATE
# =========================================================
defaults = {
    "page": "Dashboard",
    "conversation_id": None,
    "messages": [],
    "study_mode": "Normal Mode",
    "answer_marks": "5 Marks",
    "planner_tasks": [],
    "pdf_count": 0,
    "quiz_count": 0,
    "flashcards": None,
    "flashcard_index": 0,
    "flashcard_show_answer": False,
    "generated_quiz": None,
    "active_quiz": None,
    "quiz_answers": {},
    "quiz_submitted": False,
    "quiz_result": None,
    "auth_page": "Login",
    "is_authenticated": False,
    "user_id": None,
    "full_name": None,
    "user_email": None,
    "pdf_summary": None
}
for key, value in defaults.items():
    if key not in st.session_state:
        st.session_state[key] = value


# =========================================================
# INTELLECTA DESIGN SYSTEM — ORIGINAL PREMIUM WHITE + BLUE
# =========================================================
st.markdown(r"""
<style>
@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700;800&family=Plus+Jakarta+Sans:wght@500;600;700;800&display=swap');
:root{color-scheme:light;--bg:#F5F8FF;--surface:#FFFFFF;--surface-soft:#F0F5FF;--blue:#1457C5;--blue-dark:#0A347E;--blue-light:#E8F0FF;--text:#14233D;--muted:#64748B;--border:#DCE6F5}
html,body,.stApp,[data-testid="stAppViewContainer"]{background:var(--bg)!important;color:var(--text)!important;font-family:'DM Sans',sans-serif!important}
.stApp{background:radial-gradient(ellipse at 80% 0%,rgba(37,99,235,.09),transparent 34%),radial-gradient(ellipse at 0% 65%,rgba(59,130,246,.055),transparent 30%),linear-gradient(145deg,#F8FAFF 0%,#F2F6FD 100%)!important}
[data-testid="stMain"],[data-testid="stMainBlockContainer"],.main,.block-container,[data-testid="stVerticalBlock"],[data-testid="stHorizontalBlock"]{background-color:transparent!important}
.block-container{max-width:1440px;padding-top:2rem;padding-bottom:3.5rem}
[data-testid="stHeader"]{background:rgba(248,250,255,.88)!important;border-bottom:1px solid #E5ECF7}
[data-testid="stToolbar"]{background:transparent!important}
#MainMenu,footer{visibility:hidden}
::-webkit-scrollbar{width:8px;height:8px}::-webkit-scrollbar-track{background:#F1F5FB}::-webkit-scrollbar-thumb{background:#C4D2E7;border:2px solid #F1F5FB;border-radius:20px}::-webkit-scrollbar-thumb:hover{background:#8EABD5}
@keyframes intellectaFadeUp{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:translateY(0)}}
.hero-title,.hero-subtitle,.metric-card,.feature-card,.glass-card{animation:intellectaFadeUp .42s ease both}
.metric-card,.feature-card,.glass-card,.stButton>button,.stDownloadButton>button,[data-testid="stSegmentedControl"] button{transition:background .2s ease,border-color .2s ease,box-shadow .2s ease,transform .2s ease,color .2s ease!important}
[data-testid="stSidebar"]{background:rgba(255,255,255,.96)!important;border-right:1px solid var(--border)!important;box-shadow:5px 0 24px rgba(20,55,105,.035)}
[data-testid="stSidebar"]>div:first-child{background:transparent!important;padding-top:1.25rem}
[data-testid="stSidebar"] [data-testid="stSidebarContent"]{background:transparent!important}
.brand{font-family:'Plus Jakarta Sans',sans-serif;font-size:27px;font-weight:800;letter-spacing:-1.5px;color:var(--blue-dark);margin-bottom:2px}
.brand span{color:#3B82F6}.brand-caption{color:#8292AA;font-size:9px;letter-spacing:1.7px;text-transform:uppercase;margin-bottom:26px}
.sidebar-label{color:#8A9AB2;font-size:10px;font-weight:800;letter-spacing:1.6px;text-transform:uppercase;margin:18px 0 9px 5px}
[data-testid="stSidebar"] [data-testid="stRadio"]>div{gap:5px}
[data-testid="stSidebar"] [data-testid="stRadio"] label{background:transparent!important;border:1px solid transparent!important;border-radius:12px!important;padding:8px 11px!important}
[data-testid="stSidebar"] [data-testid="stRadio"] label:hover{background:#F3F7FF!important;border-color:#E2EAF8!important}
[data-testid="stSidebar"] [data-testid="stRadio"] label:has(input:checked){background:#EAF1FF!important;border-color:#C9DAFA!important}
[data-testid="stSidebar"] [data-testid="stRadio"] label:has(input:checked) p{color:var(--blue)!important;font-weight:800!important}
[data-testid="stSidebar"] [data-testid="stRadio"] p{color:#43536C!important;font-size:13px!important}
h1,h2,h3,h4{font-family:'Plus Jakarta Sans',sans-serif!important;color:var(--text)!important;letter-spacing:-.7px;font-weight:800!important}
p,li,label,[data-testid="stMarkdownContainer"]{color:#34445E}
.hero-title{font-family:'Plus Jakarta Sans',sans-serif;font-size:clamp(36px,4vw,55px);line-height:1.12;font-weight:800;letter-spacing:-2.2px;color:#102D5B;margin-bottom:13px}
.hero-title span{color:#2463D4}.hero-subtitle{color:#667792;font-size:14px;line-height:1.85;max-width:720px;margin-bottom:9px}
.section-title{font-family:'Plus Jakarta Sans',sans-serif;font-size:21px;font-weight:800;color:#17345F;margin:29px 0 15px;letter-spacing:-.5px}
.small-muted{color:#8291A8;font-size:12px}
.glass-card,.metric-card,.feature-card{position:relative;overflow:hidden;height:100%;background:linear-gradient(145deg,rgba(255,255,255,.98),rgba(245,249,255,.94))!important;border:1px solid rgba(195,211,237,.85)!important;border-top-color:#FFF!important;border-radius:20px!important;padding:23px!important;backdrop-filter:blur(18px) saturate(140%)!important;box-shadow:0 10px 30px rgba(27,67,126,.065),inset 0 1px 0 #FFF!important}
.glass-card::before,.metric-card::before,.feature-card::before{content:"";position:absolute;inset:0;pointer-events:none;background:linear-gradient(125deg,rgba(255,255,255,.8),transparent 45%,rgba(59,130,246,.035))}
.glass-card:hover,.metric-card:hover,.feature-card:hover{transform:translateY(-3px);border-color:#A9C4F1!important;box-shadow:0 16px 36px rgba(27,67,126,.11),0 0 0 3px rgba(37,99,235,.035)!important}
.metric-card{min-height:142px;padding:23px!important}.metric-label{color:#71819A;font-size:10px;font-weight:800;letter-spacing:1.15px}
.metric-value{color:#173F83;font-family:'Plus Jakarta Sans',sans-serif;font-size:32px;font-weight:800;margin-top:10px;letter-spacing:-1px}
.metric-note{color:#3470D1;font-size:11px;margin-top:5px}.feature-card{min-height:158px;padding:25px!important}
.feature-title{color:#183967;font-family:'Plus Jakarta Sans',sans-serif;font-size:17px;font-weight:800;letter-spacing:-.35px;margin-bottom:10px;position:relative}
.feature-description{color:#65758E;font-size:13px;line-height:1.8;position:relative}
[class*="st-key-workspace_grid"]{width:100%}[class*="st-key-workspace_grid"] [data-testid="stHorizontalBlock"]{gap:1.35rem!important;align-items:stretch!important}[class*="st-key-workspace_grid"] [data-testid="column"]{min-width:0!important}
.workspace-row-spacer{height:22px}
.stButton>button,.stDownloadButton>button,[data-testid="stFormSubmitButton"] button{background:linear-gradient(135deg,#2463D4,#164BAA)!important;color:#FFF!important;-webkit-text-fill-color:#FFF!important;border:1px solid rgba(31,91,190,.25)!important;border-radius:50px!important;padding:9px 21px!important;min-height:42px;font-size:13px!important;font-weight:800!important;box-shadow:0 5px 16px rgba(36,99,212,.16)}
.stButton>button *,.stDownloadButton>button *,[data-testid="stFormSubmitButton"] button *{color:#FFF!important;-webkit-text-fill-color:#FFF!important}
.stButton>button:hover,.stDownloadButton>button:hover,[data-testid="stFormSubmitButton"] button:hover{background:#0F3F98!important;transform:translateY(-2px);box-shadow:0 9px 22px rgba(36,99,212,.23)!important}
.stTextInput input,.stTextArea textarea,.stNumberInput input,[data-testid="stDateInput"] input{background:#FFF!important;color:#1E2F4A!important;-webkit-text-fill-color:#1E2F4A!important;border:1px solid #D5E0F0!important;border-radius:12px!important;caret-color:#2463D4!important}
.stTextInput input::placeholder,.stTextArea textarea::placeholder{color:#91A0B5!important;-webkit-text-fill-color:#91A0B5!important}
.stTextInput input:focus,.stTextArea textarea:focus,.stNumberInput input:focus{border-color:#6C98E5!important;box-shadow:0 0 0 3px rgba(37,99,235,.09)!important}
[data-testid="stSelectbox"] [data-baseweb="select"]>div,[data-testid="stMultiSelect"] [data-baseweb="select"]>div{background:#FFF!important;color:#243752!important;border:1px solid #D5E0F0!important;border-radius:12px!important;min-height:42px}
[data-testid="stSelectbox"] [data-baseweb="select"] span{color:#243752!important}
[data-baseweb="popover"],[data-baseweb="menu"],[role="listbox"],[data-testid="stPopoverBody"]{background:#FFF!important;color:#243752!important;border:1px solid #DCE6F5!important;border-radius:13px!important;box-shadow:0 14px 38px rgba(22,54,102,.14)!important}
[role="option],[data-baseweb="menu"] li{background:#FFF!important;color:#34445E!important}[role="option"]:hover,[data-baseweb="menu"] li:hover{background:#EDF3FF!important;color:#1457C5!important}
[data-testid="stSegmentedControl"],[data-baseweb="button-group"]{background:#EDF2FA!important;border:1px solid #DCE6F5!important;border-radius:50px!important;padding:4px!important;gap:4px!important}
[data-testid="stSegmentedControl"] button,[data-baseweb="button-group"] button{background:transparent!important;color:#61728D!important;-webkit-text-fill-color:#61728D!important;border:1px solid transparent!important;border-radius:50px!important;font-size:13px!important;font-weight:700!important;padding:8px 17px!important}
[data-testid="stSegmentedControl"] button[aria-pressed="true"],[data-testid="stSegmentedControl"] button[aria-checked="true"]{background:linear-gradient(135deg,#2463D4,#164BAA)!important;color:#FFF!important;-webkit-text-fill-color:#FFF!important;border:1px solid #1B55B7!important;box-shadow:0 3px 12px rgba(36,99,212,.17)!important}
[data-testid="stCheckbox"] label,[data-testid="stRadio"] label{color:#40516B!important}
[data-testid="stCheckbox"] input,[data-testid="stRadio"] input{accent-color:#2463D4!important}
[data-testid="stChatMessage"]{background:rgba(255,255,255,.88)!important;border:1px solid #DCE6F5!important;border-radius:17px!important;padding:15px!important;margin-bottom:12px!important;box-shadow:0 5px 18px rgba(28,61,110,.045)}
[data-testid="stChatInput"]{background:rgba(255,255,255,.98)!important;border:1px solid #C9D9F1!important;border-radius:17px!important;box-shadow:0 8px 24px rgba(28,61,110,.07)}
[data-testid="stChatInput"] textarea{background:transparent!important;color:#1E2F4A!important;-webkit-text-fill-color:#1E2F4A!important}
[data-testid="stFileUploader"],[data-testid="stFileUploader"] section,[data-testid="stFileUploader"] section>div{background:#F7FAFF!important;color:#40516B!important;border:1px dashed #AFC5E8!important;border-radius:15px!important}
[data-testid="stFileUploader"] button{background:#EAF1FF!important;color:#1457C5!important;border:1px solid #C9DAFA!important;border-radius:50px!important}
[data-testid="stAlert"]{background:#F0F6FF!important;color:#28466F!important;border:1px solid #D6E5FC!important;border-radius:13px!important}
[data-testid="stExpander"]{background:rgba(255,255,255,.8)!important;border:1px solid #DCE6F5!important;border-radius:14px!important}
[data-testid="stTabs"] button{color:#61728D!important}[data-testid="stTabs"] button[aria-selected="true"]{color:#1457C5!important;border-bottom-color:#2463D4!important}
[data-testid="stDataFrame"],[data-testid="stTable"]{background:#FFF!important;color:#34445E!important;border:1px solid #DCE6F5!important;border-radius:13px!important;overflow:hidden}
[data-testid="stMetric"]{background:#FFF!important;border:1px solid #DCE6F5!important;border-radius:14px!important;padding:12px!important}
[data-testid="stMetricLabel"],[data-testid="stMetricValue"]{color:#24436F!important}
[data-testid="stCaptionContainer"],.stCaption{color:#71819A!important}
.stProgress>div>div{background:#E5EDF9!important;border-radius:20px!important}
.stProgress>div>div>div{background:linear-gradient(90deg,#2463D4,#70A3F2)!important;border-radius:20px!important}
hr{border-color:#E1E9F5!important}a{color:#1457C5!important}
::selection{background:rgba(37,99,235,.18);color:#102D5B}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation-duration:.01ms!important;transition-duration:.01ms!important}}
</style>
""", unsafe_allow_html=True)


# =========================================================
# AUTHENTICATION UI — LOGIN & SIGNUP
# =========================================================
def render_auth_page():
    _, center, _ = st.columns([1, 1.5, 1])
    with center:
        st.markdown("<br>", unsafe_allow_html=True)
        if os.path.exists(LOGO_PATH):
            st.image(LOGO_PATH, width=145)
        st.markdown("""
            <div style="text-align:center;margin-bottom:28px;">
              <div style="font-size:30px;font-weight:800;color:#173F83;">INTELLECTA<span style="color:#3B82F6;">.</span></div>
              <div style="color:#71819A;font-size:12px;letter-spacing:1px;">INTELLIGENT LEARNING PLATFORM</div>
            </div>
        """, unsafe_allow_html=True)

        if st.session_state.auth_page == "Login":
            st.markdown("""
                <div style="text-align:center;"><h2>Welcome Back!</h2>
                <p style="color:#71819A;">Sign in to continue your learning journey.</p></div>
            """, unsafe_allow_html=True)
            with st.form("login_form"):
                email = st.text_input("Email Address", placeholder="Enter your email address")
                password = st.text_input("Password", placeholder="Enter your password", type="password")
                submitted = st.form_submit_button("Login to INTELLECTA", use_container_width=True)
                if submitted:
                    if not email.strip() or not password:
                        st.warning("Please enter your email and password.")
                    else:
                        user = authenticate_user(email, password)
                        if user:
                            st.session_state.is_authenticated = True
                            st.session_state.user_id = user["user_id"]
                            st.session_state.full_name = user["full_name"]
                            st.session_state.user_email = user["email"]
                            st.session_state.page = "Dashboard"
                            st.session_state.conversation_id = create_conversation(user["user_id"])
                            st.session_state.messages = []
                            st.rerun()
                        else:
                            st.error("Invalid email address or password.")
            st.markdown("<div style='text-align:center;margin-top:20px;'>Don't have an account?</div>", unsafe_allow_html=True)
            if st.button("Create a New Account", use_container_width=True, key="go_to_signup"):
                st.session_state.auth_page = "Signup"
                st.rerun()

        else:
            st.markdown("""
                <div style="text-align:center;"><h2>Create Account</h2>
                <p style="color:#71819A;">Join INTELLECTA and make learning smarter.</p></div>
            """, unsafe_allow_html=True)
            with st.form("signup_form"):
                full_name = st.text_input("Full Name", placeholder="Enter your full name")
                email = st.text_input("Email Address", placeholder="Enter your email address")
                password = st.text_input("Password", placeholder="Create a password", type="password")
                confirm = st.text_input("Confirm Password", placeholder="Re-enter your password", type="password")
                submitted = st.form_submit_button("Create Account", use_container_width=True)
                if submitted:
                    if not all([full_name.strip(), email.strip(), password, confirm]):
                        st.warning("Please fill in all fields.")
                    elif password != confirm:
                        st.error("Passwords do not match.")
                    else:
                        success, message = create_user(full_name, email, password)
                        if success:
                            st.success(message)
                            st.info("You can now login with your registered email.")
                            st.session_state.auth_page = "Login"
                            st.rerun()
                        else:
                            st.error(message)
            st.markdown("<div style='text-align:center;margin-top:20px;'>Already have an account?</div>", unsafe_allow_html=True)
            if st.button("Back to Login", use_container_width=True, key="go_to_login"):
                st.session_state.auth_page = "Login"
                st.rerun()


if not st.session_state.is_authenticated:
    render_auth_page()
    st.stop()


# =========================================================
# GEMINI CLIENT
# =========================================================
if not API_KEY:
    st.error("Gemini API key not found. Please check your .env file.")
    st.stop()

client = genai.Client(api_key=API_KEY, http_options=types.HttpOptions(timeout=60000))

if st.session_state.conversation_id is None:
    st.session_state.conversation_id = create_conversation(st.session_state.user_id)


# =========================================================
# HELPER FUNCTIONS
# =========================================================
def generate_ai_response(prompt, max_tokens=1500):
    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.4, max_output_tokens=max_tokens)
    )
    return response.text or "I couldn't generate a response. Please try again."


def load_conversation(conversation_id):
    records = get_conversation_messages(conversation_id, st.session_state.user_id)
    st.session_state.messages = [{"role": row["role"], "content": row["content"]} for row in records]
    st.session_state.conversation_id = conversation_id
    st.session_state.page = "AI Chatbot"


def new_conversation():
    st.session_state.conversation_id = create_conversation(st.session_state.user_id)
    st.session_state.messages = []
    st.session_state.page = "AI Chatbot"


def show_metric(label, value, note):
    st.markdown(f"""
        <div class="metric-card"><div class="metric-label">{html.escape(str(label))}</div>
        <div class="metric-value">{html.escape(str(value))}</div>
        <div class="metric-note">{html.escape(str(note))}</div></div>
    """, unsafe_allow_html=True)


def show_feature(title, description):
    st.markdown(f"""
        <div class="feature-card"><div class="feature-title">{html.escape(title)}</div>
        <div class="feature-description">{html.escape(description)}</div></div>
    """, unsafe_allow_html=True)


def parse_json_response(text):
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


# =========================================================
# SIDEBAR
# =========================================================
with st.sidebar:
    if os.path.exists(LOGO_PATH):
        st.image(LOGO_PATH, width=175)
    else:
        st.markdown('<div class="brand">INTELLECTA<span>.</span></div>', unsafe_allow_html=True)

    st.markdown('<div class="brand-caption">Intelligent Learning Platform</div>', unsafe_allow_html=True)
    st.markdown('<div class="sidebar-label">Workspace</div>', unsafe_allow_html=True)

    pages = [
        "Dashboard", "AI Chatbot", "PDF Summarizer", "Quiz Generator",
        "Flashcards", "Study Planner", "Performance Analytics",
        "Profile & Account Settings"
    ]
    current_page = st.session_state.page if st.session_state.page in pages else "Dashboard"
    selected_page = st.radio(
        "Navigation", pages, index=pages.index(current_page),
        label_visibility="collapsed"
    )
    st.session_state.page = selected_page

    st.markdown("---")
    st.markdown('<div class="sidebar-label">Chat History</div>', unsafe_allow_html=True)
    if st.button("＋  New conversation", use_container_width=True):
        new_conversation()
        st.rerun()

    conversations = get_conversations(st.session_state.user_id)
    if conversations:
        history_options = {
            f"{row['title'] or 'New conversation'}  ·  {row['created_at']}": row["conversation_id"]
            for row in conversations[:15]
        }
        selected_history = st.selectbox(
            "Recent conversations", options=list(history_options.keys()),
            label_visibility="collapsed"
        )
        if st.button("Open selected chat", use_container_width=True):
            load_conversation(history_options[selected_history])
            st.rerun()
    else:
        st.markdown('<div class="small-muted">Your conversations will appear here.</div>', unsafe_allow_html=True)

    st.markdown("---")
    st.markdown("""
        <div class="small-muted">INTELLECTA<br>Personal learning workspace<br><br>
        <span style="color:#55D6A0;">●</span> Gemini connection configured</div>
    """, unsafe_allow_html=True)
    st.markdown(f"**Welcome, {html.escape(st.session_state.full_name or 'Student')}!**")

    if st.button("Logout", use_container_width=True, key="logout_button"):
        for key, value in {
            "is_authenticated": False, "user_id": None, "full_name": None,
            "user_email": None, "conversation_id": None, "messages": [],
            "planner_tasks": [], "pdf_summary": None, "auth_page": "Login",
            "page": "Dashboard", "active_quiz": None, "quiz_answers": {},
            "quiz_submitted": False, "quiz_result": None
        }.items():
            st.session_state[key] = value
        st.rerun()


# =========================================================
# DASHBOARD
# =========================================================
if st.session_state.page == "Dashboard":
    if os.path.exists(LOGO_PATH):
        st.image(LOGO_PATH, width=125)
    st.markdown("""
        <div class="hero-title">Learn smarter.<br>Think <span>further.</span></div>
        <div class="hero-subtitle">Your personal AI-powered learning workspace.
        Understand concepts, organize your preparation, and make every study session more productive.</div>
    """, unsafe_allow_html=True)
    st.markdown('<div class="section-title">Overview</div>', unsafe_allow_html=True)
    conversations = get_conversations(st.session_state.user_id)
    attempts = get_quiz_attempts(st.session_state.user_id)
    c1, c2, c3 = st.columns(3, gap="large")
    with c1:
        show_metric("CONVERSATIONS", len(conversations), "Saved in your workspace")
    with c2:
        show_metric("PDF DOCUMENTS", st.session_state.pdf_count, "Processed this session")
    with c3:
        show_metric("QUIZZES CREATED", st.session_state.quiz_count, f"{len(attempts)} attempts saved")

    st.markdown('<div class="section-title">Your workspace</div>', unsafe_allow_html=True)
    features = [
        ("AI Chatbot", "Ask questions, understand difficult concepts and get structured explanations."),
        ("PDF Summarizer", "Upload study material and convert lengthy documents into clear summaries."),
        ("Quiz Generator", "Generate topic-based questions and test your understanding."),
        ("Flashcards", "Create concise question-and-answer cards for revision."),
        ("Study Planner", "Organize your tasks and keep track of your study sessions."),
        ("Study Mode", "Get academic answers structured according to university marks.")
    ]
    with st.container(key="workspace_grid"):
        for start in range(0, len(features), 3):
            cols = st.columns(3, gap="large")
            for col, (title, description) in zip(cols, features[start:start + 3]):
                with col:
                    show_feature(title, description)
            if start + 3 < len(features):
                st.markdown('<div class="workspace-row-spacer"></div>', unsafe_allow_html=True)

    st.markdown('<div class="section-title">Get started</div>', unsafe_allow_html=True)
    c1, c2 = st.columns(2, gap="large")
    with c1:
        if st.button("Start learning with AI", use_container_width=True):
            st.session_state.page = "AI Chatbot"
            st.rerun()
    with c2:
        if st.button("Open study planner", use_container_width=True):
            st.session_state.page = "Study Planner"
            st.rerun()



# =========================================================
# AI CHATBOT — TEXT + FILES + CAMERA + VOICE
# =========================================================
elif st.session_state.page == "AI Chatbot":
    st.markdown("""
        <div class="hero-title">AI <span>Assistant</span></div>
        <div class="hero-subtitle">Ask questions, upload study material, capture photos, or speak directly with your AI learning companion.</div>
    """, unsafe_allow_html=True)

    col1, col2 = st.columns([2, 1], gap="large")

    with col1:
        study_mode = st.segmented_control(
            "Response style",
            ["Normal Mode", "Study Mode"],
            default=st.session_state.study_mode,
            key="study_mode_control"
        )
        if study_mode:
            st.session_state.study_mode = study_mode

    with col2:
        if st.session_state.study_mode == "Study Mode":
            marks_options = ["2 Marks", "5 Marks", "7 Marks", "10 Marks"]
            marks = st.selectbox(
                "Answer format",
                marks_options,
                index=marks_options.index(st.session_state.answer_marks)
            )
            st.session_state.answer_marks = marks

    # -----------------------------------------------------
    # FILE, CAMERA AND MICROPHONE INPUTS
    # -----------------------------------------------------
    chat_files = []
    camera_photo = None
    voice_recording = None

    with st.expander("＋ Attach Files / Camera / Voice", expanded=False):

        st.markdown("**📁 Upload documents and images**")
        st.caption("Upload PDFs or images from your device.")

        chat_files = st.file_uploader(
            "Choose files",
            type=["pdf", "png", "jpg", "jpeg", "webp"],
            accept_multiple_files=True,
            key="chat_attachments",
            help="Supported formats: PDF, PNG, JPG, JPEG and WEBP. Maximum 15 MB per file."
        )

        st.markdown("---")

        st.markdown("**📷 Take a photo using your camera**")
        st.caption("On mobile, allow camera permission to capture a photo directly.")

        camera_photo = st.camera_input(
            "Open Camera / Capture Photo",
            key="chat_camera"
        )

        st.markdown("---")

        st.markdown("**🎤 Ask using your voice**")
        st.caption("Record your question using your microphone.")

        voice_recording = st.audio_input(
            "Record Voice",
            key="chat_voice"
        )

        if chat_files:
            st.success(f"{len(chat_files)} file(s) selected.")

        if camera_photo:
            st.success("Camera photo captured successfully.")

        if voice_recording:
            st.success("Voice recording ready.")

    # -----------------------------------------------------
    # DISPLAY CHAT HISTORY
    # -----------------------------------------------------
    for message in st.session_state.messages:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])

    if not st.session_state.messages:
        st.markdown("""
            <div class="glass-card">
                <div class="feature-title">What would you like to learn today?</div>
                <div class="feature-description">
                    Type a question, upload a PDF, capture a photo,
                    or record your voice to get started.
                </div>
            </div>
        """, unsafe_allow_html=True)

        st.markdown("**Try asking**")

        suggestion_cols = st.columns(3)

        suggestions = [
            "Explain a difficult concept simply",
            "Create 5 exam questions on DBMS",
            "Give me a step-by-step example"
        ]

        for suggestion_col, suggestion in zip(suggestion_cols, suggestions):
            with suggestion_col:
                if st.button(suggestion, use_container_width=True):
                    st.session_state["suggested_chat_prompt"] = suggestion
                    st.rerun()

    # -----------------------------------------------------
    # TEXT INPUT
    # -----------------------------------------------------
    suggested_prompt = st.session_state.pop("suggested_chat_prompt", "")

    user_prompt = st.chat_input("Ask Intellecta anything...")

    if not user_prompt and suggested_prompt:
        user_prompt = suggested_prompt

    # Allow voice-only or attachment-only questions
    has_attachments = bool(chat_files) or camera_photo is not None or voice_recording is not None

    if not user_prompt and has_attachments:
        if voice_recording:
            user_prompt = "Please listen to my voice recording, understand my question, and answer it clearly."
        else:
            user_prompt = "Please analyze the attached material and explain its important information."

    # -----------------------------------------------------
    # PROCESS USER INPUT
    # -----------------------------------------------------
    if user_prompt:

        file_parts = []
        file_names = []
        total_size = 0

        # Process uploaded files
        for uploaded in chat_files:

            if uploaded.size > 15 * 1024 * 1024:
                st.error(f"{uploaded.name} exceeds the 15 MB file limit.")
                st.stop()

            total_size += uploaded.size

            name = uploaded.name.lower()
            mime_type = uploaded.type or ""

            if name.endswith(".pdf"):
                mime_type = "application/pdf"
            elif name.endswith((".jpg", ".jpeg")):
                mime_type = "image/jpeg"
            elif name.endswith(".png"):
                mime_type = "image/png"
            elif name.endswith(".webp"):
                mime_type = "image/webp"

            if mime_type in [
                "application/pdf",
                "image/jpeg",
                "image/png",
                "image/webp"
            ]:
                file_parts.append(
                    types.Part.from_bytes(
                        data=uploaded.getvalue(),
                        mime_type=mime_type
                    )
                )
                file_names.append(uploaded.name)

        # Process camera photo
        if camera_photo:
            total_size += camera_photo.size

            file_parts.append(
                types.Part.from_bytes(
                    data=camera_photo.getvalue(),
                    mime_type="image/jpeg"
                )
            )

            file_names.append("Camera Photo")

        # Process voice recording
        if voice_recording:
            total_size += voice_recording.size

            audio_mime_type = voice_recording.type or "audio/wav"

            file_parts.append(
                types.Part.from_bytes(
                    data=voice_recording.getvalue(),
                    mime_type=audio_mime_type
                )
            )

            file_names.append("Voice Recording")

        if total_size > 30 * 1024 * 1024:
            st.error("Total attachment size exceeds 30 MB. Please upload smaller files.")
            st.stop()

        # Save visible user message
        visible_prompt = user_prompt

        if file_names:
            visible_prompt += "\n\nAttachments: " + ", ".join(file_names)

        st.session_state.messages.append({
            "role": "user",
            "content": visible_prompt
        })

        save_message(
            st.session_state.conversation_id,
            "user",
            visible_prompt,
            st.session_state.user_id
        )

        with st.chat_message("user"):
            st.markdown(user_prompt)

            if file_names:
                st.caption("📎 " + ", ".join(file_names))

            if camera_photo:
                st.image(camera_photo, width=220)

            if voice_recording:
                st.audio(voice_recording)

        # -------------------------------------------------
        # CONVERSATION CONTEXT
        # -------------------------------------------------
        recent_messages = st.session_state.messages[-7:]

        conversation_context = "\n".join(
            [
                f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content']}"
                for m in recent_messages[:-1]
            ]
        )

        # -------------------------------------------------
        # AI RESPONSE INSTRUCTIONS
        # -------------------------------------------------
        if st.session_state.study_mode == "Study Mode":

            system_prompt = f"""
You are Intellecta, a professional academic AI study assistant.

Answer in clear academic English for a university examination
worth {st.session_state.answer_marks}.

Use:
- Clear definition or introduction
- Meaningful headings
- Numbered points
- Simple explanations
- Examples where useful
- Comparison tables when relevant
- Short conclusion

Match the depth to the marks.
Avoid repetition and do not invent facts.

If the user provides a voice recording, understand the spoken
question and answer it.
If the user provides a PDF or image, carefully analyze it.
"""

            max_tokens = 2200

        else:

            system_prompt = """
You are Intellecta, a helpful, accurate and professional
learning assistant.

Explain concepts in simple language.
Use step-by-step reasoning and practical examples when useful.
Use headings and bullets for readability.

When files are attached, carefully inspect their contents
and answer the user's specific request.

For PDFs, use the supplied document as the primary source.
For images, analyze the visible content.
For voice recordings, understand the spoken language,
identify the user's question and answer it clearly.

If the user speaks in a language other than English,
understand the question and respond appropriately.
"""

            max_tokens = 1800

        full_prompt = f"""
{system_prompt}

Recent conversation:
{conversation_context}

Latest user question:
{user_prompt}

Analyze all attached PDFs, images and voice recordings.
Use the supplied material while answering the latest question.
"""

        # -------------------------------------------------
        # GENERATE GEMINI RESPONSE
        # -------------------------------------------------
        with st.chat_message("assistant"):

            placeholder = st.empty()
            full_response = ""

            try:

                stream = client.models.generate_content_stream(
                    model=MODEL_NAME,
                    contents=[full_prompt] + file_parts,
                    config=types.GenerateContentConfig(
                        temperature=0.4,
                        max_output_tokens=max_tokens
                    )
                )

                for chunk in stream:

                    if chunk.text:
                        full_response += chunk.text
                        placeholder.markdown(full_response + "▌")

                placeholder.markdown(
                    full_response or "I couldn't generate a response. Please try again."
                )

                if full_response:

                    st.session_state.messages.append({
                        "role": "assistant",
                        "content": full_response
                    })

                    save_message(
                        st.session_state.conversation_id,
                        "assistant",
                        full_response,
                        st.session_state.user_id
                    )

            except Exception as error:
                st.error(f"Unable to generate response: {error}")



# =========================================================
# PDF SUMMARIZER
# =========================================================
elif st.session_state.page == "PDF Summarizer":
    st.markdown("""
        <div class="hero-title">Document <span>Intelligence</span></div>
        <div class="hero-subtitle">Convert lengthy study material into structured, understandable summaries.</div>
    """, unsafe_allow_html=True)
    uploaded_file = st.file_uploader("Upload your PDF document", type=["pdf"])
    if uploaded_file and st.button("Generate summary"):
        with st.spinner("Analyzing your document..."):
            try:
                reader = PdfReader(uploaded_file)
                document_text = "\n".join(page.extract_text() or "" for page in reader.pages)
                if not document_text.strip():
                    st.warning("No selectable text found. This PDF may contain scanned pages.")
                else:
                    prompt = f"""
Summarize the following academic document.
Provide:
1. Main topic and introduction
2. Important concepts
3. Key definitions
4. Important points
5. Short conclusion
Use clear headings and understandable academic English.
Document:
{document_text[:25000]}
"""
                    st.session_state.pdf_summary = generate_ai_response(prompt, 2500)
                    st.session_state.pdf_count += 1
            except Exception as error:
                st.error(f"PDF processing failed: {error}")
    if st.session_state.pdf_summary:
        st.markdown('<div class="section-title">Document summary</div>', unsafe_allow_html=True)
        st.markdown(st.session_state.pdf_summary)


# =========================================================
# QUIZ GENERATOR — INTERACTIVE MCQ + SAVED ATTEMPTS
# =========================================================
elif st.session_state.page == "Quiz Generator":
    st.markdown("""
        <div class="hero-title">Knowledge <span>Check</span></div>
        <div class="hero-subtitle">Generate practice questions from any academic topic and test your understanding.</div>
    """, unsafe_allow_html=True)

    topic = st.text_input("Enter your topic", placeholder="Example: Database Management System")
    number_of_questions = st.selectbox("Number of questions", [5, 10, 15, 20])
    difficulty = st.selectbox("Difficulty level", ["Easy", "Medium", "Hard"])

    if st.button("Generate quiz"):
        if not topic.strip():
            st.warning("Please enter a topic first.")
        else:
            prompt = f"""
Create exactly {number_of_questions} multiple-choice questions on: {topic.strip()}.
Difficulty: {difficulty}
Return ONLY valid JSON, no Markdown, in this exact structure:
{{
 "questions": [
  {{
   "question": "Question text",
   "options": ["Option A", "Option B", "Option C", "Option D"],
   "correct_answer": 0,
   "explanation": "Short explanation"
  }}
 ]
}}
Rules:
- correct_answer must be the zero-based option index (0, 1, 2, or 3).
- Each question must have exactly four distinct options.
- Exactly {number_of_questions} questions.
- Keep facts accurate and avoid duplicate questions.
"""
            with st.spinner("Creating your interactive quiz..."):
                try:
                    response = client.models.generate_content(
                        model=MODEL_NAME,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            temperature=0.3, max_output_tokens=5000,
                            response_mime_type="application/json"
                        )
                    )
                    result = parse_json_response(response.text)
                    questions = result.get("questions", [])
                    valid = []
                    for item in questions:
                        if not isinstance(item, dict):
                            continue
                        options = item.get("options", [])
                        answer = item.get("correct_answer")
                        if (
                            isinstance(item.get("question"), str)
                            and len(options) == 4
                            and all(isinstance(option, str) and option.strip() for option in options)
                            and isinstance(answer, int) and 0 <= answer < 4
                        ):
                            valid.append({
                                "question": item["question"].strip(),
                                "options": [option.strip() for option in options],
                                "correct_answer": answer,
                                "explanation": str(item.get("explanation", "")).strip()
                            })
                    if len(valid) != number_of_questions:
                        st.error("The AI did not return the expected number of valid questions. Please generate again.")
                    else:
                        st.session_state.active_quiz = {
                            "topic": topic.strip(), "difficulty": difficulty, "questions": valid
                        }
                        st.session_state.quiz_answers = {}
                        st.session_state.quiz_submitted = False
                        st.session_state.quiz_result = None
                        st.session_state.quiz_count += 1
                        st.rerun()
                except Exception as error:
                    st.error(f"Quiz generation failed: {error}")

    quiz = st.session_state.active_quiz
    if quiz:
        st.markdown('<div class="section-title">Your interactive quiz</div>', unsafe_allow_html=True)
        st.caption(f"Topic: {quiz['topic']} · Difficulty: {quiz['difficulty']}")
        questions = quiz["questions"]

        if not st.session_state.quiz_submitted:
            with st.form("interactive_quiz_form"):
                selected_answers = {}
                for index, question in enumerate(questions):
                    st.markdown(f"**Q{index + 1}. {question['question']}**")
                    selected_answers[index] = st.radio(
                        "Choose one answer",
                        question["options"],
                        index=None,
                        key=f"quiz_answer_{index}",
                        label_visibility="collapsed"
                    )
                    st.markdown("---")
                submitted = st.form_submit_button("Submit quiz", use_container_width=True)
                if submitted:
                    st.session_state.quiz_answers = selected_answers
                    unanswered = [i for i, answer in selected_answers.items() if answer is None]
                    if unanswered:
                        st.warning(f"Please answer all questions. {len(unanswered)} question(s) are unanswered.")
                    else:
                        correct = sum(
                            1 for i, answer in selected_answers.items()
                            if answer == questions[i]["options"][questions[i]["correct_answer"]]
                        )
                        score = save_quiz_attempt(
                            st.session_state.user_id, quiz["topic"], quiz["difficulty"],
                            len(questions), correct
                        )
                        st.session_state.quiz_result = {
                            "correct": correct, "total": len(questions), "score": score
                        }
                        st.session_state.quiz_submitted = True
                        st.rerun()
        else:
            result = st.session_state.quiz_result
            if result:
                st.success(f"Quiz completed! Your score: {result['correct']} / {result['total']} ({result['score']:.1f}%)")
                st.progress(result["score"] / 100)
                st.markdown('<div class="section-title">Answer review</div>', unsafe_allow_html=True)
                for index, question in enumerate(questions):
                    selected = st.session_state.quiz_answers.get(index)
                    correct_answer = question["options"][question["correct_answer"]]
                    if selected == correct_answer:
                        st.markdown(f"**Q{index + 1}. {question['question']}**")
                        st.success(f"Your answer: {selected} — Correct")
                    else:
                        st.markdown(f"**Q{index + 1}. {question['question']}**")
                        st.error(f"Your answer: {selected}")
                        st.info(f"Correct answer: {correct_answer}")
                    if question["explanation"]:
                        st.caption("Explanation: " + question["explanation"])
                    st.markdown("---")
            if st.button("Generate another quiz", use_container_width=True):
                st.session_state.active_quiz = None
                st.session_state.quiz_answers = {}
                st.session_state.quiz_submitted = False
                st.session_state.quiz_result = None
                st.rerun()


# =========================================================
# FLASHCARDS — INTERACTIVE QUESTION & ANSWER CARDS
# =========================================================
elif st.session_state.page == "Flashcards":
    st.markdown("""
        <div class="hero-title">Smart <span>Revision</span></div>
        <div class="hero-subtitle">Turn important concepts into interactive revision cards. Reveal answers, navigate cards and track your progress.</div>
    """, unsafe_allow_html=True)
    topic = st.text_input("Enter a topic for flashcards", placeholder="Example: Operating System")
    card_count = st.selectbox("Number of flashcards", [5, 10, 15, 20])

    if st.button("Create flashcards"):
        if not topic.strip():
            st.warning("Please enter a topic.")
        else:
            prompt = f"""
Create exactly {card_count} academic study flashcards about: {topic.strip()}.
Return ONLY valid JSON:
{{"flashcards":[{{"question":"Question here","answer":"Answer here"}}]}}
Rules: exactly {card_count} cards, short meaningful questions, clear accurate answers,
cover important concepts, no duplicates, no Markdown outside JSON.
"""
            with st.spinner("Creating your flashcards..."):
                try:
                    response = client.models.generate_content(
                        model=MODEL_NAME, contents=prompt,
                        config=types.GenerateContentConfig(
                            temperature=0.3, max_output_tokens=2500,
                            response_mime_type="application/json"
                        )
                    )
                    result = parse_json_response(response.text)
                    cards = result.get("flashcards", [])
                    valid_cards = [
                        {"question": str(card.get("question", "")).strip(),
                         "answer": str(card.get("answer", "")).strip()}
                        for card in cards if isinstance(card, dict)
                        and str(card.get("question", "")).strip()
                        and str(card.get("answer", "")).strip()
                    ]
                    if len(valid_cards) != card_count:
                        st.error("The AI did not generate the expected number of valid cards. Please try again.")
                    else:
                        st.session_state.flashcards = valid_cards
                        st.session_state.flashcard_index = 0
                        st.session_state.flashcard_show_answer = False
                        st.success("Flashcards created successfully!")
                except Exception as error:
                    st.error(f"Flashcard generation failed: {error}")

    if st.session_state.flashcards:
        cards = st.session_state.flashcards
        if isinstance(cards, list) and cards:
            total_cards = len(cards)
            current_index = min(max(st.session_state.flashcard_index, 0), total_cards - 1)
            st.session_state.flashcard_index = current_index
            current_card = cards[current_index]
            question_text = html.escape(str(current_card.get("question", "")))
            answer_text = html.escape(str(current_card.get("answer", "")))
            st.markdown('<div class="section-title">Your flashcards</div>', unsafe_allow_html=True)
            st.progress((current_index + 1) / total_cards)
            st.caption(f"Card {current_index + 1} of {total_cards}")
            with st.container(border=True):
                label = "ANSWER" if st.session_state.flashcard_show_answer else "QUESTION"
                card_text = answer_text if st.session_state.flashcard_show_answer else question_text
                st.markdown(f"""
                    <div style="text-align:center;padding:28px 12px;min-height:180px;">
                    <div style="color:#2463D4;font-size:11px;font-weight:800;letter-spacing:2px;margin-bottom:22px;">{label}</div>
                    <div style="font-size:21px;font-weight:700;color:#17345F;line-height:1.6;">{card_text}</div>
                    </div>
                """, unsafe_allow_html=True)
            if not st.session_state.flashcard_show_answer:
                if st.button("Show Answer", use_container_width=True, key="show_flashcard_answer"):
                    st.session_state.flashcard_show_answer = True
                    st.rerun()
            else:
                if st.button("Hide Answer", use_container_width=True, key="hide_flashcard_answer"):
                    st.session_state.flashcard_show_answer = False
                    st.rerun()
            previous_col, next_col = st.columns(2, gap="large")
            with previous_col:
                if st.button("← Previous", use_container_width=True, disabled=current_index == 0, key="previous_flashcard"):
                    st.session_state.flashcard_index -= 1
                    st.session_state.flashcard_show_answer = False
                    st.rerun()
            with next_col:
                if st.button("Next →", use_container_width=True, disabled=current_index == total_cards - 1, key="next_flashcard"):
                    st.session_state.flashcard_index += 1
                    st.session_state.flashcard_show_answer = False
                    st.rerun()
            st.caption("Use Show Answer to reveal the answer. Navigate between cards using Previous and Next.")
        else:
            st.info("Generate a new set of flashcards to use interactive revision.")


# =========================================================
# STUDY PLANNER
# =========================================================
elif st.session_state.page == "Study Planner":
    st.markdown("""
        <div class="hero-title">Study <span>Planner</span></div>
        <div class="hero-subtitle">Organize your preparation and keep your learning goals clear.</div>
    """, unsafe_allow_html=True)
    st.markdown('<div class="section-title">Add a study task</div>', unsafe_allow_html=True)
    task_name = st.text_input("Task name", placeholder="Example: Complete DBMS Unit 3")
    subject = st.text_input("Subject", placeholder="Example: Database Management System")
    if st.button("Add task"):
        if task_name.strip():
            st.session_state.planner_tasks.append({
                "task": task_name.strip(), "subject": subject.strip() or "General",
                "completed": False
            })
            st.success("Task added successfully.")
            st.rerun()
        else:
            st.warning("Please enter a task name.")

    st.markdown('<div class="section-title">Your tasks</div>', unsafe_allow_html=True)
    tasks = st.session_state.planner_tasks
    if not tasks:
        st.markdown("""
            <div class="glass-card"><div class="feature-title">Your planner is clear.</div>
            <div class="feature-description">Add your first task to organize your study schedule.</div></div>
        """, unsafe_allow_html=True)
    else:
        for index, task in enumerate(tasks):
            col1, col2 = st.columns([5, 1], gap="large")
            with col1:
                task["completed"] = st.checkbox(
                    f"{task['task']}  ·  {task['subject']}",
                    value=task["completed"], key=f"task_{index}"
                )
            with col2:
                if st.button("Remove", key=f"remove_{index}"):
                    st.session_state.planner_tasks.pop(index)
                    st.rerun()
        completed_count = sum(1 for task in tasks if task["completed"])
        st.markdown('<div class="section-title">Progress</div>', unsafe_allow_html=True)
        st.progress(completed_count / len(tasks))
        st.caption(f"{completed_count} of {len(tasks)} tasks completed")


# =========================================================
# PERFORMANCE ANALYTICS
# =========================================================
elif st.session_state.page == "Performance Analytics":
    st.markdown("""
        <div class="hero-title">Performance <span>Analytics</span></div>
        <div class="hero-subtitle">Track your quiz scores, review your attempts and understand your learning progress.</div>
    """, unsafe_allow_html=True)
    attempts = get_quiz_attempts(st.session_state.user_id)
    st.markdown('<div class="section-title">Your performance overview</div>', unsafe_allow_html=True)
    if not attempts:
        st.info("No quiz attempts yet. Generate and submit a quiz to see your performance analytics here.")
    else:
        scores = [float(row["score"]) for row in attempts]
        average_score = sum(scores) / len(scores)
        best_score = max(scores)
        latest_score = scores[0]
        c1, c2, c3 = st.columns(3, gap="large")
        with c1:
            show_metric("TOTAL ATTEMPTS", len(attempts), "Completed quizzes")
        with c2:
            show_metric("AVERAGE SCORE", f"{average_score:.1f}%", "Across all attempts")
        with c3:
            show_metric("BEST SCORE", f"{best_score:.1f}%", f"Latest: {latest_score:.1f}%")

        st.markdown('<div class="section-title">Score history</div>', unsafe_allow_html=True)
        chart_rows = list(reversed(attempts))
        st.line_chart(
            [{"Attempt": i + 1, "Score (%)": float(row["score"])} for i, row in enumerate(chart_rows)],
            x="Attempt", y="Score (%)", use_container_width=True
        )
        st.markdown('<div class="section-title">Quiz attempt history</div>', unsafe_allow_html=True)
        table_data = [{
            "Topic": row["topic"],
            "Difficulty": row["difficulty"],
            "Correct": f"{row['correct_answers']} / {row['total_questions']}",
            "Score": f"{row['score']:.1f}%",
            "Attempted at": row["attempted_at"].replace("T", " ")
        } for row in attempts]
        st.dataframe(table_data, use_container_width=True, hide_index=True)
        if average_score >= 80:
            st.success("Excellent work! Your average quiz performance is strong.")
        elif average_score >= 50:
            st.info("Good progress. Keep practising to improve your average score.")
        else:
            st.warning("Keep revising the topics you find difficult and try another quiz.")


# =========================================================
# PROFILE & ACCOUNT SETTINGS
# =========================================================
elif st.session_state.page == "Profile & Account Settings":
    st.markdown("""
        <div class="hero-title">Profile & <span>Settings</span></div>
        <div class="hero-subtitle">Manage your personal information and account security.</div>
    """, unsafe_allow_html=True)
    st.markdown('<div class="section-title">Personal information</div>', unsafe_allow_html=True)
    with st.form("profile_update_form"):
        updated_name = st.text_input("Full Name", value=st.session_state.full_name or "")
        updated_email = st.text_input("Email Address", value=st.session_state.user_email or "")
        profile_submit = st.form_submit_button("Save Profile Changes", use_container_width=True)
        if profile_submit:
            success, message = update_user_profile(
                st.session_state.user_id, updated_name, updated_email
            )
            if success:
                st.session_state.full_name = updated_name.strip()
                st.session_state.user_email = updated_email.strip().lower()
                st.success(message)
                st.rerun()
            else:
                st.error(message)

    st.markdown('<div class="section-title">Change password</div>', unsafe_allow_html=True)
    with st.form("change_password_form"):
        current_password = st.text_input("Current Password", type="password")
        new_password = st.text_input("New Password", type="password")
        confirm_new_password = st.text_input("Confirm New Password", type="password")
        password_submit = st.form_submit_button("Update Password", use_container_width=True)
        if password_submit:
            if new_password != confirm_new_password:
                st.error("New passwords do not match.")
            elif not current_password or not new_password:
                st.warning("Please complete all password fields.")
            else:
                success, message = change_user_password(
                    st.session_state.user_id, current_password, new_password
                )
                if success:
                    st.success(message)
                else:
                    st.error(message)

    st.markdown('<div class="section-title">Account information</div>', unsafe_allow_html=True)
    st.write(f"**Account name:** {st.session_state.full_name}")
    st.write(f"**Registered email:** {st.session_state.user_email}")
    st.caption("Your account details and quiz attempts are stored in the local SQLite database.")


# =========================================================
# FOOTER
# =========================================================
st.markdown("---")
st.markdown("""
    <div style="text-align:center;padding:15px 0;color:#7D8A81;
    font-family:'Inter',sans-serif;font-size:11px;letter-spacing:1px;">
    INTELLECTA &nbsp; · &nbsp; INTELLIGENT LEARNING PLATFORM
    </div>
""", unsafe_allow_html=True)
