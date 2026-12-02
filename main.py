import argparse
import csv
import math
import os
import re
import json
import base64
import datetime
import threading
import time
import urllib.parse
from joblib import Parallel, delayed
from customSecrets import getSecret
from yt_dlp import YoutubeDL
try:
    # YouTube Music search with title, artists and length in one request
    from ytmusicapi import YTMusic
except ImportError:
    YTMusic = None  # falls back to yt-dlp's YouTube Music search (titles only)
# from pytube import YouTube
import requests
from requests import post

# yt-dlp's default YouTube clients (None) are tried first; the android client is the
# fallback that has avoided "403 Forbidden" on some setups. Retries alternate between them.
PLAYER_CLIENTS = (None, ["android"])

# JavaScript runtimes yt-dlp may use to solve YouTube's challenges (whichever is installed)
JS_RUNTIMES = {'deno': {}, 'node': {}}

# A video whose length is within this many seconds of the Spotify track counts as a match
DURATION_TOLERANCE = 15
# Last resort: the closest video is still accepted (and the difference logged) up to this many
# seconds off; beyond that the song is reported as not found
MAX_LENGTH_DIFFERENCE = 60
# How many title-matching YouTube Music results to look up the length of
MAX_LENGTH_CHECKS = 2

# Marker in the names of files still being downloaded/converted ("Song.incomplete.mp3")
INCOMPLETE = ".incomplete"

# How many songs are downloaded at the same time (--parallel). Too many at once
# makes YouTube block the connection with a bot check.
DEFAULT_PARALLEL = 8

# When YouTube blocks requests (bot check / rate limit), every download pauses for
# BLOCK_PAUSE seconds and then one song tries again. If that song gets through, all
# downloads continue; if it's blocked again, the run stops (more requests would only
# keep the block going). At most MAX_BLOCK_PAUSES pauses per run.
BLOCK_PAUSE = 60
MAX_BLOCK_PAUSES = 3
STOP = threading.Event()     # set: the run is stopped
RUNNING = threading.Event()  # cleared while every download is paused
RUNNING.set()
_block_lock = threading.Lock()
_block_pauses = [0]
BLOCKED_MESSAGE = ("YouTube kept blocking requests from this connection (bot check), so the "
                   "download was stopped. Wait about an hour, then run it again: songs already "
                   "downloaded are skipped.")

def is_blocked(message):
    # "Sign in to confirm you're not a bot" or YouTube's rate limit message
    # (not "Sign in to confirm your age", which is an age-restricted video)
    message = message.lower()
    return ("not a bot" in message or "rate-limited" in message or "try again later" in message
            or "too many requests" in message)  # HTTP 429

LOG_COLUMNS = ["time", "status", "song", "detail", "link"]
_log_lock = threading.Lock()

def write_log(logFile, status, song="", detail="", link=""):
    # songsLog.csv: one row per event. status is one of
    # start, downloaded, too large, not found, failed, error,
    # pause / resume (downloads paused because YouTube is blocking requests)
    row = [datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), status, song, detail, link]
    row = [str(value).replace("\r", " ").replace("\n", " ") for value in row]
    with _log_lock:
        # utf-8-sig so Excel shows accents correctly; the BOM is only written to an empty file
        with open(logFile, "a", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            if f.tell() == 0:
                writer.writerow(LOG_COLUMNS)
            writer.writerow(row)

def get_token():
    auth_string = getSecret.client_id + ":" + getSecret.client_secret
    auth_bytes = auth_string.encode("utf-8")
    auth_base64 = str(base64.b64encode(auth_bytes), "utf-8")

    url = "https://accounts.spotify.com/api/token"
    headers = {
        "Authorization": "Basic " + auth_base64,
        "Content": "application/x-www-form-urlencoded"
    }
    data = {"grant_type": "client_credentials"}
    result = post(url, headers=headers, data=data)
    json_result = json.loads(result.content)
    if "access_token" not in json_result:
        raise RuntimeError("Spotify login failed: "
                           + str(json_result.get("error_description") or json_result.get("error") or json_result))
    token = json_result["access_token"]
    return token

INVALID_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

def safe_name(name, fallback="untitled"):
    # Make a string usable as a Windows file/folder name
    name = INVALID_NAME_CHARS.sub("_", name or "")
    name = re.sub(r"\s+", " ", name).strip()
    name = name[:150].rstrip(". ")
    return name or fallback

def get_playlist_name(token, plID):
    try:
        url = f"https://api.spotify.com/v1/playlists/{plID}"
        headers = {"Authorization": "Bearer " + token}
        response = requests.get(url, headers=headers, params={"fields": "name"})
        return response.json().get("name") or plID
    except Exception:
        return plID

def get_songs(token, offset, plID):
    url = f"https://api.spotify.com/v1/playlists/{plID}/tracks"
    payload = ""
    querystring = {"offset": offset}
    headers = {"Authorization": "Bearer " + token}
    response = requests.get(url, data=payload, headers=headers, params=querystring)
    json_response = json.loads(response.content)
    if "error" in json_response:
        error = json_response["error"]
        message = error.get("message", error) if isinstance(error, dict) else error
        raise RuntimeError(f"Spotify couldn't load the playlist: {message}")
    return json_response

def song_list(songDict):
    # Returns one dict per track:
    #   song:     name shown in the log
    #   title:    the song name alone (to check YouTube Music results)
    #   artists:  the artist names (to check YouTube Music results)
    #   queries:  YouTube searches to try, in order
    #   fileName: output file name without extension
    #   duration: track length in seconds (used to pick the right video)
    songs = []
    for item in songDict.get("items", []):
        track = item.get("track")
        if not track:
            continue
        songArtists = [artist.get("name", "") for artist in track.get("artists", []) if artist.get("name")]
        songName = track.get("name") or ""
        queries = [f"{songName} - {' '.join(songArtists)}".strip(" -")]
        if songArtists:
            # Fallback: main artist first, no dash. Finds songs the first query misses.
            queries.append(f"{songArtists[0]} {songName}".strip())
        durationMs = track.get("duration_ms")
        songs.append({
            "song": f"{', '.join(songArtists)} - {songName}".strip(" -"),
            "title": songName,
            "artists": songArtists,
            "queries": list(dict.fromkeys(q for q in queries if q)),
            "fileName": safe_name(f"{', '.join(songArtists)} - {songName}"),
            "duration": durationMs / 1000 if durationMs else None,
        })
    return songs

def complete_songlist(token, plID):
    offset = 0
    dictSongs = get_songs(token, offset, plID)
    listSongs = song_list(dictSongs)

    intTotalSongs = dictSongs.get("total", 0)
    intTimesToLoop = math.ceil(intTotalSongs/100)

    for x in range(1, intTimesToLoop):
        offset += 100
        dictSongs = get_songs(token, offset, plID)
        listSongs += song_list(dictSongs)

    return listSongs

def search_youtube(query, count=5):
    # yt-dlp's own YouTube search: returns videos with id, title and duration
    opts = {'quiet': True, 'no_warnings': True, 'extract_flat': True, 'skip_download': True}
    with YoutubeDL(opts) as ydl:
        result = ydl.extract_info(f"ytsearch{count}:{query}", download=False)
    return [entry for entry in (result or {}).get('entries') or [] if entry.get('id')]

def search_youtube_music(query, count=5):
    # YouTube Music's "songs" search: official audio uploads. Its results have no
    # duration, so they're checked by title instead (see find_video).
    url = "https://music.youtube.com/search?q=" + urllib.parse.quote_plus(query) + "#songs"
    opts = {'quiet': True, 'no_warnings': True, 'extract_flat': True, 'skip_download': True,
            'playlistend': count}
    with YoutubeDL(opts) as ydl:
        result = ydl.extract_info(url, download=False)
    return [entry for entry in (result or {}).get('entries') or [] if entry.get('id')][:count]

_ytmusic_clients = threading.local()  # one ytmusicapi client per download thread

def search_music(query, count=5):
    """YouTube Music "songs" search. Returns [{id, title, artists, duration}].
    With ytmusicapi, one request gives title, artists and length. If ytmusicapi isn't
    installed or fails, falls back to yt-dlp's search, whose results only have titles
    (artists and duration are None then)."""
    if YTMusic is not None:
        try:
            if not hasattr(_ytmusic_clients, "client"):
                _ytmusic_clients.client = YTMusic()
            results = _ytmusic_clients.client.search(query, filter="songs", limit=count)
            return [{"id": r["videoId"],
                     "title": r.get("title"),
                     "artists": [a.get("name") for a in r.get("artists") or [] if a.get("name")],
                     "duration": r.get("duration_seconds")}
                    for r in results if r.get("videoId")][:count]
        except Exception as e:
            if is_blocked(str(e)):
                raise
    return [{"id": e["id"], "title": e.get("title"), "artists": None, "duration": None}
            for e in search_youtube_music(query, count)]

def normalize_name(text):
    # Letters and digits only: "Gentlemen's Club" -> "gentlemensclub", "Client_03" -> "client03"
    return re.sub(r"[\W_]+", "", (text or "").lower())

def same_artist(trackArtists, resultArtists):
    # True when the result shares at least one artist with the Spotify track.
    # Unknown artists on either side can't be checked, so they don't count against it.
    if not trackArtists or not resultArtists:
        return True
    names = {normalize_name(a) for a in trackArtists} - {""}
    return any(normalize_name(a) in names for a in resultArtists)

def normalize_title(text):
    # Lowercase words only; punctuation and underscores count as spaces
    # ("Wavefile_Dayjob" -> "wavefile dayjob")
    return " ".join(re.sub(r"[\W_]+", " ", (text or "").lower()).split())

def core_title(text):
    # The title without extras: "Osci (feat. Claire George)" -> "osci",
    # "Distance - Volac Remix" -> "distance"
    text = re.sub(r"[\(\[].*?[\)\]]", " ", text or "")
    text = re.split(r"\s[-–—]\s", text)[0]
    text = re.split(r"\b(?:feat|ft)\b\.?", text, flags=re.I)[0]
    return normalize_title(text)

def same_title(a, b):
    a, b = normalize_title(a), normalize_title(b)
    return bool(a) and a == b

def same_core_title(a, b):
    a, b = core_title(a), core_title(b)
    return bool(a) and a == b

def title_in(songTitle, videoTitle):
    # True when the video title contains the song's name as whole words, e.g.
    # "Getcha" in "CAPOZZI & CAVE STUDIO - Getcha". Without a song title, can't check.
    song = core_title(songTitle) or normalize_title(songTitle)
    if not song:
        return True
    return f" {song} " in f" {normalize_title(videoTitle)} "

def video_length(videoId):
    # Length in seconds of one video. Skips YouTube's player script, which is only
    # needed to download, not to read metadata.
    opts = {'quiet': True, 'no_warnings': True, 'skip_download': True, 'js_runtimes': JS_RUNTIMES,
            'extractor_args': {'youtube': {'player_skip': ['js', 'configs']}}}
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info('https://www.youtube.com/watch?v=' + videoId, download=False, process=False)
    return info.get('duration')

def format_length(seconds):
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"

def watch_url(videoId):
    return 'https://www.youtube.com/watch?v=' + videoId

def find_video(track):
    """Picks the YouTube video for a track. Returns (url, note): url is None when nothing
    fits, and note explains a length mismatch or why nothing was found."""
    queries, duration, title = track["queries"], track.get("duration"), track.get("title")

    if not duration:
        # Typed song names: no Spotify length to compare, take the first result
        for query in queries:
            entries = search_youtube(query)
            if entries:
                return watch_url(entries[0]['id']), ""
        musicEntries = search_music(queries[-1])
        if musicEntries:
            return watch_url(musicEntries[0]['id']), ""
        return None, "No video in the YouTube search results"

    candidates = []  # (videoId, length, videoTitle) of every video looked at, for the last resort

    # 1) YouTube Music: official audio uploads, and not hidden behind YouTube's
    #    "Confirm your age" check (which blocks anonymous searches for names like
    #    "Gentlemens Club"). Match the title (exact first, then without extras like
    #    "(feat. ...)") and the artist, then the length. ytmusicapi gives the length in
    #    the search results; without it, the length is looked up (one request per video).
    try:
        musicEntries = search_music(queries[-1])
    except Exception as e:
        if is_blocked(str(e)):
            raise
        musicEntries = []
    musicEntries = [entry for entry in musicEntries if same_artist(track.get("artists"), entry.get("artists"))]
    exact = [entry for entry in musicEntries if same_title(title, entry.get('title'))]
    loose = [entry for entry in musicEntries
             if entry not in exact and same_core_title(title, entry.get('title'))]
    lookups = 0
    for entry in exact + loose:
        length = entry.get("duration")
        if not length:
            if lookups >= MAX_LENGTH_CHECKS:
                continue
            lookups += 1
            try:
                length = video_length(entry['id'])
            except Exception as e:
                if is_blocked(str(e)):
                    raise
                continue
        if length:
            if abs(length - duration) <= DURATION_TOLERANCE:
                return watch_url(entry['id']), ""
            candidates.append((entry['id'], length, entry.get('title')))

    # 2) Regular YouTube search: the best-ranked result with the right length.
    #    Catches edits, bootlegs and remixes that aren't on YouTube Music.
    for query in queries:
        for entry in search_youtube(query):
            if entry.get('duration'):
                if abs(entry['duration'] - duration) <= DURATION_TOLERANCE:
                    return watch_url(entry['id']), ""
                candidates.append((entry['id'], entry['duration'], entry.get('title')))

    # 3) Last resort: the closest length among videos whose title has the song's name
    #    (so a different song by the same artist is never picked), unless it's too far off
    named = [candidate for candidate in candidates if title_in(title, candidate[2])]
    if named:
        videoId, length, _ = min(named, key=lambda candidate: abs(candidate[1] - duration))
        lengths = f"{format_length(length)} vs {format_length(duration)} on Spotify"
        if abs(length - duration) <= MAX_LENGTH_DIFFERENCE:
            return watch_url(videoId), lengths
        return None, f"No video with the right length (closest was {lengths})"
    if candidates:
        return None, "No video of this song in the YouTube search results"
    return None, "No video in the YouTube search results"

def clean_incomplete(folder):
    # Remove files left by a download that was cancelled or crashed (see INCOMPLETE)
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        if INCOMPLETE + "." in name:
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass

def download_audio(url, folder, fileName, maxFileSize, playerClient, highQuality=False):
    # Name the file after the Spotify track when known (so it can be skipped next time),
    # otherwise after the YouTube video title. '%' must be escaped in yt-dlp templates.
    # Everything is written as "<name>.incomplete.*" and renamed to "<name>.mp3" only when
    # finished, so a cancelled or crashed download never looks like a finished song.
    if fileName:
        outtmpl = os.path.join(folder, (fileName + INCOMPLETE).replace('%', '%%') + '.%(ext)s')
    else:
        outtmpl = os.path.join(folder, '%(title)s' + INCOMPLETE + '.%(ext)s')

    # Remember the partial files this attempt writes, so a failed attempt can clean them up
    partials = set()
    def track_partials(progress):
        if progress.get('tmpfilename'):
            partials.add(progress['tmpfilename'])

    # Default: ffmpeg's standard 128 kbps MP3. High quality: LAME VBR V0 (~245 kbps),
    # which keeps the full range of YouTube's audio but makes files about twice as big.
    extractAudio = {'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3'}
    if highQuality:
        extractAudio['preferredquality'] = '0'

    maxBytes = maxFileSize * 1024 * 1024
    ydl_opts = {
        'format': 'bestaudio/best',
        'outtmpl': outtmpl,
        'postprocessors': [extractAudio],
        'max_filesize': maxBytes,
        'noplaylist': True,  # don't download playlists even if one slips through
        'js_runtimes': JS_RUNTIMES,
        # Never resume a leftover .part file: it may belong to a different video/format
        # and makes YouTube answer "HTTP Error 416"
        'continuedl': False,
        'progress_hooks': [track_partials],
    }
    if playerClient:
        ydl_opts['extractor_args'] = {'youtube': {'player_client': playerClient}}

    try:
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            incompletePath = os.path.splitext(ydl.prepare_filename(info))[0] + '.mp3'
    finally:
        for partial in partials:
            if partial.endswith('.part') and os.path.exists(partial):
                try:
                    os.remove(partial)
                except OSError:
                    pass

    # yt-dlp doesn't raise when it skips a file for being too big, so check the result
    if os.path.exists(incompletePath):
        base = os.path.splitext(incompletePath)[0]
        if base.endswith(INCOMPLETE):
            base = base[:-len(INCOMPLETE)]
        mp3Path = base + '.mp3'
        os.replace(incompletePath, mp3Path)
        return "downloaded", os.path.basename(mp3Path)
    size = info.get('filesize') or info.get('filesize_approx')
    if size and size > maxBytes:
        return "too large", f"Too large ({size / 1048576:.1f} MB, limit is {maxFileSize} MB)"
    return "failed", "Download didn't finish"

def describe_error(message):
    # Turn yt-dlp exceptions into a short, readable reason
    if "Requested format is not available" in message:
        return "No downloadable format for this video"
    if "HTTP Error 403" in message:
        return "YouTube refused the download (403 Forbidden)"
    if "not a bot" in message.lower():
        return "YouTube asked to sign in (bot check)"
    if ("rate-limited" in message or "try again later" in message.lower()
            or "too many requests" in message.lower()):
        return "YouTube rate limit (too many requests)"
    if "confirm your age" in message.lower():
        return "Age-restricted video (needs a signed-in account)"
    if "Video unavailable" in message or "Private video" in message:
        return "Video unavailable"
    lines = message.strip().splitlines()
    first = lines[0] if lines else "Unknown error"
    first = re.sub(r"^ERROR: (\[[^\]]+\] [\w-]+: )?", "", first)
    return first[:200]

def pause_for_block(logFile):
    """Called by a song that hit YouTube's bot check. The first one pauses every download,
    waits BLOCK_PAUSE seconds and returns True: it then tries once more, and that result
    decides whether the run continues (see block_cleared / STOP). Songs that hit the block
    meanwhile wait for that result and return False."""
    with _block_lock:
        first = RUNNING.is_set() and not STOP.is_set()
        if first:
            RUNNING.clear()
            _block_pauses[0] += 1
            if _block_pauses[0] > MAX_BLOCK_PAUSES:
                STOP.set()
                RUNNING.set()
                return False
    if not first:
        RUNNING.wait()
        return False
    write_log(logFile, "pause", "", f"YouTube is blocking requests (bot check). All downloads are "
                                    f"paused for {BLOCK_PAUSE} s, then one song will try again.")
    time.sleep(BLOCK_PAUSE)
    return True

def block_cleared(logFile):
    write_log(logFile, "resume", "", "YouTube let requests through again. Continuing.")
    RUNNING.set()

def downloadSongs(track, maxFileSize, folder, logFile, retries=3, highQuality=False):
    # track: {"song", "title", "queries", "fileName", "duration"} (see song_list)
    song, fileName = track["song"], track.get("fileName")
    url = None
    note = ""  # e.g. "4:05 vs 3:30 on Spotify" when the best video's length is off
    status, detail = "failed", "Unknown error"
    problems = []  # (status, reason) of each failed attempt
    attempt = 0       # retries used
    probing = False   # True when this song is the one trying again after a pause
    while True:
        if not probing:
            RUNNING.wait()  # wait while downloads are paused (the probing song goes ahead)
        if STOP.is_set():
            if not problems:
                return  # the run was stopped before this song was tried
            break
        notFound = False
        try:
            if not url:
                try:
                    url, note = find_video(track)
                except Exception as e:
                    if is_blocked(str(e)):
                        raise
                    raise RuntimeError("YouTube search failed")
                if not url:
                    status, detail = "not found", note
                    notFound = True  # searching again won't help
            if not notFound:
                playerClient = PLAYER_CLIENTS[attempt % len(PLAYER_CLIENTS)]
                status, detail = download_audio(url, folder, fileName, maxFileSize, playerClient, highQuality)
        except Exception as e:
            status, detail = "failed", describe_error(str(e))
            if is_blocked(str(e)):
                if probing:
                    # Still blocked after the pause: that's the real failure, stop the run
                    STOP.set()
                    RUNNING.set()
                    problems.append((status, detail))
                    break
                probing = pause_for_block(logFile)
                if probing or not STOP.is_set():
                    continue  # try this song again (doesn't use up a retry)
                problems.append((status, detail))
                break

        if probing:
            # This song got through after the pause: let every download continue
            probing = False
            block_cleared(logFile)
        if status == "downloaded":
            break
        problems.append((status, detail))
        if notFound or attempt >= retries:
            break
        attempt += 1
        time.sleep(2 * attempt)

    if status == "downloaded" and note:
        detail += f" · {note}"
    if status != "downloaded" and problems:
        # Different attempts can fail for different reasons; show each one once.
        # "Too large" wins because raising the limit is something the user can fix.
        detail = " · ".join(dict.fromkeys(reason for _, reason in problems))
        if any(s == "too large" for s, _ in problems):
            status = "too large"

    if attempt:
        detail += f" (after {attempt} {'retry' if attempt == 1 else 'retries'})"
    write_log(logFile, status, song, detail, url or "")

def run_downloads(tracks, maxFileSize, folder, logFile, retries=3, highQuality=False, parallel=DEFAULT_PARALLEL):
    STOP.clear()
    RUNNING.set()
    _block_pauses[0] = 0
    Parallel(n_jobs=max(1, parallel), prefer='threads')(
        delayed(downloadSongs)(track, maxFileSize, folder, logFile, max(0, retries), highQuality)
        for track in tracks
    )
    if STOP.is_set():
        write_log(logFile, "error", "", BLOCKED_MESSAGE)
        print(BLOCKED_MESSAGE)

if __name__ == '__main__':
    parser = argparse.ArgumentParser(
        description='Download songs from a Spotify playlist or a list of song names.'
    )
    parser.add_argument('--playlist', type=str,
                        help='Spotify Playlist ID to download songs from')
    parser.add_argument('--songs', type=str,
                        help='Comma separated list of songs to download, e.g. "song1, song2, song3"')
    parser.add_argument('--folder', type=str, default="./songs/",
                        help="Output folder for downloads")
    parser.add_argument('--maxfilesize', type=int, default=10,
                        help="Maximum file size in MB for downloads")
    parser.add_argument('--retries', type=int, default=3,
                        help="How many times to retry a song that fails (default 3)")
    parser.add_argument('--highquality', action='store_true',
                        help="Save high quality MP3s (VBR ~245 kbps instead of 128 kbps; files are about twice as big)")
    parser.add_argument('--parallel', type=int, default=DEFAULT_PARALLEL,
                        help=f"How many songs to download at the same time (default {DEFAULT_PARALLEL}). "
                             "Higher is faster but makes YouTube's bot check more likely")
    args = parser.parse_args()

    # Ensure the output folder exists
    if not os.path.exists(args.folder):
        os.makedirs(args.folder)

    # The log always lives in the base folder (the web UI reads it from there)
    logFile = os.path.join(args.folder, "songsLog.csv")
    outFolder = args.folder

    if args.playlist:
        try:
            tokenM = get_token()
            # Each playlist gets its own subfolder named after the playlist
            playlistName = get_playlist_name(tokenM, args.playlist)
            outFolder = os.path.join(args.folder, safe_name(playlistName, fallback=args.playlist))
            os.makedirs(outFolder, exist_ok=True)
            playlistSongs = complete_songlist(tokenM, args.playlist)
        except Exception as e:
            write_log(logFile, "error", "", str(e))
            print(e)
            exit(1)

        # Only download songs that aren't already in the playlist folder
        listPlayList = []
        seen = set()
        skipped = 0
        for track in playlistSongs:
            fileName = track["fileName"]
            if fileName.lower() in seen:
                continue
            seen.add(fileName.lower())
            if os.path.exists(os.path.join(outFolder, fileName + ".mp3")):
                skipped += 1
                continue
            listPlayList.append(track)
        title = playlistName
    elif args.songs:
        # Split the comma-separated songs into a list and strip any extra whitespace
        listPlayList = [{"song": s.strip(), "title": None, "artists": None, "queries": [s.strip()],
                         "fileName": None, "duration": None}
                        for s in args.songs.split(',') if s.strip()]
        skipped = 0
        title = ""
    else:
        print("Please provide either a Spotify playlist ID with --playlist or a comma-separated list of songs with --songs")
        exit(1)

    # Leftovers of a cancelled or crashed run
    clean_incomplete(outFolder)

    write_log(logFile, "start", title,
              f"{len(listPlayList)} to download, {skipped} already downloaded, saving to {outFolder}")

    run_downloads(listPlayList, args.maxfilesize, outFolder, logFile,
                  args.retries, args.highquality, args.parallel)
