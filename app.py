from flask import Flask, request, jsonify, render_template
import csv
import io
import signal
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

# Same marker as INCOMPLETE in main.py: files still being downloaded ("Song.incomplete.mp3")
INCOMPLETE = ".incomplete"

# The download that is running (or last ran). Only one runs at a time.
job = {"proc": None, "started": None, "finished": None, "cancelled": False}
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

def parse_start(rows):
    """(total, skipped, folder) from the run's start row, or (None, None, "")."""
    start = next((r for r in rows if r.get("status") == "start"), None)
    match = re.match(r"(\d+) to download, (\d+) already downloaded(?:, saving to (.*))?$",
                     (start or {}).get("detail") or "")
    if not match:
        return None, None, ""
    return int(match[1]), int(match[2]), match[3] or ""

def kill_tree(proc):
    """Stops main.py and everything it started (ffmpeg, the JavaScript runtime)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # main.py runs in its own process group
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()

def remove_incomplete_files(folder):
    """Deletes unfinished downloads in the run's folder (only inside MUSIC_FOLDER)."""
    if not folder:
        return
    root, target = os.path.realpath(MUSIC_FOLDER), os.path.realpath(folder)
    if os.path.commonpath([root, target]) != root or not os.path.isdir(target):
        return
    for name in os.listdir(target):
        if INCOMPLETE + "." in name:
            try:
                os.remove(os.path.join(target, name))
            except OSError:
                pass

def append_log_row(status, detail):
    """Adds a row to songsLog.csv after main.py has stopped (drops a half-written last row)."""
    try:
        with open(LOG_FILE, "r", encoding="utf-8-sig", newline="") as f:
            text = f.read()
    except FileNotFoundError:
        text = ""
    text = text[: text.rfind("\n") + 1] or "time,status,song,detail,link\r\n"
    out = io.StringIO()
    csv.writer(out).writerow([time.strftime("%Y-%m-%d %H:%M:%S"), status, "", detail, ""])
    with open(LOG_FILE, "w", encoding="utf-8-sig", newline="") as f:
        f.write(text + out.getvalue())

# --- Flask Endpoints ---
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/download_item", methods=["POST"])
def download_item():
    data = request.get_json(silent=True) or {}
    mode = data.get("mode")
    query = (data.get("query") or "").strip()
    def number(key, default):
        value = data.get(key)
        return default if value in (None, "") else int(value)
    try:
        maxfilesize = number("maxfilesize", 20)
        retries = number("retries", 3)
        parallel = number("parallel", 8)
    except (TypeError, ValueError):
        return jsonify({"error": "Max file size, retries and parallel downloads must be whole numbers."}), 400
    if maxfilesize < 1:
        return jsonify({"error": "Max file size must be at least 1 MB."}), 400
    if not 0 <= retries <= 10:
        return jsonify({"error": "Retries per song must be between 0 and 10."}), 400
    if not 1 <= parallel <= 16:
        return jsonify({"error": "Parallel downloads must be between 1 and 16."}), 400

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
                f"--parallel={parallel}",
                *(["--highquality"] if highquality else []),
            ], start_new_session=(os.name != "nt"))  # own process group, so Cancel can stop it all
        except Exception as e:
            return jsonify({"error": f"Error starting the download: {e}"}), 500
        job["started"] = time.time()
        job["finished"] = None
        job["cancelled"] = False

    return jsonify({"started": True})

@app.route("/cancel", methods=["POST"])
def cancel():
    with job_lock:
        proc = job["proc"]
        if proc is None or proc.poll() is not None:
            return jsonify({"error": "No download is running."}), 409
        job["cancelled"] = True
        kill_tree(proc)
        _, _, folder = parse_start(read_log())
        remove_incomplete_files(folder)
        append_log_row("cancelled", "Download cancelled")
    return jsonify({"cancelled": True})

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
    results = [r for r in rows
               if r.get("status") not in ("start", "error", "pause", "resume", "cancelled")]
    # Downloads are paused (YouTube bot check) when the last pause/resume row is a pause
    pauses = [r for r in rows if r.get("status") in ("pause", "resume")]
    notice = pauses[-1].get("detail") if pauses and pauses[-1].get("status") == "pause" else None
    cancelled = job["cancelled"] or any(r.get("status") == "cancelled" for r in rows)

    total, skipped, folder = parse_start(rows)

    if exit_code not in (None, 0) and not error and not cancelled:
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
        "cancelled": bool(cancelled) and exit_code is not None,
    })

if __name__ == "__main__":
    os.makedirs(MUSIC_FOLDER, exist_ok=True)
    app.run(host="0.0.0.0", port=5000, debug=True)
