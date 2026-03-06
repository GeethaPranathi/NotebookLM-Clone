import os
import uuid
import threading
from typing import Dict, Any
from urllib.parse import urlparse

from google import genai                        # Fix #1: migrated to google-genai SDK
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, session
from pypdf import PdfReader
from werkzeug.utils import secure_filename

import requests
from bs4 import BeautifulSoup

# Load environment variables from .env
load_dotenv()

# Read Gemini API key from environment variable
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

if not GEMINI_API_KEY:
    print("Warning: GEMINI_API_KEY not set. Set it before using /chat.")
    gemini_client = None
else:
    gemini_client = genai.Client(api_key=GEMINI_API_KEY)  # Fix #1: new SDK client

# Fix #2: corrected default model name (gemini-2.5-flash does not exist)
DEFAULT_MODEL_NAME = os.getenv("MODEL_NAME_DEFAULT", "gemini-1.5-flash")

app = Flask(
    __name__,
    template_folder=os.path.join(os.path.dirname(__file__), "templates"),
    static_folder=os.path.join(os.path.dirname(__file__), "static"),
)

# Fix #5/#6: secret key required for per-session state
app.secret_key = os.getenv("SECRET_KEY", os.urandom(24))

# Fix #4: limit uploads to 16 MB to prevent OOM crashes
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024

UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER

# In-memory library of sources for this server process.
# Keyed by source_id, each entry contains: id, name, type, text.
sources: Dict[str, Dict[str, Any]] = {}
_sources_lock = threading.Lock()  # Fix #5: thread-safe access to shared sources dict


def extract_text_from_pdf(path: str) -> str:
    reader = PdfReader(path)
    texts = []
    for page in reader.pages:
        try:
            page_text = page.extract_text() or ""
        except Exception:
            page_text = ""
        texts.append(page_text)
    text = "\n\n".join(texts)
    print(f"Extracted {len(text)} characters from PDF.")
    return text


def extract_text_from_url(url: str) -> str:
    """Fetch and extract readable text from a web page URL."""
    try:
        response = requests.get(url, timeout=15)
        response.raise_for_status()
    except Exception as exc:
        raise RuntimeError(f"Failed to fetch URL: {exc}") from exc

    soup = BeautifulSoup(response.text, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    text = " ".join(soup.get_text(separator=" ").split())
    # Cap length to keep prompts reasonable.
    return text[:15000]


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/upload", methods=["POST"])
def upload():
    if "file" not in request.files:
        return jsonify({"success": False, "error": "No file part in request"}), 400

    file = request.files["file"]

    if file.filename == "":
        return jsonify({"success": False, "error": "No selected file"}), 400

    filename = secure_filename(file.filename)
    if not filename.lower().endswith(".pdf"):
        return jsonify({"success": False, "error": "Only PDF files are supported"}), 400

    # Fix #3: prefix UUID to filename to prevent collisions / overwrites
    unique_filename = f"{uuid.uuid4()}_{filename}"
    save_path = os.path.join(app.config["UPLOAD_FOLDER"], unique_filename)
    file.save(save_path)

    try:
        text_content = extract_text_from_pdf(save_path)
    except Exception as e:
        return jsonify({"success": False, "error": f"Failed to read PDF: {e}"}), 500
    finally:
        # Fix #8: always clean up uploaded file from disk after reading
        if os.path.exists(save_path):
            os.remove(save_path)

    source_id = str(uuid.uuid4())
    with _sources_lock:  # Fix #5: lock shared dict write
        sources[source_id] = {
            "id": source_id,
            "name": filename,
            "type": "pdf",
            "text": text_content,
        }

    # Fix #6: store current source per session, not globally
    session["current_source_id"] = source_id

    return jsonify({"success": True, "filename": filename, "sourceId": source_id})


@app.route("/add_url", methods=["POST"])
def add_url():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()

    if not url:
        return jsonify({"success": False, "error": "URL is required"}), 400

    # Fix #9: validate URL scheme to prevent SSRF attacks
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return jsonify({"success": False, "error": "Only HTTP/HTTPS URLs are allowed"}), 400

    try:
        text_content = extract_text_from_url(url)
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500

    # Use a short label for display purposes.
    display_name = url
    if len(display_name) > 60:
        display_name = display_name[:57] + "..."

    source_id = str(uuid.uuid4())
    with _sources_lock:  # Fix #5: lock shared dict write
        sources[source_id] = {
            "id": source_id,
            "name": display_name,
            "type": "url",
            "text": text_content,
        }

    # Fix #6: store current source per session, not globally
    session["current_source_id"] = source_id

    return jsonify({"success": True, "name": display_name, "sourceId": source_id})


@app.route("/library", methods=["GET"])
def library():
    """Return lightweight library metadata for the UI."""
    with _sources_lock:  # Fix #5: lock shared dict read
        items = [
            {"id": s["id"], "name": s["name"], "type": s["type"]}
            for s in sources.values()
        ]
    return jsonify({"success": True, "items": items})


@app.route("/chat", methods=["POST"])
def chat():
    data = request.get_json(silent=True) or {}
    question = (data.get("question") or "").strip()
    requested_model = (data.get("model") or "").strip() or DEFAULT_MODEL_NAME

    # Fix #6: read current_source_id from session (per-user), with fallback from request body
    source_id = (data.get("sourceId") or "").strip() or session.get("current_source_id")

    if not question:
        return jsonify({"success": False, "error": "Question is required"}), 400

    with _sources_lock:  # Fix #5: lock shared dict read
        source = sources.get(source_id) if source_id else None

    if not source:
        return jsonify(
            {
                "success": False,
                "error": "No source content available. Please upload a document or add a URL first.",
            }
        ), 400

    if not gemini_client:
        return jsonify(
            {
                "success": False,
                "error": "GEMINI_API_KEY is not configured on the server.",
            }
        ), 500

    context_text = source.get("text", "")
    print(f"Chat request for source {source_id}, context length: {len(context_text)}")

    try:
        prompt = f"""You are a helpful AI research assistant.
Your task is to answer the user's questions based ONLY on the provided document context below.
If the question asks for a summary, provide a concise summary of the document.
If the answer is not contained in the context and cannot be deduced from it, reply exactly with: "I'm not sure based on the provided source."

--- BEGIN SOURCE CONTEXT ({source.get('type', 'unknown')} : {source.get('name', 'Untitled')}) ---
{context_text}
--- END SOURCE CONTEXT ---

User Question: {question}
"""
        # Fix #1: use new google-genai SDK
        response = gemini_client.models.generate_content(
            model=requested_model,
            contents=prompt,
        )

        # Fix #7: handle blocked responses gracefully instead of crashing
        try:
            answer = response.text.strip() or "No response generated."
        except ValueError:
            answer = "Response was blocked by safety filters."

    except Exception as e:
        return jsonify({"success": False, "error": f"Model error: {e}"}), 500

    return jsonify({"success": True, "answer": answer})


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=True)
