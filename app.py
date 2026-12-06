import os, sqlite3, csv, io, html, re, secrets, hashlib, smtplib, ssl, hmac
try:
    import psycopg
except ImportError:  # SQLite-only local runs do not require the PostgreSQL driver.
    psycopg = None
from pathlib import Path
from email.message import EmailMessage
from functools import wraps
from datetime import datetime, timedelta, timezone
import requests
from dotenv import load_dotenv
from flask import Flask, request, session, redirect, url_for, flash, render_template_string, jsonify, g, Response
from werkzeug.security import generate_password_hash, check_password_hash
from authlib.integrations.flask_client import OAuth
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()
app = Flask(__name__)
# Render terminates HTTPS at its proxy; trust only the single proxy hop.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
APP_ENV = os.getenv("APP_ENV", "development").lower()
SECRET_KEY = os.getenv("SECRET_KEY", "").strip()
if APP_ENV == "production" and not SECRET_KEY:
    raise RuntimeError("Set a strong SECRET_KEY in your hosting environment before production deployment.")
if not SECRET_KEY:
    app.logger.warning("SECRET_KEY is not set; using a temporary key so sessions will reset on restart.")
app.secret_key = SECRET_KEY or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=(APP_ENV == "production"),
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USER).strip()
RESET_CODE_MINUTES = 10
DB_PATH = os.getenv("DATABASE_PATH", "database/minibot.db")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
if APP_ENV == "production" and not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is missing in production. Set DATABASE_URL to your Supabase or Neon PostgreSQL connection string."
    )
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "").strip()
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gemma3:1b")
HTTP = requests.Session()  # Reuse HTTPS connections to reduce connection setup overhead.

# Google OAuth is optional until credentials are configured in .env / Render.
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
oauth = OAuth(app)
GOOGLE_OAUTH_ENABLED = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)
if GOOGLE_OAUTH_ENABLED:
    oauth.register(
        name="google",
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )
else:
    app.logger.info("Google OAuth is disabled until GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are set.")

class HybridRow(dict):
    """Mapping row that supports both row["column"] and row[0] access."""
    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def hybrid_row(cursor):
    names = [column.name for column in cursor.description]
    def make_row(values):
        return HybridRow(zip(names, values))
    return make_row


def db():
    if "db" not in g:
        if DATABASE_URL:
            if psycopg is None:
                raise RuntimeError("PostgreSQL driver missing. Install psycopg[binary] from requirements.txt.")
            connect_kwargs = {"row_factory": hybrid_row, "connect_timeout": 10}
            if "sslmode=" not in DATABASE_URL:
                connect_kwargs["sslmode"] = "require"
            g.db = psycopg.connect(DATABASE_URL, **connect_kwargs)
        else:
            Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
            g.db = sqlite3.connect(DB_PATH)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


def execute(sql, params=()):
    """Run SQL with portable placeholders and exact case-insensitive matching."""
    if DATABASE_URL:
        sql = sql.replace("COLLATE NOCASE", "")
        sql = re.sub(r"(?i)\b(username|email)\s*=\s*\?", r"LOWER(\1) = LOWER(%s)", sql)
        sql = sql.replace("?", "%s")
        return db().execute(sql, params)
    return db().execute(sql, params)

@app.teardown_appcontext
def close_db(error=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()

def init_db():
    if DATABASE_URL:
        statements = [
            "CREATE TABLE IF NOT EXISTS users(id BIGSERIAL PRIMARY KEY, username TEXT NOT NULL, email TEXT NOT NULL, password_hash TEXT, created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP, google_sub TEXT)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_lower ON users(LOWER(username))",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_lower ON users(LOWER(email))",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_sub ON users(google_sub) WHERE google_sub IS NOT NULL",
            "CREATE TABLE IF NOT EXISTS conversations(id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE, title TEXT DEFAULT 'New chat', created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS messages(id BIGSERIAL PRIMARY KEY, conversation_id BIGINT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE, role TEXT CHECK(role IN ('user','assistant')), content TEXT, created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS memories(id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE, fact TEXT, created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS notes(id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE, title TEXT, content TEXT, created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS tasks(id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE, title TEXT, due_date TEXT, done INTEGER DEFAULT 0, created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS settings(user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, provider TEXT DEFAULT 'auto')",
            "CREATE TABLE IF NOT EXISTS password_resets(id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE, code_hash TEXT NOT NULL, expires_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS auth_rate_limits(action TEXT NOT NULL, ip_hash TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL)",
            "CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, id)",
            "CREATE INDEX IF NOT EXISTS idx_conversations_user ON conversations(user_id, updated_at)",
            "CREATE INDEX IF NOT EXISTS idx_resets_user ON password_resets(user_id, created_at)",
        ]
        conn = db()
        for statement in statements:
            conn.execute(statement)
        conn.commit()
        return

    db().executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE, email TEXT UNIQUE COLLATE NOCASE, password_hash TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS conversations(id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, title TEXT DEFAULT 'New chat', created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, conversation_id INTEGER REFERENCES conversations(id) ON DELETE CASCADE, role TEXT CHECK(role IN ('user','assistant')), content TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS memories(id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, fact TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, title TEXT, content TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, title TEXT, due_date TEXT, done INTEGER DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS settings(user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, provider TEXT DEFAULT 'auto');
    CREATE TABLE IF NOT EXISTS password_resets(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, code_hash TEXT NOT NULL, expires_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS auth_rate_limits(action TEXT NOT NULL, ip_hash TEXT NOT NULL, created_at REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, id);
    CREATE INDEX IF NOT EXISTS idx_conversations_user ON conversations(user_id, updated_at);
    CREATE INDEX IF NOT EXISTS idx_resets_user ON password_resets(user_id, created_at);
    """)
    columns = {row["name"] for row in db().execute("PRAGMA table_info(users)").fetchall()}
    if "google_sub" not in columns:
        db().execute("ALTER TABLE users ADD COLUMN google_sub TEXT")
    db().execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_sub ON users(google_sub)")
    db().commit()

with app.app_context():
    try:
        init_db()
    except Exception:
        app.logger.exception("Database initialization failed on startup.")
        raise

def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("uid") or g.user is None:
            session.pop("uid", None)
            if request.path.startswith("/api/") or request.is_json:
                return jsonify(error="Your session expired. Please sign in again."), 401
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper

@app.before_request
def protect_post_requests():
    if request.method == "POST":
        supplied = request.headers.get("X-CSRF-Token") if request.is_json else request.form.get("csrf_token")
        expected = session.get("csrf_token", "")
        if not expected or not supplied or not hmac.compare_digest(str(expected), str(supplied)):
            if request.is_json:
                return jsonify(error="Your session security token expired. Refresh the page and try again."), 400
            flash("Your session expired. Please try again.")
            return redirect(request.referrer or url_for("login"))

@app.after_request
def add_security_headers(response):
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(self), geolocation=()")
    if APP_ENV == "production":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response

@app.before_request
def load_user():
    g.user = None
    if session.get("uid"):
        g.user = execute("SELECT id,username,email FROM users WHERE id=?", (session["uid"],)).fetchone()
        if g.user is None:
            session.pop("uid", None)

BASE = """
<!DOCTYPE html>
<html>
 <head>
  <meta charset="utf-8"/>
  <meta content="width=device-width,initial-scale=1" name="viewport"/>
  <meta name="csrf-token" content="{{csrf_token}}"/>
  <title>
   {{title}} | MiniBot
  </title>
  <style>
   :root {
    --bg: #07101f;
    --panel: #0c1a2e;
    --panel2: #10233d;
    --line: #1b3555;
    --text: #e8f1ff;
    --muted: #91a6c2;
    --blue: #087bff;
    --cyan: #00d9ff;
    --red: #ff7185
}

* {
    box-sizing: border-box
}

body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font: 14px Arial,sans-serif
}

a {
    color: #70b5ff;
    text-decoration: none
}

button {
    cursor: pointer;
    font: inherit
}

.layout {
    display: flex;
    min-height: 100vh
}

.side {
    width: 225px;
    padding: 22px 16px;
    background: #081426;
    border-right: 1px solid var(--line);
    display: flex;
    flex-direction: column;
    gap: 8px
}

.brand {
    font-size: 21px;
    font-weight: bold;
    letter-spacing: 2px;
    margin-bottom: 25px;
    color: white
}

.brand b {
    background: linear-gradient(120deg,var(--blue),var(--cyan));
    padding: 8px 11px;
    border-radius: 9px;
    margin-right: 8px
}

.side a:not(.brand) {
    padding: 11px;
    border-radius: 8px;
    color: #a9bdd5
}

.side a:hover {
    background: var(--panel2)
}

.userbox {
    margin-top: auto;
    border-top: 1px solid var(--line);
    padding-top: 15px;
    color: var(--muted)
}

main {
    flex: 1;
    min-width: 0
}

.top {
    height: 60px;
    border-bottom: 1px solid var(--line);
    padding: 20px 28px;
    color: var(--muted)
}

.page {
    padding: 30px;
    max-width: 1300px;
    margin: auto
}

h1,h2,h3 {
    margin: 5px 0 12px
}

h1 {
    font-size: 30px
}

.muted,small {
    color: var(--muted);
    line-height: 1.6
}

.eyebrow {
    font-size: 10px;
    letter-spacing: 2px;
    color: #6f8bab;
    font-weight: bold
}

.panel,.stat {
    background: var(--panel);
    border: 1px solid var(--line);
    border-radius: 13px;
    padding: 19px
}

.grid {
    display: grid;
    grid-template-columns: repeat(4,1fr);
    gap: 13px
}

.stat strong {
    display: block;
    font-size: 30px;
    margin: 12px 0
}

.row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 13px 0;
    border-bottom: 1px solid var(--line)
}

.row:last-child {
    border: 0
}

.btn {
    border: 0;
    border-radius: 8px;
    padding: 11px 15px;
    background: var(--blue);
    color: white;
    font-weight: bold;
    display: inline-block
}

.btn2 {
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 9px 12px;
    background: var(--panel2);
    color: white
}

.danger {
    background: none;
    border: 0;
    color: var(--red)
}

input,textarea,select {
    width: 100%;
    padding: 12px;
    background: #071426;
    border: 1px solid var(--line);
    border-radius: 8px;
    color: var(--text);
    margin: 6px 0 13px
}

label {
    display: block;
    color: #b4c6dc;
    margin-top: 8px
}

.form {
    max-width: 550px
}

.password-wrap {
    display: flex;
    align-items: stretch;
    gap: 7px;
}
.password-wrap input {
    flex: 1;
    min-width: 0;
}
.password-toggle {
    margin: 6px 0 13px;
    min-width: 64px;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 0 12px;
    color: var(--text);
    background: var(--panel2);
}
.google-btn {
    display: block;
    width: 100%;
    text-align: center;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 11px 15px;
    color: var(--text);
    background: #fff;
    color: #202124;
    font-weight: bold;
    margin-top: 12px;
}
.auth-divider {
    text-align: center;
    color: var(--muted);
    margin: 14px 0 5px;
}

.flash {
    padding: 12px;
    background: var(--panel2);
    border: 1px solid #2b4c75;
    border-radius: 8px;
    margin: 10px 0;
    color: #ffd3da
}

.auth-box {
    width: min(420px,100%)
}

.auth-box .flash {
    margin: 0 0 12px
}

.chatwrap {
    display: grid;
    grid-template-columns: 210px 1fr;
    min-height: 70vh;
    border: 1px solid var(--line);
    border-radius: 12px;
    overflow: hidden;
    background: var(--panel)
}

.chats {
    padding: 12px;
    border-right: 1px solid var(--line)
}

.chats a {
    display: block;
    padding: 10px;
    border-radius: 7px;
    color: var(--muted);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap
}

.chatmain {
    display: flex;
    flex-direction: column;
    min-width: 0
}

.chathead {
    padding: 15px;
    border-bottom: 1px solid var(--line);
    font-weight: bold
}

.messages {
    padding: 20px;
    flex: 1;
    max-height: 60vh;
    overflow: auto;
    display: flex;
    flex-direction: column;
    gap: 15px
}

.msg {
    max-width: 80%
}

.msg.user {
    align-self: flex-end
}

.who {
    font-size: 10px;
    color: var(--muted);
    margin-bottom: 5px
}

.bubble {
    padding: 12px 15px;
    border-radius: 12px;
    background: var(--panel2);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    line-height: 1.6
}

.user .bubble {
    background: #0d4f91
}

.composer {
    display: flex;
    align-items: flex-end;
    gap: 8px;
    padding: 12px;
    border-top: 1px solid var(--line)
}

.composer textarea {
    flex: 1;
    min-width: 0;
    margin: 0;
    resize: vertical
}

.mic-btn {
    min-width: 44px;
    min-height: 44px;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 0 12px;
    background: var(--panel2);
    color: var(--text);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    flex-shrink: 0
}

.mic-btn:hover {
    border-color: var(--blue)
}

.mic-btn.listening {
    background: rgba(255,113,133,0.18);
    border-color: var(--red);
    color: #ffd3da;
    animation: mic-pulse 1.2s ease-in-out infinite
}

@keyframes mic-pulse {
    0%, 100% { box-shadow: 0 0 0 0 rgba(255,113,133,0.45) }
    50% { box-shadow: 0 0 0 6px rgba(255,113,133,0) }
}

.mic-status {
    font-size: 12px;
    color: var(--cyan);
    padding: 0 12px 4px;
    min-height: 18px
}

.mic-status.error {
    color: var(--red)
}

.auth {
    min-height: 100vh;
    display: grid;
    place-items: center;
    padding: 20px
}

.auth .panel {
    width: 100%;
    padding: 30px
}

.note {
    padding: 13px 0;
    border-bottom: 1px solid var(--line)
}

.done {
    text-decoration: line-through;
    color: var(--muted)
}

.hint {
    text-align: center;
    font-size: 11px;
    color: var(--muted);
    padding: 8px
}

@media(max-width: 750px) {
    .layout {
    display: block
}

.side {
    width: 100%;
    display: grid;
    grid-template-columns: repeat(3,1fr);
    padding: 10px
}

.brand {
    grid-column: 1/-1;
    margin: 0
}

.side a:not(.brand) {
    font-size: 12px;
    padding: 8px
}

.userbox {
    grid-column: 1/-1;
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-top: 4px;
    padding-top: 10px
}

.userbox br {
    display: none
}

.page {
    padding: 16px
}

.grid {
    grid-template-columns: repeat(2,1fr)
}

.chatwrap {
    grid-template-columns: 1fr
}

.chats {
    display: none
}

.msg {
    max-width: 95%
}

}
  </style>
 </head>
 <body>
  {% if g.user %}
  <div class="layout">
   <nav class="side">
    <a class="brand" href="/dashboard">
     <b>
      M
     </b>
     MINIBOT
    </a>
    <a href="/dashboard">
     ▦ Dashboard
    </a>
    <a href="/chat">
     ✧ New chat
    </a>
    <a href="/history">
     ◷ History
    </a>
    <a href="/notes">
     ▤ Notes
    </a>
    <a href="/tasks">
     ☑ Tasks
    </a>
    <a href="/memory">
     ◈ Memory
    </a>
    <a href="/settings">
     ⚙ Settings
    </a>
    <a href="/export">
     ⇩ Export chats
    </a>
    <div class="userbox">
     {{g.user.username}}
     <br/>
     <form action="/logout" method="post">
      <input type="hidden" name="csrf_token" value="{{csrf_token}}">
      <button class="btn2">Log out</button>
     </form>
    </div>
   </nav>
   <main>
    <div class="top">
     MINIBOT / PERSONAL WORKSPACE
    </div>
    <section class="page">
     {% for category,message in get_flashed_messages(with_categories=true) %}
     <div class="flash">
      {{message}}
     </div>
     {% endfor %}{{body|safe}}
    </section>
   </main>
  </div>
  {% else %}
  <div class="auth">
   <div class="auth-box">
    {% for category,message in get_flashed_messages(with_categories=true) %}
    <div class="flash">
     {{message}}
    </div>
    {% endfor %}
    {{body|safe}}
   </div>
  </div>
  {% endif %}
  <script>
   const form=document.getElementById('chat-form');
if(form){const input=document.getElementById('chat-input'),box=document.getElementById('messages'),cid=Number(box.dataset.cid);
const micBtn=document.getElementById('mic-btn'),micStatus=document.getElementById('mic-status');
let stopMic=()=>{};
if(micBtn){
const SpeechRecognition=window.SpeechRecognition||window.webkitSpeechRecognition;
let recognition=null,isListening=false,baseText='';
function setMicState(listening,msg,isError){
isListening=listening;
micBtn.classList.toggle('listening',listening);
micBtn.setAttribute('aria-pressed',listening?'true':'false');
micBtn.setAttribute('aria-label',listening?'Stop voice input':'Start voice input');
const lbl=micBtn.querySelector('.mic-label');
if(lbl)lbl.textContent=listening?'Stop':'';
if(micStatus){
micStatus.textContent=msg||'';
micStatus.classList.toggle('error',Boolean(isError));
}
}
stopMic=()=>{if(isListening&&recognition){try{recognition.stop()}catch(_){}}};
if(!SpeechRecognition){
micBtn.addEventListener('click',()=>{
setMicState(false,'Voice input is not supported in this browser. Try Google Chrome on mobile or desktop.',true);
});
}else{
micBtn.addEventListener('click',()=>{
if(isListening&&recognition){recognition.stop();return}
if(!window.isSecureContext){
setMicState(false,'Microphone access requires HTTPS (or localhost).',true);
return;
}
recognition=new SpeechRecognition();
recognition.lang=navigator.language||'en-US';
recognition.continuous=false;
recognition.interimResults=true;
recognition.maxAlternatives=1;
baseText=input.value;
if(baseText&&!/\\s$/.test(baseText))baseText+=' ';
recognition.onstart=()=>setMicState(true,'Listening... speak now, tap Stop when done.',false);
recognition.onresult=event=>{
let transcript='';
for(let i=0;i<event.results.length;i++){transcript+=event.results[i][0].transcript}
input.value=baseText+transcript;
input.scrollTop=input.scrollHeight;
};
recognition.onerror=event=>{
let msg='Could not capture speech. Please try again.';
if(event.error==='not-allowed'||event.error==='service-not-allowed'){
msg='Microphone permission denied. Allow microphone access in browser settings and try again.';
}else if(event.error==='no-speech'){
msg='No speech heard. Tap the mic and try speaking again.';
}else if(event.error==='audio-capture'){
msg='No microphone was found on this device.';
}else if(event.error==='network'){
msg='Voice recognition needs an internet connection in Chrome.';
}else if(event.error==='aborted'){
setMicState(false,'',false);
return;
}
setMicState(false,msg,true);
};
recognition.onend=()=>{
if(isListening){
setMicState(false,input.value.trim()?'Speech added. Edit or press Send.':'',false);
}
recognition=null;
input.focus();
};
try{recognition.start()}catch(_){setMicState(false,'Could not start microphone. Please try again.',true)}
});
}
}
function add(role,text){let wrap=document.createElement('div');
wrap.className='msg '+role;
let who=document.createElement('div');
who.className='who';
who.textContent=role==='user'?'YOU':'MINIBOT';
let bubble=document.createElement('div');
bubble.className='bubble';
bubble.textContent=text;
wrap.append(who,bubble);
box.append(wrap);
box.scrollTop=box.scrollHeight;
return bubble}
async function send(text){if(!text.trim())return;
stopMic();
add('user',text);
input.value='';
input.disabled=true;
let wait=add('assistant','Thinking...');
try{let r=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':document.querySelector('meta[name=csrf-token]').content},body:JSON.stringify({message:text,conversation_id:cid})});
let d=await r.json();
if(!r.ok)throw Error(d.error||'Request failed');
wait.textContent=d.reply;
let s=document.createElement('small');
s.textContent='Source: '+d.provider;
wait.append(s)}catch(e){wait.textContent=e&&e.message?e.message:'MiniBot could not complete that request. Please try again.'}finally{input.disabled=false;
input.focus()}}
form.addEventListener('submit',e=>{e.preventDefault();
send(input.value)});
input.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();
form.requestSubmit()}});
document.querySelectorAll('[data-prompt]').forEach(b=>b.onclick=()=>send(b.dataset.prompt))}
    // Show/hide controls; browser password managers handle saved credential autofill.
    document.querySelectorAll('input[type="password"]').forEach((field) => {
      if (field.dataset.toggleReady) return;
      field.dataset.toggleReady = "1";
      const wrap = document.createElement('div');
      wrap.className = 'password-wrap';
      field.parentNode.insertBefore(wrap, field);
      wrap.appendChild(field);
      const toggle = document.createElement('button');
      toggle.type = 'button';
      toggle.className = 'password-toggle';
      toggle.textContent = 'Show';
      toggle.setAttribute('aria-label', 'Show password');
      toggle.addEventListener('click', () => {
        const visible = field.type === 'password';
        field.type = visible ? 'text' : 'password';
        toggle.textContent = visible ? 'Hide' : 'Show';
        toggle.setAttribute('aria-label', visible ? 'Hide password' : 'Show password');
      });
      wrap.appendChild(toggle);
    });
  </script>
 </body>
</html>
"""

def csrf_value():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token

def render(title, body):
    token = csrf_value()
    hidden = f'<input type="hidden" name="csrf_token" value="{html.escape(token, quote=True)}">'
    body = re.sub(r'(<form\b[^>]*>)', lambda match: match.group(1) + hidden, body, flags=re.IGNORECASE)
    return render_template_string(BASE, title=title, body=body, csrf_token=token)

def send_reset_email(recipient, code):
    if RESEND_API_KEY and RESEND_FROM_EMAIL:
        try:
            response = HTTP.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
                json={
                    "from": RESEND_FROM_EMAIL,
                    "to": [recipient],
                    "subject": "MiniBot password reset code",
                    "text": (f"Your MiniBot password reset code is {code}.\n\n"
                             f"It expires in {RESET_CODE_MINUTES} minutes. If you did not request this, ignore this email."),
                },
                timeout=(5, 12),
            )
            response.raise_for_status()
            return True
        except requests.RequestException:
            app.logger.exception("Password reset email delivery through the configured email API failed.")
            return False
    if not all((SMTP_HOST, SMTP_USER, SMTP_PASSWORD, SMTP_FROM)):
        app.logger.error("Password reset email is not configured; SMTP settings are missing.")
        return False
    msg = EmailMessage()
    msg["Subject"] = "MiniBot password reset code"
    msg["From"] = SMTP_FROM
    msg["To"] = recipient
    msg.set_content(
        f"Your MiniBot password reset code is {code}.\n\n"
        f"It expires in {RESET_CODE_MINUTES} minutes. If you did not request this, ignore this email.\n"
        "MiniBot support will never ask you to share this code."
    )
    try:
        context = ssl.create_default_context()
        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context, timeout=12) as server:
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.send_message(msg)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=12) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.send_message(msg)
        return True
    except (OSError, smtplib.SMTPException):
        app.logger.exception("Password reset email delivery failed.")
        return False

def rate_limited(action, limit, seconds):
    ip = request.remote_addr or "unknown"
    ip_hash = hashlib.sha256((app.secret_key + ip).encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc).timestamp()
    conn = db()
    execute("DELETE FROM auth_rate_limits WHERE created_at < ?", (now - 86400,))
    count = execute(
        "SELECT COUNT(*) FROM auth_rate_limits WHERE action=? AND ip_hash=? AND created_at>?",
        (action, ip_hash, now - seconds),
    ).fetchone()[0]
    execute("INSERT INTO auth_rate_limits(action,ip_hash,created_at) VALUES(?,?,?)", (action, ip_hash, now))
    conn.commit()
    return count >= limit

@app.route("/privacy")
def privacy():
    body = """
    <div class="panel"><p class="eyebrow">MINIBOT</p><h1>Privacy notice</h1>
    <p>MiniBot stores account details, conversations, notes, tasks and saved memories to provide its features. These records are associated with your account.</p>
    <p>When an AI provider is enabled, the message you submit and relevant recent conversation context or saved memories may be sent to that provider to generate a response. The provider processes that information under its own terms and privacy policy.</p>
    <p>MiniBot uses Supabase Postgres for persistent application data and may use an email delivery provider for password recovery. Do not submit passwords, payment credentials, government identifiers or other highly sensitive information to the chatbot.</p>
    <p>You can export conversations and request account deletion from your signed-in workspace. Deletion removes your account and associated application records from the database, subject to technical backup retention by the hosting provider.</p>
    <p>MiniBot is an independent project. Contact the site operator through the contact address published with the service for privacy requests.</p>
    <p class="muted">This notice is a starter disclosure, not legal advice. The operator must add a real contact address and confirm the final provider list before public release.</p>
    <a class="btn2" href="/login">Back</a></div>
    """
    return render("Privacy", body)


@app.route("/terms")
def terms():
    body = """
    <div class="panel"><p class="eyebrow">MINIBOT</p><h1>Terms of use</h1>
    <p>Use MiniBot lawfully and do not attempt to access another person's account, disrupt the service, abuse its AI providers or submit malicious content.</p>
    <p>AI-generated responses can be inaccurate, incomplete or outdated. Verify important information independently. MiniBot is not a substitute for professional medical, legal, financial or safety advice.</p>
    <p>The service is provided on an experimental, free-pilot basis and may be unavailable, changed or discontinued. Do not rely on it as the sole copy of important information.</p>
    <p>You are responsible for the content you submit and for keeping your account credentials secure. The operator may restrict accounts or requests that abuse the service.</p>
    <p class="muted">These starter terms require review and completion by the operator before public release, including operator identity, contact details and applicable governing law.</p>
    <a class="btn2" href="/login">Back</a></div>
    """
    return render("Terms", body)


@app.route("/")
def index():
    return redirect("/dashboard" if (session.get("uid") and g.user) else "/login")

@app.route("/register", methods=["GET","POST"])
def register():
    if g.user:
        return redirect("/dashboard")
    if request.method=="POST":
        if rate_limited("register", 5, 3600):
            flash("Too many registration attempts. Please wait and try again.")
            return redirect(url_for("register"))
        username=request.form.get("username","").strip()
        email=request.form.get("email","").strip().lower()
        password=request.form.get("password","")
        if len(username)<3 or len(username)>40 or len(password)<10 or len(email)>254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            flash("Use a username of 3–40 characters, a valid email and a password of at least 10 characters.")
        else:
            try:
                cur=execute("INSERT INTO users(username,email,password_hash) VALUES(?,?,?) RETURNING id",(username,email,generate_password_hash(password)))
                user_id=cur.fetchone()["id"]
                execute("INSERT INTO settings(user_id,provider) VALUES(?,'auto')",(user_id,))
                db().commit();session.clear();session["uid"]=user_id;session.permanent=True;csrf_value()
                return redirect("/dashboard")
            except Exception as exc:
                db().rollback()
                is_integrity_error = isinstance(exc, sqlite3.IntegrityError) or (psycopg is not None and isinstance(exc, psycopg.IntegrityError))
                if not is_integrity_error:
                    raise
                flash("That username or email is already registered.")
    body = """
        <div class="panel">
         <div class="brand">
          <b>
           M
          </b>
          MINIBOT
         </div>
         <p class="eyebrow">
          CREATE YOUR ACCOUNT
         </p>
         <h1>
          Get started.
         </h1>
         <form method="post">
          <label>
           Username
          </label>
          <input minlength="3" maxlength="40" name="username" autocomplete="username" required=""/>
          <label>
           Email
          </label>
          <input name="email" maxlength="254" autocomplete="email" required="" type="email"/>
          <label>
           Password (10+ characters)
          </label>
          <input minlength="10" name="password" autocomplete="new-password" required="" type="password"/>
          <button class="btn">
           Create account
          </button>
         </form>
         <div class="auth-divider">or</div>
         <a class="google-btn" href="/auth/google">Continue with Google</a>
         <p class="muted">
          Already registered?
          <a href="/login">
           Sign in
          </a>
         </p>
        </div>
    """
    return render("Register",body)

@app.route("/login",methods=["GET","POST"])
def login():
    if g.user:
        return redirect("/dashboard")
    if request.method=="POST":
        if rate_limited("login", 10, 900):
            flash("Too many sign-in attempts. Please wait 15 minutes before trying again.")
            return redirect(url_for("login"))
        identity=request.form.get("identity","").strip()
        user=execute("SELECT * FROM users WHERE username=? COLLATE NOCASE OR email=? COLLATE NOCASE",(identity,identity)).fetchone()
        if user and user["password_hash"] and check_password_hash(user["password_hash"],request.form.get("password","")):
            session.clear();session["uid"]=user["id"];session.permanent=True;csrf_value();return redirect("/dashboard")
        flash("Incorrect email/username or password. If you do not have an account, please register.")
    body = """
        <div class="panel">
         <div class="brand">
          <b>
           M
          </b>
          MINIBOT
         </div>
         <p class="eyebrow">
          PERSONAL AI WORKSPACE
         </p>
         <h1>
          Welcome back.
         </h1>
         <form method="post">
          <label>
           Username or email
          </label>
          <input name="identity" type="text" autocomplete="username" required="" placeholder="Email or username"/>
          <label>
           Password
          </label>
          <input name="password" autocomplete="current-password" required="" type="password"/>
          <button class="btn">
           Sign in
          </button>
         </form>
         <div class="auth-divider">or</div>
         <a class="google-btn" href="/auth/google">Continue with Google</a>
         <p class="muted"><a href="/forgot-password">Forgot password?</a></p>
         <p class="muted">
          New here?
          <a href="/register">Create account</a>
         </p>
         <p class="muted"><a href="/privacy">Privacy</a> · <a href="/terms">Terms</a></p>
        </div>
    """
    return render("Login",body)


@app.route("/auth/google")
def google_login():
    if not GOOGLE_OAUTH_ENABLED:
        app.logger.warning("Google login requested, but GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET are not configured.")
        flash("Google sign-in is not configured yet. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in your environment settings.")
        return redirect(url_for("login"))
    scheme = "https" if APP_ENV == "production" else request.scheme
    redirect_uri = url_for("google_callback", _external=True, _scheme=scheme)
    try:
        return oauth.google.authorize_redirect(redirect_uri)
    except Exception:
        app.logger.exception("Failed to start Google OAuth flow (redirect_uri=%s).", redirect_uri)
        flash("Could not connect to Google sign-in right now. Please try again.")
        return redirect(url_for("login"))


@app.route("/auth/google/callback")
def google_callback():
    if not GOOGLE_OAUTH_ENABLED:
        app.logger.warning("Google callback hit, but GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET are not configured.")
        flash("Google sign-in is not configured yet.")
        return redirect(url_for("login"))
    oauth_error = request.args.get("error")
    if oauth_error:
        app.logger.warning("Google OAuth returned error=%s description=%s", oauth_error, request.args.get("error_description"))
        if oauth_error == "access_denied":
            flash("Google sign-in was cancelled.")
        else:
            flash("Google sign-in failed. Please try again.")
        return redirect(url_for("login"))
    try:
        token = oauth.google.authorize_access_token()
        info = token.get("userinfo") or oauth.google.userinfo()
    except Exception:
        app.logger.exception("Google OAuth token exchange or userinfo lookup failed.")
        flash("Google sign-in could not be completed. Check your Google OAuth settings and try again.")
        return redirect(url_for("login"))

    google_sub = (info.get("sub") or "").strip()
    email = (info.get("email") or "").strip().lower()
    email_verified = info.get("email_verified") is True
    display_name = (info.get("name") or email.split("@")[0] or "Google User").strip()
    if not google_sub or not email or not email_verified:
        app.logger.warning("Google OAuth missing verified email/sub (has_sub=%s, has_email=%s, verified=%s).", bool(google_sub), bool(email), email_verified)
        flash("Google did not provide a verified email address. Use email and password instead.")
        return redirect(url_for("login"))

    conn = db()
    try:
        user = execute("SELECT * FROM users WHERE google_sub=?", (google_sub,)).fetchone()
        if user is None:
            # Link only after Google confirms ownership of this email address.
            user = execute("SELECT * FROM users WHERE email=? COLLATE NOCASE", (email,)).fetchone()
            if user:
                execute("UPDATE users SET google_sub=? WHERE id=?", (google_sub, user["id"]))
            else:
                base = re.sub(r"[^a-zA-Z0-9_.-]", "", display_name.replace(" ", "_"))[:30] or "google_user"
                if len(base) < 3:
                    base = f"{base}_user"
                username = base
                suffix = 1
                while execute("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone():
                    suffix += 1
                    username = f"{base[:34]}_{suffix}"
                cur = execute(
                    "INSERT INTO users(username,email,password_hash,google_sub) VALUES(?,?,NULL,?) RETURNING id",
                    (username, email, google_sub),
                )
                user_id = cur.fetchone()["id"]
                execute("INSERT INTO settings(user_id,provider) VALUES(?,'auto')", (user_id,))
                user = execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            conn.commit()
    except Exception:
        conn.rollback()
        app.logger.exception("Database error while signing in Google user.")
        flash("Could not finish creating or loading your account. Please try again.")
        return redirect(url_for("login"))

    session.clear()
    session["uid"] = user["id"]
    session.permanent = True
    csrf_value()
    return redirect("/dashboard")

@app.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()
    return redirect("/login")

@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        if rate_limited("forgot", 3, 900):
            flash("Please wait before requesting another reset code.")
            return redirect(url_for("forgot_password"))
        email = request.form.get("email", "").strip().lower()
        user = execute("SELECT id,email FROM users WHERE email=? COLLATE NOCASE", (email,)).fetchone()
        # Same response for existing and non-existing accounts prevents email discovery.
        if user:
            code = f"{secrets.randbelow(1000000):06d}"
            now = datetime.now(timezone.utc)
            expires = (now + timedelta(minutes=RESET_CODE_MINUTES)).isoformat()
            execute("UPDATE password_resets SET used=1 WHERE user_id=? AND used=0", (user["id"],))
            execute(
                "INSERT INTO password_resets(user_id,code_hash,expires_at,created_at) VALUES(?,?,?,?)",
                (user["id"], generate_password_hash(code), expires, now.isoformat()),
            )
            db().commit()
            send_reset_email(user["email"], code)
        flash("If an account exists for that email and email delivery is configured, a reset code will be sent.")
        return redirect(url_for("reset_password", email=email))
    body = """
      <div class="panel"><div class="brand"><b>M</b> MINIBOT</div>
      <p class="eyebrow">ACCOUNT RECOVERY</p><h1>Forgot password?</h1>
      <p class="muted">Enter the email address registered to your MiniBot account.</p>
      <form method="post"><label>Email address</label><input name="email" type="email" autocomplete="email" required maxlength="254" />
      <button class="btn">Send reset code</button></form>
      <p class="muted"><a href="/login">Back to sign in</a></p></div>
    """
    return render("Forgot password", body)

@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    email = request.values.get("email", "").strip().lower()
    if request.method == "POST":
        if rate_limited("reset", 8, 900):
            flash("Too many reset attempts. Please wait and try again.")
            return redirect(url_for("reset_password", email=email))
        code = request.form.get("code", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if len(password) < 10 or password != confirm:
            flash("Use a password of at least 10 characters and make sure both entries match.")
            return redirect(url_for("reset_password", email=email))
        user = execute("SELECT id FROM users WHERE email=? COLLATE NOCASE", (email,)).fetchone()
        reset = execute(
            "SELECT * FROM password_resets WHERE user_id=? AND used=0 ORDER BY id DESC LIMIT 1",
            (user["id"],),
        ).fetchone() if user else None
        now = datetime.now(timezone.utc)
        valid = False
        if reset and reset["attempts"] < 5:
            try:
                valid = datetime.fromisoformat(reset["expires_at"]) > now and check_password_hash(reset["code_hash"], code)
            except (ValueError, TypeError):
                valid = False
        if not valid:
            if reset:
                execute("UPDATE password_resets SET attempts=attempts+1 WHERE id=?", (reset["id"],))
                db().commit()
            flash("That reset code is invalid or expired. Request a new code and try again.")
            return redirect(url_for("reset_password", email=email))
        execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(password), user["id"]))
        execute("UPDATE password_resets SET used=1 WHERE user_id=?", (user["id"],))
        db().commit()
        session.clear()
        flash("Your password has been reset. Please sign in with your new password.")
        return redirect(url_for("login"))
    body = f"""
      <div class="panel"><div class="brand"><b>M</b> MINIBOT</div>
      <p class="eyebrow">SECURE PASSWORD RESET</p><h1>Enter your code</h1>
      <p class="muted">Enter the six-digit code sent to your registered email, then choose a new password.</p>
      <form method="post"><input type="hidden" name="email" value="{html.escape(email, quote=True)}" />
      <label>Six-digit code</label><input name="code" inputmode="numeric" pattern="[0-9]{{6}}" minlength="6" maxlength="6" required autocomplete="one-time-code" />
      <label>New password (10+ characters)</label><input name="password" type="password" minlength="10" required autocomplete="new-password" />
      <label>Confirm new password</label><input name="confirm_password" type="password" minlength="10" required autocomplete="new-password" />
      <button class="btn">Reset password</button></form>
      <p class="muted"><a href="/forgot-password">Request another code</a> · <a href="/login">Sign in</a></p></div>
    """
    return render("Reset password", body)

@app.route("/dashboard")
@login_required
def dashboard():
    uid=session["uid"]
    counts=[
      execute("SELECT COUNT(*) FROM conversations WHERE user_id=?",(uid,)).fetchone()[0],
      execute("SELECT COUNT(*) FROM messages m JOIN conversations c ON c.id=m.conversation_id WHERE c.user_id=?",(uid,)).fetchone()[0],
      execute("SELECT COUNT(*) FROM notes WHERE user_id=?",(uid,)).fetchone()[0],
      execute("SELECT COUNT(*) FROM tasks WHERE user_id=? AND done=0",(uid,)).fetchone()[0]]
    labels=["CONVERSATIONS","MESSAGES","NOTES","OPEN TASKS"]
    stats = f"""
        {"".join(f"""<div class="stat">
 <small>
  {a}
 </small>
 <strong>
  {b}
 </strong>
</div>""" for a,b in zip(labels,counts))}
    """
    body = f"""
        <p class="eyebrow">
         OVERVIEW
        </p>
        <h1>
         Your workspace.
        </h1>
        <p class="muted">
         Welcome back, {html.escape(g.user["username"])}. Your assistant and productivity tools are ready.
        </p>
        <div class="grid">
         {stats}
        </div>
        <div class="panel" style="margin-top:18px">
         <h2>
          One workspace. Many possibilities.
         </h2>
         <p class="muted">
          Chat, save ideas, manage tasks and build a personal memory for MiniBot.
         </p>
         <a class="btn" href="/chat">
          Start chatting →
         </a>
        </div>
    """
    return render("Dashboard",body)

def owned_chat(cid):
    return execute("SELECT * FROM conversations WHERE id=? AND user_id=?",(cid,session["uid"])).fetchone()

@app.route("/chat")
@login_required
def chat():
    cid=request.args.get("id",type=int)
    conv=owned_chat(cid) if cid else None
    if not conv:
        cur=execute("INSERT INTO conversations(user_id,title) VALUES(?,'New chat') RETURNING id",(session["uid"],));new_id=cur.fetchone()["id"];db().commit()
        return redirect(url_for("chat",id=new_id))
    chats=execute("SELECT * FROM conversations WHERE user_id=? ORDER BY updated_at DESC",(session["uid"],)).fetchall()
    msgs=execute("SELECT * FROM messages WHERE conversation_id=? ORDER BY id",(cid,)).fetchall()
    links = f"""
        {"".join(f"""<a href="/chat?id={c["id"]}">
 {html.escape(c["title"])}
</a>""" for c in chats)}
    """
    if msgs:
        rendered = "".join(f"""<div class="msg {m["role"]}">
 <div class="who">
  {"YOU" if m["role"]=="user" else "MINIBOT"}
 </div>
 <div class="bubble">
  {html.escape(m["content"])}
 </div>
</div>""" for m in msgs)
    else:
        rendered = """
        <div class="panel">
         <h2>
          How can I help?
         </h2>
         <p class="muted">
          Ask a question, plan a task or explore an idea.
         </p>
         <button class="btn2" data-prompt="Help me plan my day">
          Plan my day
         </button>
         <button class="btn2" data-prompt="What can you do?">
          What can you do?
         </button>
        </div>
    """
    body = f"""
        <div class="chatwrap">
         <aside class="chats">
          <b>
           Conversations
          </b>
          <p>
           <a href="/chat">
            ＋ New chat
           </a>
          </p>
          {links}
         </aside>
         <div class="chatmain">
          <div class="chathead">
           {html.escape(conv["title"])}
          </div>
          <div class="messages" data-cid="{cid}" id="messages">
           {rendered}
          </div>
          <form class="composer" id="chat-form">
           <textarea id="chat-input" maxlength="5000" placeholder="Message MiniBot..." required="" rows="2"></textarea>
           <button aria-label="Start voice input" aria-pressed="false" class="mic-btn" id="mic-btn" title="Speak to type" type="button">
            <svg aria-hidden="true" fill="none" height="18" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="2" viewBox="0 0 24 24" width="18"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"></path><path d="M19 10v2a7 7 0 0 1-14 0v-2"></path><line x1="12" x2="12" y1="19" y2="22"></line></svg>
            <span class="mic-label"></span>
           </button>
           <button class="btn">
            Send
           </button>
          </form>
          <div aria-live="polite" class="mic-status" id="mic-status" role="status"></div>
          <div class="hint">
           Enter to send · Shift + Enter for a new line
          </div>
         </div>
        </div>
    """
    return render("Chat",body)

def memories(uid):
    return execute("SELECT * FROM memories WHERE user_id=? ORDER BY id DESC LIMIT 30",(uid,)).fetchall()

def generate_reply(message, history, provider):
    facts = memories(session["uid"])
    context = "\nUser facts: " + "; ".join(x["fact"] for x in facts) if facts else ""
    system = (
        "You are MiniBot, a helpful and honest personal assistant. "
        "Be concise, practical, and clear. Answer directly. Do not claim actions you did not perform."
        + context
    )

    # Gemini is attempted first in auto mode, or exclusively in Gemini mode.
    if provider in ("auto", "gemini"):
        if GEMINI_KEY:
            contents = []
            for item in history[-6:]:
                contents.append({
                    "role": "user" if item["role"] == "user" else "model",
                    "parts": [{"text": item["content"]}],
                })
            contents.append({
                "role": "user",
                "parts": [{"text": system + "\n\n" + message}],
            })

            url = (
                "https://generativelanguage.googleapis.com/v1beta/"
                f"models/{GEMINI_MODEL}:generateContent"
            )
            try:
                response = HTTP.post(
                    url,
                    headers={"x-goog-api-key": GEMINI_KEY},
                    json={
                        "contents": contents,
                        "generationConfig": {
                            "temperature": 0.7,
                            "maxOutputTokens": 450,
                        },
                    },
                    timeout=(5, 22),
                )

                if response.status_code == 401:
                    if provider == "gemini":
                        return (
                            "Gemini could not authenticate this API key. "
                            "Check that the replacement key in your .env file is complete "
                            "and belongs to a Google AI Studio project with Gemini API access.",
                            "Gemini connection issue",
                        )
                elif response.status_code == 403:
                    if provider == "gemini":
                        return (
                            "Gemini access was denied. Check the API key restrictions "
                            "and whether the Gemini API is enabled for its project.",
                            "Gemini connection issue",
                        )
                elif response.status_code == 404:
                    if provider == "gemini":
                        return (
                            "The configured Gemini model was not found. Check GEMINI_MODEL "
                            "in your .env file.",
                            "Gemini configuration issue",
                        )
                elif response.status_code == 429:
                    if provider == "gemini":
                        return (
                            "Gemini's request quota or rate limit has been reached. "
                            "Please wait and try again.",
                            "Gemini quota",
                        )
                else:
                    response.raise_for_status()

                if response.ok:
                    payload = response.json()
                    answer = payload["candidates"][0]["content"]["parts"][0]["text"]
                    return answer, "Gemini"

            except requests.Timeout:
                if provider == "gemini":
                    return (
                        "Gemini took too long to respond. Please try again.",
                        "Gemini connection issue",
                    )
            except requests.RequestException:
                if provider == "gemini":
                    return (
                        "MiniBot could not reach Gemini. Check your internet connection "
                        "and try again.",
                        "Gemini connection issue",
                    )
            except (KeyError, IndexError, TypeError, ValueError):
                if provider == "gemini":
                    return (
                        "Gemini returned an unexpected response. Please try again.",
                        "Gemini response issue",
                    )
        elif provider == "gemini":
            return (
                "Gemini API key is not configured. Add GEMINI_API_KEY to your local .env file.",
                "Gemini configuration issue",
            )

    # Ollama is optional. Never expose local connection details to the user.
    if provider in ("auto", "ollama"):
        messages = [{"role": "system", "content": system}]
        messages += [
            {"role": item["role"], "content": item["content"]}
            for item in history[-6:]
        ]
        messages.append({"role": "user", "content": message})
        try:
            response = HTTP.post(
                OLLAMA_URL + "/api/chat",
                json={
                    "model": OLLAMA_MODEL,
                    "messages": messages,
                    "stream": False,
                },
                timeout=(3, 30),
            )
            response.raise_for_status()
            return response.json()["message"]["content"], "Ollama"
        except (requests.RequestException, KeyError, TypeError, ValueError):
            if provider == "ollama":
                return (
                    "Ollama is unavailable. Start Ollama and make sure the configured "
                    "model is installed, or select Gemini in Settings.",
                    "Ollama unavailable",
                )

    # Basic offline responses remain available, without printing provider errors.
    text = message.lower().strip()
    if text.startswith(("hello", "hi", "hey")):
        answer = f"Hello, {g.user['username']}! What can I help you with?"
    elif "what can you do" in text:
        answer = (
            "I can chat with configured AI providers, save memories, manage notes "
            "and tasks, and export conversations."
        )
    elif "what do you remember" in text:
        answer = "I remember:\n" + (
            "\n".join("• " + item["fact"] for item in facts)
            if facts
            else "Nothing yet. Say 'remember that ...' or add facts on the Memory page."
        )
    elif "time" in text:
        answer = "Server time: " + datetime.now().strftime("%H:%M:%S")
    elif "date" in text:
        answer = "Today's date: " + datetime.now().strftime("%d %B %Y")
    else:
        answer = (
            "My AI service is not connected right now. Open Settings and select Gemini, "
            "then check your Gemini API configuration."
        )
    return answer, "Basic offline mode"

@app.route("/api/chat",methods=["POST"])
@login_required
def api_chat():
    if rate_limited("chat", 20, 60):
        return jsonify(error="Too many messages in a short period. Please wait a minute and try again."), 429
    data=request.get_json(silent=True) or {}
    message=(data.get("message") or "").strip()
    cid=data.get("conversation_id")
    if not message or len(message)>5000: return jsonify(error="Message must be 1–5000 characters."),400
    conv=owned_chat(cid) if cid else None
    if not conv:
        cur=execute("INSERT INTO conversations(user_id,title) VALUES(?,?) RETURNING id",(session["uid"],message[:45]));cid=cur.fetchone()["id"];db().commit()
    history=[dict(x) for x in execute("SELECT role,content FROM messages WHERE conversation_id=? ORDER BY id",(cid,)).fetchall()]
    execute("INSERT INTO messages(conversation_id,role,content) VALUES(?,'user',?)",(cid,message));db().commit()
    if message.lower().startswith("remember that "):
        fact=message[14:].strip()
        if fact:
            execute("INSERT INTO memories(user_id,fact) VALUES(?,?)",(session["uid"],fact));db().commit()
            answer="Saved to your memory: "+fact;source="MiniBot memory"
        else: answer="Tell me what you want me to remember.";source="MiniBot"
    else:
        setting=execute("SELECT provider FROM settings WHERE user_id=?",(session["uid"],)).fetchone()
        answer,source=generate_reply(message,history,setting["provider"] if setting else "auto")
    execute("INSERT INTO messages(conversation_id,role,content) VALUES(?,'assistant',?)",(cid,answer))
    execute("UPDATE conversations SET updated_at=CURRENT_TIMESTAMP WHERE id=?",(cid,));db().commit()
    return jsonify(reply=answer,provider=source,conversation_id=cid)

@app.route("/history")
@login_required
def history():
    rows=execute("SELECT * FROM conversations WHERE user_id=? ORDER BY updated_at DESC",(session["uid"],)).fetchall()
    body = f"""
        <h1>
         Conversation history
        </h1>
        <div class="panel">
         {"".join(f"""<div class="row">
 <div>
  <b>
   {html.escape(c["title"])}
  </b>
  <br/>
  <small>
   {c["updated_at"]}
  </small>
 </div>
 <a href="/chat?id={c["id"]}">
  Open →
 </a>
 <form action="/history/delete/{c["id"]}" method="post">
  <button class="danger">
   Delete
  </button>
 </form>
</div>""" for c in rows) or '<p class="muted">No chats yet.</p>'}
        </div>
    """
    return render("History",body)

@app.route("/history/delete/<int:cid>",methods=["POST"])
@login_required
def delete_chat(cid):
    execute("DELETE FROM conversations WHERE id=? AND user_id=?",(cid,session["uid"]));db().commit();return redirect("/history")

@app.route("/notes",methods=["GET","POST"])
@login_required
def notes():
    if request.method=="POST":
        title=request.form.get("title","").strip();content=request.form.get("content","").strip()
        if title: execute("INSERT INTO notes(user_id,title,content) VALUES(?,?,?)",(session["uid"],title,content));db().commit()
        return redirect("/notes")
    rows=execute("SELECT * FROM notes WHERE user_id=? ORDER BY id DESC",(session["uid"],)).fetchall()
    cards = f"""
        {"".join(f"""<div class="note">
 <b>
  {html.escape(n["title"])}
 </b>
 <p>
  {html.escape(n["content"])}
 </p>
 <form action="/notes/delete/{n["id"]}" method="post">
  <button class="danger">
   Delete
  </button>
 </form>
</div>""" for n in rows)}
    """
    body = f"""
        <h1>
         My notes
        </h1>
        <div class="panel form">
         <form method="post">
          <label>
           Title
          </label>
          <input name="title" required=""/>
          <label>
           Content
          </label>
          <textarea name="content" rows="4"></textarea>
          <button class="btn">
           Save note
          </button>
         </form>
        </div>
        <div class="panel" style="margin-top:15px">
         {cards or '<p class="muted">No notes yet.</p>'}
        </div>
    """
    return render("Notes",body)

@app.route("/notes/delete/<int:nid>",methods=["POST"])
@login_required
def delete_note(nid):
    execute("DELETE FROM notes WHERE id=? AND user_id=?",(nid,session["uid"]));db().commit();return redirect("/notes")

@app.route("/tasks",methods=["GET","POST"])
@login_required
def tasks():
    if request.method=="POST":
        title=request.form.get("title","").strip();due=request.form.get("due_date") or None
        if title: execute("INSERT INTO tasks(user_id,title,due_date) VALUES(?,?,?)",(session["uid"],title,due));db().commit()
        return redirect("/tasks")
    rows=execute("SELECT * FROM tasks WHERE user_id=? ORDER BY done,id DESC",(session["uid"],)).fetchall()
    items = f"""
        {"".join(f"""<div class="row">
 <div class="{"done" if t["done"] else ""}">
  <b>
   {html.escape(t["title"])}
  </b>
  <br/>
  <small>
   {("Due "+t["due_date"]) if t["due_date"] else "No due date"}
  </small>
 </div>
 <form action="/tasks/toggle/{t["id"]}" method="post">
  <button class="btn2">
   {"Reopen" if t["done"] else "Complete"}
  </button>
 </form>
 <form action="/tasks/delete/{t["id"]}" method="post">
  <button class="danger">
   Delete
  </button>
 </form>
</div>""" for t in rows)}
    """
    body = f"""
        <h1>
         Task manager
        </h1>
        <div class="panel">
         <form method="post">
          <input name="title" placeholder="What needs to get done?" required=""/>
          <label>
           Due date (optional)
          </label>
          <input name="due_date" type="date"/>
          <button class="btn">
           Add task
          </button>
         </form>
        </div>
        <div class="panel" style="margin-top:15px">
         {items or '<p class="muted">No tasks yet.</p>'}
        </div>
    """
    return render("Tasks",body)

@app.route("/tasks/toggle/<int:tid>",methods=["POST"])
@login_required
def toggle_task(tid):
    execute("UPDATE tasks SET done=1-done WHERE id=? AND user_id=?",(tid,session["uid"]));db().commit();return redirect("/tasks")

@app.route("/tasks/delete/<int:tid>",methods=["POST"])
@login_required
def delete_task(tid):
    execute("DELETE FROM tasks WHERE id=? AND user_id=?",(tid,session["uid"]));db().commit();return redirect("/tasks")

@app.route("/memory",methods=["GET","POST"])
@login_required
def memory():
    if request.method=="POST":
        fact=request.form.get("fact","").strip()
        if fact: execute("INSERT INTO memories(user_id,fact) VALUES(?,?)",(session["uid"],fact));db().commit()
        return redirect("/memory")
    rows=memories(session["uid"])
    items = f"""
        {"".join(f"""<div class="row">
 <div>
  {html.escape(m["fact"])}
  <br/>
  <small>
   {m["created_at"]}
  </small>
 </div>
 <form action="/memory/delete/{m["id"]}" method="post">
  <button class="danger">
   Delete
  </button>
 </form>
</div>""" for m in rows)}
    """
    body = f"""
        <h1>
         MiniBot memory
        </h1>
        <p class="muted">
         Only save facts you choose to remember. These facts are private to your account and can be deleted here. When Gemini is selected, saved facts may be included in requests to Google to personalize replies.
        </p>
        <div class="panel">
         <form method="post">
          <input maxlength="500" name="fact" placeholder="For example: I am learning Python" required=""/>
          <button class="btn">
           Save memory
          </button>
         </form>
        </div>
        <div class="panel" style="margin-top:15px">
         {items or '<p class="muted">No memories saved yet.</p>'}
        </div>
    """
    return render("Memory",body)

@app.route("/memory/delete/<int:mid>",methods=["POST"])
@login_required
def delete_memory(mid):
    execute("DELETE FROM memories WHERE id=? AND user_id=?",(mid,session["uid"]));db().commit();return redirect("/memory")

@app.route("/account/delete", methods=["POST"])
@login_required
def delete_account():
    if request.form.get("confirm_delete", "").strip() != "DELETE":
        flash("Type DELETE exactly to confirm account deletion.")
        return redirect(url_for("settings"))
    execute("DELETE FROM users WHERE id=?", (session["uid"],))
    db().commit()
    session.clear()
    flash("Your MiniBot account and associated application data have been deleted.")
    return redirect(url_for("login"))


@app.route("/settings",methods=["GET","POST"])
@login_required
def settings():
    if request.method=="POST":
        provider=request.form.get("provider","auto")
        if provider not in ("auto","gemini","ollama","offline"): provider="auto"
        execute("INSERT INTO settings(user_id,provider) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET provider=excluded.provider",(session["uid"],provider));db().commit()
        flash("Provider preference saved.")
    row=execute("SELECT provider FROM settings WHERE user_id=?",(session["uid"],)).fetchone()
    current=row["provider"] if row else "auto"
    choices=[("auto","Auto: Gemini → Ollama → offline"),("gemini","Gemini API only"),("ollama","Local Ollama only"),("offline","Basic offline mode")]
    opts = f"""
        {"".join(f"""<option {"selected" if current==v else ""} value="{v}">
 {label}
</option>""" for v,label in choices)}
    """
    body = f"""
        <h1>
         AI settings
        </h1>
        <div class="panel form">
         <p class="muted">
          Auto mode uses configured free services only; it does not call paid APIs.
         </p>
         <form method="post">
          <label>
           Response provider
          </label>
          <select name="provider">
           {opts}
          </select>
          <button class="btn">
           Save settings
          </button>
         </form>
         <p class="muted">
          Gemini has quotas and provider data-handling terms. Ollama runs locally and requires a downloaded model.
         </p>
        </div>
        <div class="panel form" style="margin-top:15px">
         <h2>Delete account</h2>
         <p class="muted">This permanently deletes your account, conversations, notes, tasks and saved memories. Export anything you need first.</p>
         <form action="/account/delete" method="post" onsubmit="return confirm('Permanently delete your MiniBot account and data?')">
          <label>Type DELETE to confirm</label><input name="confirm_delete" required autocomplete="off" />
          <button class="danger">Delete my account</button>
         </form>
        </div>
        <p class="muted"><a href="/privacy">Privacy notice</a> · <a href="/terms">Terms of use</a></p>
    """
    return render("Settings",body)

@app.route("/export")
@login_required
def export():
    rows=execute("SELECT c.title,m.role,m.content,m.created_at FROM messages m JOIN conversations c ON c.id=m.conversation_id WHERE c.user_id=? ORDER BY c.id,m.id",(session["uid"],)).fetchall()
    out=io.StringIO();writer=csv.writer(out);writer.writerow(["Conversation","Role","Message","Created"]);writer.writerows([tuple(r.values()) if isinstance(r, HybridRow) else tuple(r) for r in rows])
    return Response("\ufeff"+out.getvalue(),mimetype="text/csv",headers={"Content-Disposition":"attachment; filename=minibot_conversations.csv"})

if __name__=="__main__":
    app.run(debug=(APP_ENV != "production" and os.getenv("FLASK_DEBUG", "0") == "1"), use_reloader=(APP_ENV != "production"))
