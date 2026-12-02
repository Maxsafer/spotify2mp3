# spotify2youtube-downloader
Download Spotify playlists as .mp3 from YouTube.

<h3> Dependencies </h3>
<ul>- Python3: https://www.python.org/downloads </ul>
<ul>- Ffmpeg: https://www.ffmpeg.org/download.html </ul>
<ul>- Deno (https://deno.com) or Node.js 22+: yt-dlp uses it to solve YouTube's JavaScript challenges </ul>
<ul>- A Spotify application token must be created and provided in order to run: https://developer.spotify.com/dashboard </ul>

<h3> pip dependencies </h3>
<ul>- joblib </ul>
<ul>- yt-dlp </ul>
<ul>- yt-dlp-ejs </ul>
<ul>- ytmusicapi </ul>
<ul>- requests </ul>
<ul>- flask </ul>

------------------
<h3> 1. Install Python dependencies </h3>

```
pip install -r requirements.txt
```

------------------
<h3> 2. Configuration </h3>
<h4> Edit and set the Spotify token inside </h4>

```customSecrets.py```

------------------
<h3> 3. How to run </h3>
<h4> 3.1 CLI download songs or playlists </h4>

- Download Spotify playlists:

```
python main.py --playlist 2JOHUWecmpONy8NBQk7alx --folder ./songs/ --maxfilesize 10
```

Songs are saved to a subfolder named after the playlist (e.g. `./songs/My Playlist/Artist - Song.mp3`). Running the same playlist again only downloads the songs that aren't in that folder yet.

Each song is matched to the official audio on YouTube Music when its title and length match the Spotify track; otherwise the regular YouTube search is used. A video more than 60 seconds off from the Spotify length is never used, and smaller differences are noted in the log.

A song that fails is retried up to 3 times; change it with `--retries N` (`--retries 0` disables retries).

MP3s are saved at 128 kbps by default. Add `--highquality` (or tick "High quality MP3" in the web UI) for ~245 kbps VBR, which keeps the full range of YouTube's audio; files are about twice as big. Songs already in the folder are not re-downloaded, so delete them first to upgrade them. Every result is written to `songsLog.csv` in the `--folder` (columns: `time, status, song, detail, link`).

- Download songs by name:

```
python main.py --songs "Daft Punk - One More Time, Radiohead - Creep" --folder ./songs/ --maxfilesize 10
```

------------------
<h4> 3.2 How to run as a web UI </h4>

- Start flask app with any arguments you may need:

```
flask run
```
<img width="1317" alt="Web UI: forms to download songs by name or a Spotify playlist, with the Settings card collapsed" src="docs/images/web-ui.jpg" />

The Settings card (max file size, retries, "High quality MP3" and, under Advanced, parallel downloads) applies to both downloads and is remembered in your browser. It starts collapsed and shows a summary of the current settings; click it to change them.

<img width="1319" alt="Web UI with the Settings card open: max file size, retries, high quality MP3 and parallel downloads" src="docs/images/web-ui-settings.jpg" />

Progress is shown live while downloading. The download keeps running if you close the tab; reopen the page to see it. "Cancel" stops it right away: songs already downloaded are kept, and unfinished files are removed.

<img width="1318" alt="Web UI after a playlist download: progress bar, summary and the list of downloaded songs" src="docs/images/web-ui-progress.jpg" />

------------------
<h3> 4. Possible errors </h3>
<h4> YouTube asked to sign in (bot check) </h4>

YouTube limits how many videos one connection can request, and blocks it for a while ("Sign in to confirm you're not a bot") when there are too many in a short time. When that happens every download pauses for a minute and one song tries again: if it gets through, the download continues; if not, it stops. Then wait about an hour and run it again (songs already downloaded are skipped). Songs are downloaded 8 at a time; `--parallel N` changes that, and a lower number makes the block less likely.

<h4> 403: Forbidden </h4>

Retries alternate between YouTube's android client and yt-dlp's default clients, which works around most 403 errors. If they keep happening, update yt-dlp first, since YouTube changes often:

```
pip install -U yt-dlp yt-dlp-ejs
```

<h4> Too large </h4>

The android client only offers a video version of some songs, which can be bigger than the max file size. Raise the limit (`--maxfilesize` or the field in the web UI) and run the playlist again.