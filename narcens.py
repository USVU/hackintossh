#!/usr/bin/env python3
"""
Broadcastify Police Scanner (narcens.py) - Dependency Install Guide
===================================================================
System deps (choose per OS):

  Debian / Ubuntu:
    sudo apt update
    sudo apt install python3 python3-pip ffmpeg curl wget pulseaudio-utils alsa-utils mpv mpg123
    # pulseaudio-utils provides `paplay` (preferred), alsa-utils provides `aplay` (fallback)
    # mpv / mpg123 / ffplay are optional alternative players

  Fedora:
    sudo dnf install python3 python3-pip ffmpeg curl wget pulseaudio-utils alsa-utils mpv mpg123

  Arch Linux:
    sudo pacman -S python python-pip ffmpeg curl wget libpulse alsa-utils mpv mpg123

  macOS (Homebrew):
    brew install python ffmpeg curl wget pulseaudio mpv mpg123
    # alsa not needed on macOS, pulseaudio optional

  Termux (Android):
    pkg update && pkg upgrade
    pkg install python ffmpeg curl wget pulseaudio mpv
    # audio: ffmpeg with `opensles` is auto-detected; `pkg install mpv` also works

Python deps (required):
    pip install requests httpx h2
    # or with http2 extra (pulls h2):
    pip install requests "httpx[http2]"
    # On Debian 12+ with PEP 668 externally-managed:
    pip install --break-system-packages requests "httpx[http2]" h2
    # Alternative: pipx / venv:
    python3 -m venv .venv && source .venv/bin/activate && pip install requests "httpx[http2]" h2
    # On Termux:
    pip install requests "httpx[http2]" h2

Why httpx[http2] + curl/wget?
    Broadcastify HLS (hls-o1.broadcastify.com) now returns 403 to ffmpeg/python-requests
    HTTP/1.1. This script fetches the .m3u8/ .ts via httpx http2 -> curl --http2 -> wget
    and pipes raw TS to ffmpeg, so you need at least ONE of: httpx+ h2, curl (with HTTP/2),
    or wget. Verify: `curl --version | grep -i http2` and `python3 -c "import httpx, h2; print('ok')"`

Quick verify all deps:
    python3 --version; pip show requests httpx h2 2>&1 | grep -E "Name|Version"
    ffmpeg -version 2>&1 | head -1; curl --version 2>&1 | head -1; wget --version 2>&1 | head -1
    which paplay aplay mpv ffplay mpg123; paplay --help 2>&1 | head -1; aplay -h 2>&1 | head -1
    python3 narcens.py --check-deps   # added flag (see --help)

Troubleshooting:
    - `pip install --break-system-packages h2` fixes `ImportError: Using http2=True, but the 'h2' package is not installed`
    - `sudo apt install pulseaudio-utils` fixes `paplay: command not found` (or use `--player ffmpeg-aplay`)
    - `sudo apt install ffmpeg` fixes `ffmpeg: command not found`
    - If audio = no soundcard, test with `--no-audio -o /tmp/out` (saves raw .ts concat, no audio device needed)
    - No audio on Fresno (13549, 22050Hz) / Allen (188, 22050Hz) but 4142 works?
        * Scanner feeds are silent when no police traffic. Fresno mean -23dB max 0dB, Allen mean -40dB max -9dB
          in 30s tests - both have audio but intermittent. Wait 30-60s for a transmission.
        * Low volume: try `--volume 10` or `--volume 15` (boosts 10-15dB).
        * Check output: `python3 narcens.py --test-audio` -> should hear 1kHz beep. If not, check:
          `wpctl get-volume @DEFAULT_AUDIO_SINK@`, `wpctl set-mute @DEFAULT_AUDIO_SINK@ 0`,
          `alsamixer`, `pavucontrol`, `aplay -l`. On PipeWire: `pipewire-pulse` must be running.
        * Verify HLS fetching: `python3 narcens.py 13549 --no-audio -o /tmp/out && ffprobe /tmp/out/*.mp3 && ffmpeg -i /tmp/out/*.mp3 -filter:a volumedetect -f null -`
        * Some feeds use 22050Hz (Fresno/Allen) vs 16000Hz (Springfield). Script resamples to 16000 for aplay; use --vu to see level.
        * Use --vu to see realtime VU: `python3 narcens.py 13549 --vu`
"""
import argparse
import logging
import os
import re
import signal
import shutil
import subprocess
import sys
import time
import concurrent.futures
from concurrent.futures import ThreadPoolExecutor

try:
    import requests
except ImportError:
    requests = None

try:
    import httpx
    HAS_HTTPX = True
    try:
        # probe h2 support
        httpx.Client(http2=True)
        HAS_H2 = True
    except Exception:
        HAS_H2 = False
except ImportError:
    HAS_HTTPX = False
    HAS_H2 = False

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("scanner")
# quiet httpx http2 debug noise (otherwise every segment fetch logs)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
if requests is None:
    SESSION = None
else:
    SESSION = requests.Session()
    SESSION.headers.update({"User-Agent": USER_AGENT})
    SESSION.mount("https://", requests.adapters.HTTPAdapter(pool_connections=50, pool_maxsize=50, max_retries=2))
    SESSION.mount("http://", requests.adapters.HTTPAdapter(pool_connections=50, pool_maxsize=50, max_retries=2))


# --- Dependency install help ---
INSTALL_HELP = """
Dependency install (all deps):
  System (Debian/Ubuntu):
    sudo apt update
    sudo apt install python3 python3-pip ffmpeg curl wget pulseaudio-utils alsa-utils mpv mpg123
  System (Fedora):
    sudo dnf install python3 python3-pip ffmpeg curl wget pulseaudio-utils alsa-utils mpv mpg123
  System (Arch):
    sudo pacman -S python python-pip ffmpeg curl wget libpulse alsa-utils mpv mpg123
  System (macOS brew):
    brew install python ffmpeg curl wget pulseaudio mpv mpg123
  System (Termux):
    pkg update && pkg upgrade && pkg install python ffmpeg curl wget pulseaudio mpv

  Python (all OS):
    pip install requests "httpx[http2]" h2
    # Debian 12+ PEP 668:
    pip install --break-system-packages requests "httpx[http2]" h2
    # venv alternative: python3 -m venv .venv && source .venv/bin/activate && pip install requests "httpx[http2]" h2

  Verify: python3 narcens.py --check-deps  |  curl --version | grep HTTP2  |  python3 -c "import httpx,h2; print('httpx+h2 ok')"
  Note: need at least ONE HLS fetcher: httpx+ h2 (preferred) OR curl --http2 OR wget. ffmpeg alone now 403s on HLS.
"""


def check_deps(verbose=True):
    """Print table of all dependencies and return True if minimal set is ok."""
    def _which(cmd): return shutil.which(cmd) or "MISSING"
    def _py_pkg(pkg):
        try:
            __import__(pkg)
            import importlib.metadata as im
            try: return im.version(pkg)
            except Exception: return "installed"
        except ImportError: return "MISSING"
        except Exception as e: return str(e)

    # curl http2 support
    curl_http2 = "unknown"
    if shutil.which("curl"):
        try:
            out = subprocess.run(["curl", "--version"], capture_output=True, text=True, timeout=5).stdout
            curl_http2 = "yes" if "HTTP2" in out or "h2" in out.lower() else "no"
        except Exception: pass

    rows = [
        ("python3", sys.version.split()[0], ">=3.8"),
        ("requests (py)", _py_pkg("requests"), "pip install requests"),
        ("httpx (py)", _py_pkg("httpx"), 'pip install "httpx[http2]"'),
        ("h2 (py)", _py_pkg("h2"), "pip install h2  (needed for httpx http2)"),
        ("ffmpeg", _which("ffmpeg"), "apt install ffmpeg / brew install ffmpeg / pkg install ffmpeg"),
        ("ffplay", _which("ffplay"), "apt install ffmpeg (includes ffplay)"),
        ("ffprobe", _which("ffprobe"), "apt install ffmpeg"),
        ("curl", f"{_which('curl')} (http2:{curl_http2})", "apt install curl / brew install curl"),
        ("wget", _which("wget"), "apt install wget"),
        ("paplay (pulse)", _which("paplay"), "apt install pulseaudio-utils  (preferred)"),
        ("aplay (alsa)", _which("aplay"), "apt install alsa-utils  (fallback)"),
        ("mpv", _which("mpv"), "apt install mpv"),
        ("mpg123", _which("mpg123"), "apt install mpg123"),
    ]
    # At least one HLS fetcher
    has_fetcher = (HAS_HTTPX and HAS_H2) or shutil.which("curl") or shutil.which("wget")
    has_player = bool(detect_player())
    has_requests = requests is not None

    if verbose:
        print(f"{'Dependency':<18} {'Status':<30} {'Install'}")
        print("-" * 90)
        for name, status, install in rows:
            print(f"{name:<18} {status:<30} {install}")
        print("-" * 90)
        print(f"HLS fetcher (httpx+h2/curl/wget): {'OK' if has_fetcher else 'MISSING - need at least one (pip install h2 + httpx or apt install curl/wget)'}")
        print(f"Audio player (ffmpeg+paplay/aplay/mpv/ffplay): {'OK -> ' + str(detect_player()) if has_player else 'MISSING'}")
        print(f"requests: {'OK' if has_requests else 'MISSING'}")
        print()
        print(INSTALL_HELP)
        if not has_requests:
            print("FATAL: `requests` missing -> pip install requests")
        if not has_fetcher:
            print("FATAL: No HLS fetcher -> pip install h2 \"httpx[http2]\" OR apt install curl wget")
        if not has_player and not has_requests:
            pass
    return has_requests and has_fetcher

def test_audio_output(player=None, duration=2, volume_db=0):
    """Play a 1kHz test tone through the same pipeline to verify speakers.
    Returns True if tone played successfully."""
    player = player or detect_player()
    if not player:
        print("No player detected. Run --check-deps for install help.")
        print("Try: sudo apt install pulseaudio-utils alsa-utils ffmpeg")
        return False
    # Check sink volume/mute for PipeWire/Pulse
    for cmd in [["wpctl","get-volume","@DEFAULT_AUDIO_SINK@"],
                ["pactl","get-sink-volume","@DEFAULT_SINK@"],
                ["pamixer","--get-volume-human"]]:
        if shutil.which(cmd[0]):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
                print(f"{' '.join(cmd)}: {r.stdout.strip() or r.stderr.strip()}")
                if "MUTED" in r.stdout or "muted" in r.stdout.lower():
                    print("WARNING: sink appears muted! Unmute with: wpctl set-mute @DEFAULT_AUDIO_SINK@ 0  or  pactl set-sink-mute @DEFAULT_SINK@ 0")
            except Exception:
                pass
    print(f"Playing {duration}s 1kHz test tone via {player} at {volume_db}dB ...")
    print("If you hear a beep, audio output is working. If not, check: alsamixer, pavucontrol, wpctl, speaker/headphone jack.")
    vol_filter = f"volume={volume_db}dB" if volume_db != 0 else "anull"
    try:
        if player == "ffmpeg-paplay":
            p1 = subprocess.Popen(
                ["ffmpeg","-hide_banner","-loglevel","error","-f","lavfi","-i",f"sine=frequency=1000:duration={duration}:sample_rate=16000","-f","s16le","-acodec","pcm_s16le","-ar","16000","-ac","1","-filter:a",vol_filter,"-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            p2 = subprocess.Popen(["paplay","--raw","--format=s16le","--rate=16000","--channels=1"],
                                  stdin=p1.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            p1.stdout.close()
            p2.wait(timeout=duration+5)
            p1.wait(timeout=5)
            return p2.returncode == 0
        elif player == "ffmpeg-aplay":
            p1 = subprocess.Popen(
                ["ffmpeg","-hide_banner","-loglevel","error","-f","lavfi","-i",f"sine=frequency=1000:duration={duration}:sample_rate=16000","-f","s16le","-acodec","pcm_s16le","-ar","16000","-ac","1","-filter:a",vol_filter,"-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            p2 = subprocess.Popen(["aplay","-q","-t","raw","-f","S16_LE","-r","16000","-c","1"],
                                  stdin=p1.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            p1.stdout.close()
            p2.wait(timeout=duration+5)
            p1.wait(timeout=5)
            return p2.returncode == 0
        elif player == "mpv":
            r = subprocess.run(["mpv","--no-video","--quiet",f"lavfi://sine=frequency=1000:duration={duration}:sample_rate=44100"],
                               timeout=duration+5)
            return r.returncode == 0
        elif player == "ffplay":
            r = subprocess.run(["ffplay","-nodisp","-autoexit","-loglevel","quiet","-f","lavfi",f"sine=frequency=1000:duration={duration}"],
                               timeout=duration+5)
            return r.returncode == 0
        else:
            # generic: ffmpeg pulse
            r = subprocess.run(
                ["ffmpeg","-hide_banner","-loglevel","error","-f","lavfi","-i",f"sine=frequency=1000:duration={duration}","-filter:a",vol_filter,"-f","pulse","default"],
                timeout=duration+5)
            return r.returncode == 0
    except Exception as e:
        print(f"Test tone failed: {e}")
        return False


running = True

FEEDS = {
    4142: "Springfield (MO) Police and Fire, Greene County Sheriff",
    21738: "Pittsburgh Police, Fire and EMS",
    5688: "Sacramento County Sheriff and City Police",
    19917: "Carroll County (MD) Fire and EMS",
    11446: "Cleveland Police and Metro Housing Authority",
    41336: "Chemung County (NY) Police and Fire",
    5725: "Des Moines Police Dispatch 1",
    5974: "Richland County (OH) Public Safety",
    6007: "Jefferson County (NY) Police, Fire and EMS",
    9119: "Bradley County (TN) Sheriff, Cleveland Police",
    9809: "Frederick County (MD) Sheriff, Fire and EMS",
    10911: "Eastern Upper Peninsula (MI) Public Safety",
    11208: "Columbus Police Dispatch - Citywide",
    13671: "Detroit Police Dispatch",
    13928: "Marion County (OH) Public Safety",
    14395: "Lincoln (NE) Police and Fire, Lancaster County Sheriff",
    16120: "Dorchester County (SC) Fire and EMS",
    16904: "Outagamie County (WI) Public Safety",
    188: "Allen County (OH) Public Safety",
    20884: "Schuylkill County (PA) Fire",
    21385: "Isabella County (MI) Police and Fire",
    21905: "Elkhart County (IN) Police, Fire and EMS",
    22101: "Franklin County (PA) Fire and EMS Alerts",
    23096: "Monroe County (MI) Sheriff, Police, Fire and EMS",
    24330: "Downriver (MI) Public Safety",
    24391: "Brunswick County (NC) Sheriff, Fire and EMS",
    24798: "Muskingum County (OH) Sheriff, Fire and EMS",
    25304: "Terre Haute (IN) Public Safety",
    26366: "Sandusky County (OH) Sheriff, Fire and EMS",
    26933: "Buffalo (NY) Police, Fire and EMS",
    30589: "Jackson County (MI) Public Safety",
    31838: "Rutherford County (NC) Sheriff, Fire and EMS",
    32252: "Toledo (OH) Police Central Dispatch",
    32602: "Indianapolis Metropolitan Police",
    32623: "Temiskaming District (ON) Police, Fire and EMS",
    33371: "Clear Creek County (CO) Law Enforcement, Fire, EMS",
    35154: "Rockingham County (NC) Public Safety",
    38096: "Fayette County (PA) Public Safety Dispatch",
    38965: "Rock County (WI) Public Safety",
    38966: "South Bend (IN) Public Safety",
    40688: "Mesa County (CO) and Grand Junction Police, Fire and EMS",
    41473: "Onondaga County (NY) Public Safety",
    41475: "Oswego County (NY) Public Safety",
    41557: "Greater Lansing Area (MI) Public Safety",
    43441: "Armstrong County (PA) Public Safety",
    1005: "Tioga County (PA) Police, Fire and EMS",
    1656: "Juniata County (PA) Fire and EMS",
    3178: "Essex County (NY) Police, Fire, and EMS",
    3737: "Westmoreland County (PA) Public Safety",
    5266: "Ionia County (MI) Sheriff, Fire and EMS",
    41210: "Chicago Police Citywide Dispatch",
    32889: "Houston Police All Districts",
    12145: "Phoenix Police",
    4603: "Philadelphia Police Citywide",
    5318: "Dallas Police Central Dispatch",
    43758: "Austin Combined Law / Fire / EMS",
    215: "Memphis Police and Shelby County Sheriff",
    40593: "Baltimore City Police",
    9840: "Milwaukee County Law Enforcement",
    40168: "Seattle Downtown Law Enforcement",
    45596: "Miami Police Central Dispatch",
    40184: "NYPD Citywide 1 (Manhattan/Brooklyn)",
    1189: "NYPD Bronx/Manhattan Transit",
    26569: "LAPD Dispatch - Valley Bureau",
    2846: "Los Angeles City Fire",
    13549: "Fresno City Police, Fire and EMS",
    318: "Oklahoma City Area Police and Fire",
    20766: "Portland (OR) Area Fire and Rescue",
    26400: "Las Vegas and Clark County Fire",
    13058: "Charlotte and Mecklenburg County Fire",
    41252: "Jacksonville Fire Rescue",
    46343: "Boston Fire Department",
    36636: "Boston EMS",
    42114: "Tennessee Highway Patrol - Nashville",
    42597: "San Antonio Fire",
    10294: "San Diego City and Poway Fire",
    35626: "Atlanta Fire Rescue",
}


def signal_handler(sig, frame):
    global running
    log.info("Shutting down...")
    running = False
    sys.exit(0)


signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)


def sanitize_filename(s):
    return re.sub(r'[^\w.-]+', '_', s).strip('_')


def extract_stream_url(feed_id):
    if SESSION is None:
        raise RuntimeError("`requests` not installed -> pip install requests (see header install guide)")
    url = f"https://www.broadcastify.com/listen/feed/{feed_id}"
    resp = SESSION.get(url, timeout=15)
    resp.raise_for_status()
    if f"/feed/{feed_id}" not in resp.url:
        raise ValueError(f"Feed {feed_id} redirected to browse page")
    m = re.search(r'relayUrl:\s*"([^"]+)"', resp.text)
    if m and m.group(1):
        return m.group(1).replace("\\/", "/")
    m = re.search(r'hlsUrl:\s*"([^"]+)"', resp.text)
    if m:
        return m.group(1).replace("\\/", "/")
    raise ValueError(f"Could not extract stream URL for feed {feed_id}")


def is_termux():
    return "com.termux" in os.environ.get("PREFIX", "") or shutil.which("termux-setup-package") is not None


def detect_termux_audio():
    try:
        r = subprocess.run(
            ["ffmpeg", "-f", "opensles", "-h", "null"],
            capture_output=True, text=True, timeout=5
        )
        return "opensles"
    except Exception:
        pass
    return None

def detect_player():
    if is_termux():
        if shutil.which("ffmpeg") and detect_termux_audio():
            return "ffmpeg-termux"
        if shutil.which("mpv"):
            return "mpv"
        return None
    if shutil.which("ffmpeg") and shutil.which("paplay"):
        return "ffmpeg-paplay"
    if shutil.which("ffmpeg") and shutil.which("aplay"):
        return "ffmpeg-aplay"
    if shutil.which("mpv"):
        return "mpv"
    if shutil.which("ffplay"):
        return "ffplay"
    if shutil.which("mpg123"):
        return "mpg123"
    return None


def get_headers(feed_id):
    return (
        f"User-Agent: {USER_AGENT}\r\n"
        f"Referer: https://www.broadcastify.com/listen/feed/{feed_id}\r\n"
    )


# --- HTTP/2 HLS helpers (fix for 403 with ffmpeg's HTTP/1.1) ---
def _fetch_url(url, feed_id, binary=False):
    """Fetch URL using httpx http2 -> curl --http2 -> wget -> requests fallback.
    Broadcastify hls server returns 403 to ffmpeg/python-requests/http1.1 curl
    but succeeds with httpx http2, curl http2, and wget. See diagnostics in
    play_feed 403 investigation.
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": f"https://www.broadcastify.com/listen/feed/{feed_id}",
    }
    # 1) httpx http2 (preferred, pure python)
    if HAS_HTTPX and HAS_H2:
        try:
            with httpx.Client(http2=True, headers=headers, timeout=15, follow_redirects=True) as c:
                r = c.get(url)
                if r.status_code == 200:
                    return r.content if binary else r.text
        except Exception as e:
            log.debug("[%s] httpx fetch failed: %s", feed_id, e)
    # 2) curl (usually negotiates h2 via ALPN and bypasses WAF)
    if shutil.which("curl"):
        try:
            cmd = ["curl", "-s", "--http2", "-L", "-H", f"User-Agent: {USER_AGENT}",
                   "-H", f"Referer: https://www.broadcastify.com/listen/feed/{feed_id}", url]
            # use --http2 to force h2; fallback to default if not supported
            r = subprocess.run(cmd, capture_output=True, timeout=15)
            if r.returncode == 0 and r.stdout:
                # detect 403 html
                if not binary and b"403 Forbidden" in r.stdout[:200]:
                    raise ValueError("curl got 403")
                return r.stdout if binary else r.stdout.decode("utf-8", errors="ignore")
            # retry without --http2 flag
            cmd2 = ["curl", "-s", "-L", "-H", f"User-Agent: {USER_AGENT}",
                    "-H", f"Referer: https://www.broadcastify.com/listen/feed/{feed_id}", url]
            r = subprocess.run(cmd2, capture_output=True, timeout=15)
            if r.returncode == 0 and r.stdout and b"403 Forbidden" not in r.stdout[:200]:
                return r.stdout if binary else r.stdout.decode("utf-8", errors="ignore")
        except Exception as e:
            log.debug("[%s] curl fetch failed: %s", feed_id, e)
    # 3) wget (also bypasses; uses different TLS fingerprint)
    if shutil.which("wget"):
        try:
            cmd = ["wget", "-qO-", "--header", f"User-Agent: {USER_AGENT}",
                   "--header", f"Referer: https://www.broadcastify.com/listen/feed/{feed_id}", url]
            r = subprocess.run(cmd, capture_output=True, timeout=15)
            if r.returncode == 0 and r.stdout and b"403 Forbidden" not in r.stdout[:200]:
                return r.stdout if binary else r.stdout.decode("utf-8", errors="ignore")
        except Exception as e:
            log.debug("[%s] wget fetch failed: %s", feed_id, e)
    # 4) fallback requests (expected 403 for hls, but try anyway for relayUrl)
    try:
        resp = SESSION.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        return resp.content if binary else resp.text
    except Exception as e:
        raise RuntimeError(f"All fetch methods failed for {url}: {e}")


def _is_hls_url(url):
    return ".m3u8" in url


def save_hls_to_file(feed_id, name, stream_url, out_path):
    """Manual HLS downloader for --no-audio. Polls playlist via HTTP/2 and
    appends new .ts segments to out_path. Replaces ffmpeg -c copy which 403s."""
    base = stream_url.rsplit("/", 1)[0] + "/"
    seen = set()
    log.info("[%s] Saving HLS to %s (via HTTP/2 fetch)", name, out_path)
    # ensure file exists
    with open(out_path, "ab"):
        pass
    consecutive_empty = 0
    while running:
        try:
            playlist = _fetch_url(stream_url, feed_id, binary=False)
            lines = [l.strip() for l in playlist.splitlines() if l.strip() and not l.strip().startswith("#")]
            segs = [l for l in lines if l.endswith(".ts") or ".ts?" in l]
            if not segs:
                log.debug("[%s] No segments in playlist", name)
                consecutive_empty += 1
                if consecutive_empty > 5:
                    raise RuntimeError("Empty playlist")
                time.sleep(2)
                continue
            consecutive_empty = 0
            new_segs = [s for s in segs if s not in seen]
            for seg in new_segs:
                if not running:
                    break
                seg_url = seg if seg.startswith("http") else base + seg
                data = _fetch_url(seg_url, feed_id, binary=True)
                if data:
                    with open(out_path, "ab") as f:
                        f.write(data)
                    seen.add(seg)
                    # keep seen bounded
                    if len(seen) > 100:
                        seen = set(segs)
                else:
                    log.warning("[%s] Empty segment %s", name, seg)
            # HLS target duration is ~5s, poll every ~2s; if no new segs, wait shorter
            if not new_segs:
                time.sleep(2)
            else:
                time.sleep(1.5)
        except Exception as e:
            log.error("[%s] HLS save error: %s", name, e)
            raise


def play_hls_via_pipe(feed_id, name, stream_url, player, volume_db=0, vu=False):
    """Play HLS by fetching segments via HTTP/2 and piping concatenated TS to
    ffmpeg -> paplay/aplay. Avoids ffmpeg's own 403-prone HTTP client.
    volume_db: extra gain (e.g. 10 for quiet feeds like Allen). vu: log per-segment level."""
    base = stream_url.rsplit("/", 1)[0] + "/"
    headers = get_headers(feed_id)  # not used for HLS but kept for logging
    vol_filter = f"volume={volume_db}dB" if volume_db != 0 else "anull"
    if vu and volume_db == 0:
        # still need a filter chain for VU; use anull then volumedetect via separate probe
        pass

    # build player pipeline that reads TS from stdin
    def start_pipeline():
        # common ffmpeg args: resample to 16000 mono for aplay/paplay; apply volume
        ff_args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-probesize", "512k",
                   "-i", "-", "-map", "0:0", "-filter:a", vol_filter,
                   "-f", "s16le", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", "-"]
        if volume_db != 0:
            log.info("[%s] Applying volume boost %sdB", name, volume_db)
        if player == "ffmpeg-termux":
            audio_out = detect_termux_audio() or "opensles"
            # termux: volume via filter then output to opensles
            ff = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-probesize", "512k",
                 "-i", "-", "-map", "0:0", "-filter:a", vol_filter,
                 "-f", audio_out, "default"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return ff, None
        elif player == "ffmpeg-paplay":
            ff = subprocess.Popen(ff_args,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            pap = subprocess.Popen(
                ["paplay", "--raw", "--format=s16le", "--rate=16000", "--channels=1"],
                stdin=ff.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ff.stdout.close()
            return ff, pap
        elif player == "ffmpeg-aplay":
            ff = subprocess.Popen(ff_args,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            apl = subprocess.Popen(
                ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1"],
                stdin=ff.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ff.stdout.close()
            return ff, apl
        elif player == "mpv":
            # mpv can read from stdin via --demuxer=lavf? Use ffmpeg pipe to mpv
            # fallback: ffmpeg -> mpv via pipe not ideal; try ffplay-like with stdin
            ff = subprocess.Popen(ff_args,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            # try paplay as fallback if mpv requested but we pipe via ffmpeg
            pap_cmd = "paplay" if shutil.which("paplay") else "aplay"
            if pap_cmd == "paplay":
                pap = subprocess.Popen(
                    ["paplay", "--raw", "--format=s16le", "--rate=16000", "--channels=1"],
                    stdin=ff.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                pap = subprocess.Popen(
                    ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1"],
                    stdin=ff.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ff.stdout.close()
            return ff, pap
        elif player == "ffplay":
            # ffplay doesn't support -filter:a volume easily via stdin pipe volume, use ffmpeg pre-filter
            # Instead we already filtered in ff_args but ffplay needs separate; play via ffplay with volume
            if volume_db != 0:
                # use ffmpeg to boost then pipe to ffplay via s16le
                ff = subprocess.Popen(ff_args,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                ffp = subprocess.Popen(
                    ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", "-f", "s16le", "-ar", "16000", "-ac", "1", "-i", "-"],
                    stdin=ff.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                ff.stdout.close()
                return ff, ffp
            ff = subprocess.Popen(
                ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", "-probesize", "512k", "-i", "-"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return ff, None
        else:
            # generic ffmpeg to pulse fallback
            ff = subprocess.Popen(ff_args,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if shutil.which("paplay"):
                pap = subprocess.Popen(
                    ["paplay", "--raw", "--format=s16le", "--rate=16000", "--channels=1"],
                    stdin=ff.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                pap = subprocess.Popen(
                    ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1"],
                    stdin=ff.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ff.stdout.close()
            return ff, pap

    ff, pap = start_pipeline()
    log.info("[%s] Started HLS player: %s (HTTP/2 segment fetcher)", name, player)
    seen = set()
    consecutive_empty = 0
    try:
        while running:
            # check player health
            if ff.poll() is not None:
                err = f"ffmpeg exited with {ff.poll()}"
                if pap and pap.poll() is not None:
                    err += f", player {pap.poll()}"
                raise RuntimeError(err)
            if pap and pap.poll() is not None:
                raise RuntimeError(f"player exited with {pap.poll()}")
            try:
                playlist = _fetch_url(stream_url, feed_id, binary=False)
            except Exception as e:
                log.warning("[%s] Playlist fetch failed: %s", name, e)
                time.sleep(2)
                continue
            lines = [l.strip() for l in playlist.splitlines() if l.strip() and not l.strip().startswith("#")]
            segs = [l for l in lines if l.endswith(".ts") or ".ts?" in l]
            if not segs:
                consecutive_empty += 1
                if consecutive_empty > 10:
                    raise RuntimeError("Empty playlist for 10 polls")
                time.sleep(2)
                continue
            consecutive_empty = 0
            new_segs = [s for s in segs if s not in seen]
            if not new_segs:
                time.sleep(1.5)
                continue
            for seg in new_segs:
                if not running:
                    break
                if ff.poll() is not None or (pap and pap.poll() is not None):
                    raise RuntimeError("player died during segment fetch")
                seg_url = seg if seg.startswith("http") else base + seg
                try:
                    data = _fetch_url(seg_url, feed_id, binary=True)
                except Exception as e:
                    log.warning("[%s] Segment %s fetch failed: %s", name, seg, e)
                    continue
                if not data:
                    continue
                # VU meter: quick volumedetect per segment when --vu enabled
                if vu:
                    try:
                        vu_proc = subprocess.run(
                            ["ffmpeg","-hide_banner","-probesize","5000000","-analyzeduration","5000000","-i","-","-filter:a","volumedetect","-f","null","-"],
                            input=data, capture_output=True, timeout=5)
                        vu_text = vu_proc.stderr.decode(errors="ignore") if isinstance(vu_proc.stderr, bytes) else str(vu_proc.stderr)
                        # find last mean/max (first block is n_samples 0 with n/a, second is real)
                        means = re.findall(r"mean_volume:\s*([-\d\.]+ dB|n/a)", vu_text or "")
                        maxs = re.findall(r"max_volume:\s*([-\d\.]+ dB|n/a)", vu_text or "")
                        mean = means[-1] if means else "n/a"
                        maxv = maxs[-1] if maxs else "n/a"
                        # classify silence vs speech: max -91dB is ffmpeg's n/a, -60..-40 silence, -35..0 speech
                        try:
                            max_db = float(maxv.split()[0]) if maxv != "n/a" else -91
                        except Exception:
                            max_db = -91
                        tag = "SILENCE" if max_db < -30 else "AUDIO"
                        log.info("[%s] VU %s: mean %s max %s %s (%+gdB boost %s)", name, seg, mean, maxv, tag, volume_db, "on" if volume_db else "off")
                    except Exception as e:
                        log.debug("[%s] VU probe failed: %s", name, e)
                try:
                    ff.stdin.write(data)
                    ff.stdin.flush()
                except BrokenPipeError:
                    raise RuntimeError("ffmpeg stdin broken pipe")
                seen.add(seg)
                if len(seen) > 120:
                    seen = set(segs)
            time.sleep(0.3)
    finally:
        try:
            if ff and ff.stdin:
                ff.stdin.close()
        except Exception:
            pass
        try:
            if ff:
                ff.terminate()
                try:
                    ff.wait(timeout=2)
                except Exception:
                    ff.kill()
        except Exception:
            pass
        try:
            if pap:
                pap.terminate()
                try:
                    pap.wait(timeout=2)
                except Exception:
                    pap.kill()
        except Exception:
            pass


def play_feed(feed_id, name, no_audio=False, output_dir=None, reconnect_delay=2, player=None, volume_db=0, vu=False):
    global running
    attempt = 0

    while running:
        attempt += 1
        try:
            stream_url = extract_stream_url(feed_id)
            log.info("[%s] Connecting... (attempt %d)", name, attempt)
            safe_name = sanitize_filename(name)
            headers = get_headers(feed_id)

            # --- HLS path (current Broadcastify default) needs HTTP/2 ---
            if _is_hls_url(stream_url):
                if no_audio:
                    out_dir = output_dir or "."
                    os.makedirs(out_dir, exist_ok=True)
                    ts = time.strftime("%Y%m%d_%H%M%S")
                    out_path = os.path.join(out_dir, f"{feed_id}_{safe_name}_{ts}.mp3")
                    log.info("[%s] Saving to %s", name, out_path)
                    save_hls_to_file(feed_id, name, stream_url, out_path)
                    if running:
                        log.warning("[%s] Stream ended, reconnecting...", name)
                    continue
                else:
                    play_hls_via_pipe(feed_id, name, stream_url, player, volume_db=volume_db, vu=vu)
                    attempt = 0
                    if running:
                        log.warning("[%s] Stream ended, reconnecting...", name)
                    continue

            if no_audio:
                out_dir = output_dir or "."
                os.makedirs(out_dir, exist_ok=True)
                ts = time.strftime("%Y%m%d_%H%M%S")
                out_path = os.path.join(out_dir, f"{feed_id}_{safe_name}_{ts}.mp3")
                log.info("[%s] Saving to %s", name, out_path)
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-headers", headers,
                    "-i", stream_url,
                    "-map", "0:0", "-c", "copy",
                    out_path,
                ]
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()
                if running:
                    log.warning("[%s] Stream ended, reconnecting...", name)
                continue

            if player == "ffmpeg-termux":
                audio_out = detect_termux_audio()
                cmd = [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-headers", headers,
                    "-i", stream_url,
                    "-map", "0:0",
                    "-f", audio_out, "default",
                ]
                log.info("[%s] Started: ffmpeg (%s)", name, audio_out)
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()

            elif player == "ffmpeg-paplay":
                ffmpeg = subprocess.Popen([
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-headers", headers,
                    "-i", stream_url,
                    "-map", "0:0",
                    "-f", "s16le", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
                    "-",
                ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                player_proc = subprocess.Popen(
                    ["paplay", "--raw", "--format=s16le", "--rate=16000", "--channels=1"],
                    stdin=ffmpeg.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                ffmpeg.stdout.close()
                log.info("[%s] Started: ffmpeg + paplay", name)
                player_proc.wait()
                ffmpeg.wait()

            elif player == "ffmpeg-aplay":
                ffmpeg = subprocess.Popen([
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-headers", headers,
                    "-i", stream_url,
                    "-map", "0:0",
                    "-f", "s16le", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
                    "-",
                ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                player_proc = subprocess.Popen(
                    ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1"],
                    stdin=ffmpeg.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                ffmpeg.stdout.close()
                log.info("[%s] Started: ffmpeg + aplay", name)
                player_proc.wait()
                ffmpeg.wait()

            elif player == "mpv":
                cmd = [
                    "mpv", "--no-video", "--quiet",
                    "--http-header-fields=" + ",".join([
                        f"User-Agent: {USER_AGENT}",
                        f"Referer: https://www.broadcastify.com/listen/feed/{feed_id}",
                    ]),
                    stream_url,
                ]
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()

            elif player == "ffplay":
                cmd = [
                    "ffplay", "-nodisp", "-autoexit",
                    "-loglevel", "quiet",
                    "-headers", headers,
                    "-i", stream_url,
                ]
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()

            elif player == "mpg123":
                subprocess.Popen(["mpg123", "-q", stream_url],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()

            attempt = 0
            if running:
                log.warning("[%s] Stream ended, reconnecting...", name)

        except Exception as e:
            if not running:
                break
            log.error("[%s] %s", name, e)

        if not running:
            break

        delay = min(reconnect_delay * (attempt ** 0.5), 30)
        log.info("[%s] Reconnecting in %.0fs...", name, delay)
        time.sleep(delay)


def get_listener_count(feed_id):
    if SESSION is None:
        return None
    try:
        url = f"https://www.broadcastify.com/listen/feed/{feed_id}"
        resp = SESSION.get(url, timeout=10)
        m = re.search(r'id="lp-hero-listeners">(\d+)', resp.text)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def list_feeds():
    print(f"{'ID':>6}  {'Lstn':>5}  {'Feed Name'}")
    print("-" * 75)
    counts = {}
    with ThreadPoolExecutor(max_workers=20) as ex:
        fut_map = {ex.submit(get_listener_count, fid): fid for fid in FEEDS}
        for f in concurrent.futures.as_completed(fut_map):
            fid = fut_map[f]
            counts[fid] = f.result()
    for fid, fname in sorted(FEEDS.items()):
        c = counts.get(fid)
        cnt = f"{c:>4d}" if c is not None else "   ?"
        print(f"{fid:>6}  {cnt:>5}  {fname}")


def main():
    parser = argparse.ArgumentParser(
        description="Broadcastify Police Scanner",
        epilog=INSTALL_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("feeds", nargs="*", type=int, help="Feed IDs to listen to")
    parser.add_argument("--no-audio", "-n", action="store_true", help="Download stream to file (no audio device needed)")
    parser.add_argument("--output-dir", "-o", default=None, help="Output directory for --no-audio")
    parser.add_argument("--reconnect-delay", "-r", type=float, default=2.0, help="Base reconnect delay (default: 2)")
    parser.add_argument("--player", "-p", default=None, help="Player: ffmpeg, ffplay, mpv, mpg123 (auto-detected)")
    parser.add_argument("--list", "-l", action="store_true", help="List available feeds")
    parser.add_argument("--check-deps", action="store_true", help="Check all dependencies and print install instructions, then exit")
    parser.add_argument("--deps", action="store_true", help="Alias for --check-deps")
    parser.add_argument("--volume", type=float, default=0, help="Extra gain in dB (e.g. 10, 15 for quiet feeds like Allen County / Fresno)")
    parser.add_argument("--vu", action="store_true", help="Show per-segment VU meter (mean/max dB) to diagnose silence vs audio")
    parser.add_argument("--test-audio", action="store_true", help="Play 2s 1kHz test tone via detected player and exit (checks speakers, PipeWire/Pulse, alsa)")

    args = parser.parse_args()

    if args.test_audio:
        ok = test_audio_output(player=args.player, duration=2, volume_db=args.volume)
        sys.exit(0 if ok else 1)

    if args.check_deps or args.deps:
        ok = check_deps(verbose=True)
        sys.exit(0 if ok else 1)

    # early python-dep check before anything else (clear install hint)
    if requests is None:
        log.error("Missing Python `requests` (required)")
        print(INSTALL_HELP)
        print("Fix: pip install requests  OR  pip install --break-system-packages requests")
        sys.exit(1)
    if not (HAS_HTTPX and HAS_H2) and not shutil.which("curl") and not shutil.which("wget"):
        log.error("No HLS fetcher found: need httpx[h2]+h2 OR curl OR wget (ffmpeg alone now 403s)")
        print(INSTALL_HELP)
        print("Fix: pip install --break-system-packages \"httpx[http2]\" h2   # preferred")
        print(" OR: sudo apt install curl wget")
        # not fatal yet - _fetch_url will try and fail per-feed, but warn early
        check_deps(verbose=True)

    if args.list:
        list_feeds()
        return

    if not args.feeds:
        parser.print_usage()
        print("       python3 narcens.py --list")
        print("       python3 narcens.py --check-deps   # verify all deps + install help")
        sys.exit(1)

    log.info("Starting %d feed(s)", len(args.feeds))
    for fid in args.feeds:
        name = FEEDS.get(fid, f"Custom feed {fid}")
        log.info("  %s -> %s", fid, name)
    log.info("Press Ctrl+C to stop")

    player = args.player or detect_player()
    # --no-audio doesn't need audio player, only HLS fetcher + ffmpeg
    if args.no_audio:
        if not shutil.which("ffmpeg") and not (HAS_HTTPX or shutil.which("curl") or shutil.which("wget")):
            log.error("Missing deps for --no-audio: need ffmpeg OR httpx/curl/wget fetcher")
            check_deps(verbose=True)
            sys.exit(1)
        # use dummy player to avoid detect_player failure when only saving
        player = player or "ffmpeg-paplay"
    else:
        if not player:
            missing = []
            if not shutil.which("ffmpeg"):
                missing.append("ffmpeg (sudo apt install ffmpeg)")
            if not shutil.which("paplay") and not shutil.which("aplay"):
                missing.append("pulseaudio-utils (paplay) OR alsa-utils (aplay)  -> sudo apt install pulseaudio-utils alsa-utils")
            if not shutil.which("mpv"):
                missing.append("mpv (optional, sudo apt install mpv)")
            # python HLS fetcher hints
            if not (HAS_HTTPX and HAS_H2):
                if not shutil.which("curl"):
                    missing.append('curl with http2 (sudo apt install curl) OR pip install "httpx[http2]" h2')
                if not shutil.which("wget"):
                    pass  # wget is fallback, not required if curl present
            if missing:
                log.error("Missing dependencies: %s", " | ".join(missing))
                log.error("Install with: sudo apt update && sudo apt install ffmpeg curl wget pulseaudio-utils alsa-utils mpv mpg123")
                log.error("And: pip install --break-system-packages requests \"httpx[http2]\" h2")
                log.error("Or use --player to specify a different player, or --no-audio to just save")
                check_deps(verbose=True)
            else:
                log.error("No supported audio output found (need PulseAudio or ALSA) -> sudo apt install pulseaudio-utils alsa-utils")
                check_deps(verbose=True)
            if not player:
                sys.exit(1)

    if args.vu:
        log.info("VU meter enabled: will log per-segment mean/max dB (silence ~ -90dB, speech -35..0dB)")
    if args.volume != 0:
        log.info("Volume boost: %+gdB", args.volume)

    with ThreadPoolExecutor(max_workers=len(args.feeds)) as executor:
        futures = []
        for fid in args.feeds:
            name = FEEDS.get(fid, str(fid))
            futures.append(executor.submit(
                play_feed, fid, name,
                no_audio=args.no_audio,
                output_dir=args.output_dir,
                reconnect_delay=args.reconnect_delay,
                player=player,
                volume_db=args.volume,
                vu=args.vu,
            ))
        for f in futures:
            f.result()


if __name__ == "__main__":
    main()
