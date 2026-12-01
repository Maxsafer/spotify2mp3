from flask import Flask, request, jsonify, render_template
import csv
import io
import subprocess
import sys
import threading
import time
import os
import re

app = Flask(__name__)

# --- Configuration ---
MUSIC_FOLDER = "./songs"
LOG_FILE = os.path.join(MUSIC_FOLDER, "songsLog.csv")
MAIN_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")

# The download that is running (or last ran). Only one runs at a time.
job = {"proc": None, "started": None, "finished": None}
job_lock = threading.Lock()

def extract_playlist_id(input_str):
    """
    Extracts the playlist ID from a Spotify URL.
    If the input_str is already just an ID, returns it.
    """
    match = re.search(r'playlist/([a-zA-Z0-9]+)', input_str)
    if match:
        return match.group(1)
    return input_str.strip()

def read_log():
    """Returns the rows of songsLog.csv written so far, as dicts."""
    try:
        with open(LOG_FILE, "r", encoding="utf-8-sig", newline="") as f:
            text = f.read()
    except FileNotFoundError:
        return []
    # Ignore a row that main.py may be halfway through writing
    text = text[: text.rfind("\n") + 1]
    return list(csv.DictReader(io.StringIO(text)))

# --- Flask Endpoints ---
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/download_item", methods=["POST"])
def download_item():
    data = request.get_json(silent=True) or {}
    mode = data.get("mode")
    query = (data.get("query") or "").strip()
    try:
        maxfilesize = int(data.get("maxfilesize") or 20)
        retries = int(data.get("retries") if data.get("retries") not in (None, "") else 3)
    except (TypeError, ValueError):
        return jsonify({"error": "Max file size and retries must be numbers."}), 400

    highquality = data.get("highquality") is True

    if not query:
        return jsonify({"error": "Query is empty."}), 400

    # Arguments are passed as a list (no shell), using "--flag=value" so a
    # song name that starts with "-" isn't mistaken for an option.
    if mode == "song":
        # Multiple songs (one per line) are sent to main.py comma separated
        target = [f"--songs={query.replace(chr(10), ',')}"]
    elif mode == "playlist":
        target = [f"--playlist={extract_playlist_id(query)}"]
    else:
        return jsonify({"error": "Invalid mode."}), 400

    with job_lock:
        if job["proc"] is not None and job["proc"].poll() is None:
            return jsonify({"error": "A download is already running."}), 409
        try:
            os.makedirs(MUSIC_FOLDER, exist_ok=True)
            open(LOG_FILE, "w", encoding="utf-8").close()  # start a fresh log
        except Exception as e:
            return jsonify({"error": f"Error clearing log file: {e}"}), 500
        try:
            job["proc"] = subprocess.Popen([
                sys.executable, MAIN_SCRIPT, *target,
                f"--folder={MUSIC_FOLDER}",
                f"--maxfilesize={maxfilesize}",
                f"--retries={retries}",
                *(["--highquality"] if highquality else []),
            ])
        except Exception as e:
            return jsonify({"error": f"Error starting the download: {e}"}), 500
        job["started"] = time.time()
        job["finished"] = None

    return jsonify({"started": True})

@app.route("/progress")
def progress():
    proc = job["proc"]
    if proc is None:
        return jsonify({"state": "idle"})

    exit_code = proc.poll()
    if exit_code is not None and job["finished"] is None:
        job["finished"] = time.time()

    rows = read_log()
    start = next((r for r in rows if r.get("status") == "start"), None)
    error = next((r.get("detail") for r in rows if r.get("status") == "error"), None)
    results = [r for r in rows if r.get("status") not in ("start", "error", "pause", "resume")]
    # Downloads are paused (YouTube bot check) when the last pause/resume row is a pause
    pauses = [r for r in rows if r.get("status") in ("pause", "resume")]
    notice = pauses[-1].get("detail") if pauses and pauses[-1].get("status") == "pause" else None

    total = skipped = None
    folder = ""
    if start:
        match = re.match(r"(\d+) to download, (\d+) already downloaded(?:, saving to (.*))?$",
                         start.get("detail") or "")
        if match:
            total, skipped = int(match[1]), int(match[2])
            folder = match[3] or ""

    if exit_code not in (None, 0) and not error:
        error = (f"The downloader stopped unexpectedly (exit code {exit_code}). "
                 "Check the server console for details.")

    return jsonify({
        "state": "running" if exit_code is None else "finished",
        "elapsed": int((job["finished"] or time.time()) - job["started"]),
        "title": (start or {}).get("song") or "",
        "folder": folder,
        "total": total,
        "skipped": skipped,
        "results": results,
        "error": error,
        "notice": notice if exit_code is None else None,
    })

if __name__ == "__main__":
    os.makedirs(MUSIC_FOLDER, exist_ok=True)
    app.run(host="0.0.0.0", port=5000, debug=True)
