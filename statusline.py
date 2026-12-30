#!/usr/bin/env python3
"""
Claude Code statusline.
Reads the status JSON on stdin, reads cheap system metrics from /proc,
prints one compact, color-coded line.

Segments:  launch/current dir | model ctx% 5h 7d | RAM CPU DISK IO NET

Everything is configurable in the CONFIG block below.
"""
import socket
import sys, os, json, time, re, socket

HOME = os.path.expanduser("~")
CACHE_DIR = os.path.join(HOME, ".claude", "cache")

def state_path(session_id):
    """Per-session state file so concurrent Claude sessions don't stomp each
    other's cpu/net/io delta snapshots."""
    sid = re.sub(r"[^A-Za-z0-9_-]", "_", str(session_id or "default"))[:64]
    return os.path.join(CACHE_DIR, f"statusline-state-{sid}.json")

# ---------------------------------------------------------------- CONFIG ----
# Set NERD=False (or env CLAUDE_STATUSLINE_NERD=0) if you have no Nerd Font.
NERD = os.environ.get("CLAUDE_STATUSLINE_NERD", "1") != "0"
# A Nerd Font icon fills its whole cell (no trailing space needed); the
# plain-text fallback ("RAM"/"CPU"/...) still needs one to stay readable.
ICON_SEP = "" if NERD else " "

# Color thresholds (percent). >=WARN -> amber, >=BAD -> red, else grey.
SYS_WARN, SYS_BAD = 70, 80        # RAM / CPU / disk / context
USE_WARN, USE_BAD = 70, 80        # 5h / 7d subscription usage

# Minimum seconds between recomputing rate metrics (cpu/net/io). Between
# recomputes the last computed rate is reused, so the line stays stable and
# the script stays cheap even when Claude re-renders many times a second.
RATE_MIN_INTERVAL = 1.0

# Throughput thresholds for IO / network (bytes per second). Below WARN uses the
# terminal's standard color; >=WARN amber; >=BAD red.
RATE_WARN = 10 * 1024 * 1024      # 10 MiB/s
RATE_BAD  = 30 * 1024 * 1024      # 30 MiB/s

# Minimum seconds between `systemctl is-active` sweeps for the optional
# services segment. Liveness changes slowly, so a stale cache stays correct;
# this keeps us from forking systemctl on every render.
SVC_MIN_INTERVAL = 15.0

SEP = "  "                        # segment separator
# ----------------------------------------------------------------------------

# ANSI
# Intensity is flattened: DIM (faint, \033[2m) and BOLD (\033[1m) are
# neutralized to a single normal weight - some terminals render the faint/bold
# spread too harshly, so every segment shows at one intensity and color hue is
# the only signal. Restore "\033[2m"/"\033[1m" here to bring the spread back.
R   = "\033[0m"
DIM = ""
BOLD= ""
GRN = "\033[32m"
YLW = "\033[33m"
RED = "\033[31m"
CYN = "\033[36m"
BLU = "\033[34m"
MAG = "\033[35m"
LIT = "\033[97m"   # current dir, past the launch dir

def c(s, color):
    return f"{color}{s}{R}"

def pct_color(p):
    if p is None: return DIM
    if p >= SYS_BAD: return RED
    if p >= SYS_WARN: return YLW
    return DIM

def use_color(p):
    if p is None: return DIM
    if p >= USE_BAD: return RED
    if p >= USE_WARN: return YLW
    return DIM

def bat_color(pct, charging):
    # Inverted vs usage: a LOW battery is bad.
    if charging: return DIM
    if pct <= 15: return RED
    if pct <= 30: return YLW
    return DIM

def rate_color(bps):
    # Standard color until throughput crosses the amber/red thresholds.
    if bps is None: return ""
    if bps >= RATE_BAD:  return RED
    if bps >= RATE_WARN: return YLW
    return ""

# Glyphs: Nerd Font v3 (Font Awesome core + Material 8-hex), with plain fallbacks.
if NERD:
    G = {
        "cur":    "",                # (no icon)
        "model":  "",                # (no icon)
        "ctx":    "",                # (no icon)
        "t5h":    "",                # (no icon)
        "t7d":    "",                # (no icon)
        "bat":    "",                # (chosen by level, see bat_glyph)
        "ram":    "\U000F0F58",      # md memory
        "cpu":    "\U000F061A",      # md chip
        "disk":   "\U000F02CA",      # md harddisk
        "io":     "",          # fa exchange
        "net":    "\U000F0200",      # md ethernet
        "calls":  "\U000F06A9",      # md robot
        "tools":  "\U000F05B7",      # md wrench
        "misses": "\U000F0A39",      # md database-remove
        "sessions": "\U000F000E",    # md account-multiple
        "ssh":    "\U000F018D",      # md console
        "shield": "\U000F0498",      # md shield
        "shieldoff": "\U000F099E",   # md shield-off
    }
else:
    G = {
        "cur": "D", "model": "M", "ctx": "ctx",
        "t5h": "5h", "t7d": "7d", "bat": "BAT", "ram": "RAM", "cpu": "CPU",
        "disk": "DSK", "io": "IO", "net": "NET", "calls": "CALL", "tools": "TOOL", "misses": "MISS", "sessions": "SES", "ssh": "SSH", "shield": "SSHD", "shieldoff": "NOSSHD",
    }

# -------------------------------------------------------------- helpers ----
def human(n):
    """Bytes -> fixed 4-char string (net/disk IO only) so these fast-changing
    rates never reflow the statusline. Natural forms stay readable: <10 shows
    one decimal (1.5K), 100-999 an integer (120K, 823B). The awkward 10-99 band
    is two significant digits - one char short of the others - so instead of
    padding with a space it rolls up to a leading-dot fraction of the next unit
    (12K -> .01M). Rolls at 999.5 so the number is always exactly 3 chars."""
    n = float(n)
    i = 0
    units = ("B", "K", "M", "G", "T")
    while n >= 999.5 and i < 4:
        n /= 1024.0
        i += 1
    if n < 9.95:
        return f"{n:.1f}{units[i]}"
    if n < 99.5 and i < 4:
        return f".{round(n / 1024.0 * 100.0):02d}{units[i + 1]}"
    return f"{n:.0f}{units[i]}"

def gb(n):
    return f"{n/1e9:.1f}G"

def human_tok(n):
    """Token count -> compact decimal string (200000 -> "200K", 1000000 -> "1.0M")."""
    n = float(n)
    for unit in ("", "K", "M"):
        if n < 1000 or unit == "M":
            if unit == "":
                return f"{int(n)}"
            if n < 10:
                return f"{n:.1f}{unit}"
            return f"{int(round(n))}{unit}"
        n /= 1000.0

EFFORT_ABBR = {"low": "lo", "medium": "md", "high": "hi", "xhigh": "xh", "max": "mx"}

def get_user_host():
    """"user@host", env + gethostname() only - no pwd/NSS lookups.
    CLAUDE_STATUSLINE_HOST replaces the host part (a short nickname);
    otherwise the mDNS ".local" macOS appends is dropped."""
    user = os.environ.get("USER") or os.environ.get("LOGNAME")
    if not user:
        return None
    host = os.environ.get("CLAUDE_STATUSLINE_HOST")
    if not host:
        try:
            host = socket.gethostname()
        except OSError:
            return None
        if len(host) > 6 and host.endswith(".local"):
            host = host[:-6]
    return f"{user}@{host}"

def shorten(path, maxlen=30):
    if not path:
        return ""
    if path == HOME:
        return "~"
    if path.startswith(HOME + "/"):
        path = "~" + path[len(HOME):]
    if len(path) <= maxlen:
        return path
    parts = path.split("/")
    if len(parts) <= 3:
        return path
    # keep leading ~ or first element + last two
    head = parts[0] if parts[0] in ("~", "") else parts[0]
    tail = "/".join(parts[-2:])
    return f"{head}/…/{tail}"

def lit_from(cur, launch, shown):
    """LABEL: path-lit. Where the part of shown below launch starts; -1 = not inside."""
    base = "" if launch == "/" else launch
    if not cur.startswith(base + "/"):
        return -1
    at = len(shown) - len(cur[len(base):])
    gap = shown.find("/…/")
    if gap >= 0 and at < gap + 2:
        at = gap if base in ("", HOME) else gap + 2
    return max(at, 0)

def call_counts(path):
    """LABEL: call-counts. (model calls, tool calls, cache misses) in a transcript."""
    calls = tools = misses = 0
    last = ""
    try:
        with open(path, encoding="utf-8", errors="replace", newline="\n") as f:
            for line in f:
                if not line.endswith("\n") or '"assistant"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                msg = d.get("message") or {}
                if d.get("type") != "assistant" or msg.get("model") == "<synthetic>":
                    continue
                if msg.get("id") and msg["id"] != last:
                    last = msg["id"]
                    calls += 1
                    misses += bool((msg.get("diagnostics") or {}).get("cache_miss_reason"))
                tools += sum(b.get("type") == "tool_use" for b in msg.get("content") or [])
    except (OSError, TypeError):
        pass
    return calls, tools, misses

def fmt_delta(seconds):
    """Seconds -> 2d13h / 3h8m / 8m / <1m / now."""
    if seconds is None:
        return "?"
    s = int(seconds)
    if s <= 0:
        return "now"
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:  return f"{d}d{h}h"
    if h:  return f"{h}h{m}m"
    if m:  return f"{m}m"
    return "<1m"

def parse_reset(v):
    """resets_at -> seconds until reset. Accepts epoch (s or ms) or ISO8601."""
    if v is None:
        return None
    now = time.time()
    try:
        n = float(v)
        if n > 1e12:      # ms
            n /= 1000.0
        return n - now
    except (TypeError, ValueError):
        pass
    try:
        s = str(v).replace("Z", "+00:00")
        import datetime as dt
        t = dt.datetime.fromisoformat(s)
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.timestamp() - now
    except Exception:
        return None

def dig(d, *path, default=None):
    cur = d
    for k in path:
        if isinstance(cur, dict) and k in cur:
            cur = cur[k]
        else:
            return default
    return cur

# ------------------------------------------------------------ /proc read ----
def read_battery():
    """Return (percent, charging) or (None, None) if no battery. Set
    CLAUDE_STATUSLINE_BATTERY=0 to force-hide the segment on machines with a
    phantom/synthetic battery (Hyper-V and other VMs pass through an ACPI
    battery node that reads a static charge with status 'Unknown')."""
    if os.environ.get("CLAUDE_STATUSLINE_BATTERY", "1") == "0":
        return None, None
    base = None
    psdir = "/sys/class/power_supply"
    try:
        for name in sorted(os.listdir(psdir)):
            if name.startswith("BAT") and os.path.exists(f"{psdir}/{name}/capacity"):
                base = f"{psdir}/{name}"
                break
    except OSError:
        return None, None
    if not base:
        return None, None
    try:
        with open(base + "/capacity") as f:
            pct = int(f.read().strip())
    except (OSError, ValueError):
        return None, None
    status = ""
    try:
        with open(base + "/status") as f:
            status = f.read().strip()
    except OSError:
        pass
    return pct, status in ("Charging", "Full")

def read_cpu_temp():
    """CPU package temperature in Celsius, or None (non-Intel, no such sensor)."""
    try:
        for name in sorted(os.listdir("/sys/class/thermal")):
            if not name.startswith("thermal_zone"):
                continue
            try:
                with open(f"/sys/class/thermal/{name}/type") as f:
                    if f.read().strip() != "x86_pkg_temp":
                        continue
                with open(f"/sys/class/thermal/{name}/temp") as f:
                    return int(f.read().strip()) / 1000.0
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    return None

ACTIVE_SESSION_WINDOW = 10.0   # seconds; matches refreshInterval:1 polling with margin
STALE_CLEANUP_AGE = 300.0      # seconds; well past the window = a session that ended uncleanly

def count_active_sessions(self_path):
    """Every open Claude Code session touches its own state file roughly
    every refreshInterval (1s), so a fresh mtime is a reliable proxy for
    "still open" - closed sessions age out within ACTIVE_SESSION_WINDOW.
    Files well past that are opportunistically unlinked (a killed terminal
    or crash leaves one behind forever otherwise)."""
    try:
        entries = os.listdir(CACHE_DIR)
    except OSError:
        return 1
    now = time.time()
    count = 0
    for name in entries:
        if not (name.startswith("statusline-state-") and name.endswith(".json")):
            continue
        full = os.path.join(CACHE_DIR, name)
        if full == self_path:
            continue
        try:
            age = now - os.stat(full).st_mtime
        except OSError:
            continue
        if age < ACTIVE_SESSION_WINDOW:
            count += 1
        elif age > STALE_CLEANUP_AGE:
            try:
                os.unlink(full)
            except OSError:
                pass
    return count + 1

# md battery ramp, 11 steps (0/10/../100), discharging and charging variants.
# Finer-grained than Font Awesome's 5-step ramp - matches the displayed % more closely.
BAT_RAMP = [0xF008E, 0xF007A, 0xF007B, 0xF007C, 0xF007D,
            0xF007E, 0xF007F, 0xF0080, 0xF0081, 0xF0082, 0xF0079]
BAT_CHG_RAMP = [0xF089F, 0xF089C, 0xF0086, 0xF0087, 0xF0088,
                0xF089D, 0xF0089, 0xF089E, 0xF008A, 0xF008B, 0xF0084]

def bat_glyph(pct, charging):
    if not NERD:
        return G["bat"]                      # "BAT"
    idx = (pct + 5) // 10
    idx = 0 if idx < 0 else 10 if idx > 10 else idx
    return chr((BAT_CHG_RAMP if charging else BAT_RAMP)[idx])

def read_mem():
    total = avail = None
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    total = int(line.split()[1]) * 1024
                elif line.startswith("MemAvailable:"):
                    avail = int(line.split()[1]) * 1024
                if total and avail:
                    break
    except OSError:
        return None, None
    if not total:
        return None, None
    used_pct = (total - avail) / total * 100.0
    return used_pct, avail  # avail bytes = "free"

def read_cpu_snapshot():
    try:
        with open("/proc/stat") as f:
            parts = f.readline().split()
        vals = list(map(int, parts[1:]))
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
        total = sum(vals)
        return total, idle
    except (OSError, ValueError, IndexError):
        return None

def read_net_snapshot():
    rx = tx = 0
    try:
        with open("/proc/net/dev") as f:
            for line in f.readlines()[2:]:
                iface, _, rest = line.partition(":")
                iface = iface.strip()
                if iface == "lo" or iface.startswith(("veth", "docker", "br-", "vnet")):
                    continue
                fields = rest.split()
                if len(fields) >= 9:
                    rx += int(fields[0])
                    tx += int(fields[8])
    except (OSError, ValueError):
        return None
    return rx, tx

DISK_RE = re.compile(r"^(nvme\d+n\d+|sd[a-z]+|vd[a-z]+|mmcblk\d+|xvd[a-z]+)$")
def read_io_snapshot():
    rd = wr = 0
    try:
        with open("/proc/diskstats") as f:
            for line in f:
                p = line.split()
                if len(p) < 10:
                    continue
                name = p[2]
                if not DISK_RE.match(name):
                    continue
                rd += int(p[5]) * 512    # sectors read
                wr += int(p[9]) * 512    # sectors written
    except (OSError, ValueError):
        return None
    return rd, wr

def read_disk():
    try:
        st = os.statvfs("/")
    except OSError:
        return None, None
    total = st.f_blocks * st.f_frsize
    free  = st.f_bfree  * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    used  = total - free
    denom = used + avail
    pct = used / denom * 100.0 if denom else 0.0
    return pct, avail

def loadavg_pct():
    try:
        with open("/proc/loadavg") as f:
            one = float(f.read().split()[0])
        n = os.cpu_count() or 1
        return one / n * 100.0
    except (OSError, ValueError):
        return None

# ---------------------------------------------------------------- state ----
def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}

def save_state(path, st):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, path)
    except OSError:
        pass

def rate_metrics(state):
    """Compute cpu%, net rx/tx B/s, io r/w B/s using deltas vs saved state.
    Reuses cached results if the last sample is younger than RATE_MIN_INTERVAL."""
    now = time.time()
    prev_ts = state.get("ts", 0)
    dt = now - prev_ts
    cached = state.get("rates", {})

    cpu_now = read_cpu_snapshot()
    net_now = read_net_snapshot()
    io_now  = read_io_snapshot()

    # Not enough time elapsed -> reuse last computed rates, keep old snapshot.
    if cached and dt < RATE_MIN_INTERVAL and dt >= 0:
        return cached, state  # unchanged state

    rates = dict(cached)  # start from last known so we never regress to blank

    # CPU
    pc = state.get("cpu")
    if cpu_now and pc and dt > 0:
        dtot = cpu_now[0] - pc[0]
        didle = cpu_now[1] - pc[1]
        if dtot > 0:
            rates["cpu"] = max(0.0, min(100.0, (1 - didle / dtot) * 100.0))

    # NET
    pn = state.get("net")
    if net_now and pn and dt > 0:
        rates["rx"] = max(0.0, (net_now[0] - pn[0]) / dt)
        rates["tx"] = max(0.0, (net_now[1] - pn[1]) / dt)

    # IO
    pio = state.get("io")
    if io_now and pio and dt > 0:
        rates["ior"] = max(0.0, (io_now[0] - pio[0]) / dt)
        rates["iow"] = max(0.0, (io_now[1] - pio[1]) / dt)

    new_state = {
        "ts": now,
        "cpu": cpu_now or state.get("cpu"),
        "net": net_now or state.get("net"),
        "io":  io_now  or state.get("io"),
        "rates": rates,
    }
    return rates, new_state

# ------------------------------------------------------------- services ----
# Optional, opt-in "stack health" segment: one colored dot per service, green
# when the systemd unit is active, red otherwise. Driven by a gitignored
# config file (one `label unit [icon]` line each). No config file -> the
# segment is omitted entirely, so anyone without one pays nothing. Liveness is
# a single cached `systemctl is-active` for all units at once, refreshed at
# most every SVC_MIN_INTERVAL through a shared tmpfs cache, so a burst of
# renders never forks systemctl.

def state_dir():
    """RAM-backed dir, chosen identically to the C port so the services cache
    round-trips byte-for-byte between them."""
    rt = os.environ.get("XDG_RUNTIME_DIR")
    if rt and os.access(rt, os.W_OK):
        return rt
    if os.access("/dev/shm", os.W_OK):
        return "/dev/shm"
    return CACHE_DIR

def services_config_path():
    p = os.environ.get("CLAUDE_STATUSLINE_SERVICES")
    if p:
        return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "services.conf")

def profile_config_path():
    p = os.environ.get("CLAUDE_STATUSLINE_PROFILE")
    if p:
        return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "profile.conf")

ACCENTS = {"red": RED, "green": GRN, "yellow": YLW,
           "blue": BLU, "magenta": MAG, "cyan": CYN}

def load_accent():
    """Prefix color for this session's CLAUDE_CONFIG_DIR; DIM if no rule."""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or "-"
    cfg = cfg.rstrip("/") or "/"
    cfgbase = os.path.basename(cfg) or cfg
    try:
        with open(profile_config_path()) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                if len(parts) < 2:
                    continue
                if parts[0] not in (cfg, cfgbase):
                    continue
                return ACCENTS.get(parts[1], DIM)
    except OSError:
        pass
    return DIM

def decode_icon(tok):
    """'U+F013' / '0xF013' -> the glyph; any other token is a literal glyph."""
    if len(tok) > 2 and tok[0] in "Uu" and tok[1] == "+":
        try: return chr(int(tok[2:], 16))
        except ValueError: return tok
    if len(tok) > 2 and tok[0] == "0" and tok[1] in "xX":
        try: return chr(int(tok[2:], 16))
        except ValueError: return tok
    return tok

def load_services():
    """Parse the config into [(label, unit, icon_glyph)]; [] if no file."""
    out = []
    try:
        with open(services_config_path()) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                if len(parts) < 2:
                    continue
                icon = decode_icon(parts[2]) if len(parts) >= 3 else ""
                out.append((parts[0], parts[1], icon))
    except OSError:
        return []
    return out

def svc_cache_path():
    return os.path.join(state_dir(), "claude-statusline-svc.dat")

def load_svc_cache():
    """-> (ts, {unit: active_bool}); (0, {}) if absent/unparseable."""
    try:
        with open(svc_cache_path()) as f:
            parts = f.read().split()
    except OSError:
        return 0.0, {}
    if not parts:
        return 0.0, {}
    try:
        ts = float(parts[0])
    except ValueError:
        return 0.0, {}
    m = {}
    for tok in parts[1:]:
        unit, sep, st = tok.rpartition(":")
        if sep:
            m[unit] = (st == "1")
    return ts, m

def save_svc_cache(pairs):
    line = ("%.6f " % time.time()) + " ".join("%s:%d" % (u, 1 if a else 0) for u, a in pairs)
    path = svc_cache_path()
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(line + "\n")
        os.replace(tmp, path)
    except OSError:
        pass

def query_services(units):
    """One `systemctl is-active u...` for all units -> [bool] by index. Any
    failure (no systemd, exec error, timeout) reads as all-down."""
    import subprocess
    try:
        p = subprocess.run(["systemctl", "is-active", *units],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=2)
        lines = p.stdout.decode("utf-8", "replace").splitlines()
    except Exception:
        lines = []
    return [i < len(lines) and lines[i].strip() == "active" for i in range(len(units))]

def services_segment():
    svcs = load_services()
    if not svcs:
        return None
    units = [u for _, u, _ in svcs]
    ts, cache = load_svc_cache()
    now = time.time()
    if 0 <= now - ts < SVC_MIN_INTERVAL and all(u in cache for u in units):
        states = [cache[u] for u in units]
    else:
        states = query_services(units)
        save_svc_cache(list(zip(units, states)))
    parts = []
    for (label, unit, icon), active in zip(svcs, states):
        text = icon if (NERD and icon) else label
        parts.append(c(text, GRN if active else RED))
    return " ".join(parts)

# ----------------------------------------------------------------- main ----
def ssh_in():
    # LABEL: ssh-in - (peer addresses connected to local port 22, is it listening)
    peers, listening = [], False
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as f:
                rows = [l.split() for l in f.readlines()[1:]]
        except OSError:
            continue
        for r in rows:
            if not r[1].endswith(":0016"):
                continue
            listening |= r[3] == "0A"
            if r[3] == "01":
                h = r[2].split(":")[0]
                raw = b"".join(int(h[i:i + 8], 16).to_bytes(4, sys.byteorder) for i in range(0, len(h), 8))
                ip = socket.inet_ntop(socket.AF_INET if len(raw) == 4 else socket.AF_INET6, raw)
                peers.append(ip.removeprefix("::ffff:"))
    return peers, listening

def utc_link(text):
    # hovering the local clock or date shows UTC (OSC 8)
    utc = time.strftime("%-d%b%H:%MZ", time.gmtime())
    return f"\033]8;;utc:{utc}\033\\" + c(text, DIM) + "\033]8;;\033\\"

def claude_pid():
    # Claude's pid, the number in its cbus box: our parent, or the shell's
    # parent if Claude ran us through sh -c.
    p = os.getppid()
    try:
        if open(f"/proc/{p}/comm").read() in ("sh\n", "bash\n", "dash\n"):
            p = int(open(f"/proc/{p}/stat").read().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return p

def local_ip():
    # address on the default route; a UDP connect sends nothing. Empty when offline.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return ""

# ---------------------------------------------------------------- macOS ----
# LABEL: macos-port. No /proc or /sys: the reference asks the stock tools
# (vm_stat, netstat, ioreg, pmset, ps) for the same kernel counters the C
# port reads from sysctl, Mach and IOKit directly, and the readers above are
# swapped for these. CPU temperature has no public API on Apple Silicon.
if sys.platform == "darwin":
    import subprocess

    def _out(*argv):
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=2).stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    def read_battery():
        if os.environ.get("CLAUDE_STATUSLINE_BATTERY", "1") == "0":
            return None, None
        m = re.search(r"InternalBattery\S*\s.*?(\d+)%;\s*([^;]+);", _out("pmset", "-g", "batt"))
        if not m:
            return None, None
        # "Full" on Linux = charged on AC; held at a limit ("not charging") is neither
        return int(m.group(1)), m.group(2).strip() in ("charging", "charged", "finishing charge")

    def read_cpu_temp():
        return None

    def read_mem():
        # Activity Monitor's "Memory Used": app memory + wired + compressed
        vm = _out("vm_stat")
        page = re.search(r"page size of (\d+)", vm)
        try:
            total = int(_out("sysctl", "-n", "hw.memsize"))
        except ValueError:
            return None, None
        if not page or not total:
            return None, None
        def pages(label):
            m = re.search(re.escape(label) + r":\s+(\d+)", vm)
            return int(m.group(1)) if m else 0
        used = (pages("Anonymous pages") - pages("Pages purgeable") + pages("Pages wired down")
                + pages("Pages occupied by compressor")) * int(page.group(1))
        used = min(used, total)
        return used / total * 100.0, total - used

    def read_cpu_snapshot():
        try:
            import ctypes
            libc = ctypes.CDLL(None)
            ticks = (ctypes.c_uint * 4)()            # user system idle nice
            n = ctypes.c_uint(4)
            if libc.host_statistics(libc.mach_host_self(), 3, ticks, ctypes.byref(n)):  # HOST_CPU_LOAD_INFO
                return None
            return sum(ticks), ticks[2]
        except (OSError, AttributeError):
            return None

    def read_net_snapshot():
        # loopback, VPN tunnels and bridges carry traffic already counted on en*
        rows = _out("netstat", "-ibn").splitlines()[1:]
        if not rows:
            return None
        rx = tx = 0
        for line in rows:
            p = line.split()
            if len(p) < 8 or not p[2].startswith("<Link#"):
                continue
            if p[0].rstrip("*").startswith(("lo", "utun", "bridge", "gif", "stf")):
                continue
            rx += int(p[-5])                          # Ibytes (Opkts Oerrs Obytes Coll follow)
            tx += int(p[-2])                          # Obytes
        return rx, tx

    def read_io_snapshot():
        out = _out("ioreg", "-r", "-c", "IOBlockStorageDriver", "-k", "Statistics", "-w0")
        if not out:
            return None
        rd = sum(map(int, re.findall(r'"Bytes \(Read\)"=(\d+)', out)))
        wr = sum(map(int, re.findall(r'"Bytes \(Write\)"=(\d+)', out)))
        return rd, wr

    def loadavg_pct():
        try:
            return os.getloadavg()[0] / (os.cpu_count() or 1) * 100.0
        except OSError:
            return None

    def ssh_in():
        peers, listening = [], False
        for line in _out("netstat", "-anp", "tcp").splitlines():
            p = line.split()
            if len(p) < 6 or not p[0].startswith("tcp") or not p[3].endswith(".22"):
                continue
            listening |= p[5] == "LISTEN"
            if p[5] == "ESTABLISHED":
                peers.append(p[4].rsplit(".", 1)[0])
        return peers, listening

    def claude_pid():
        p = os.getppid()
        try:
            name, pp = _out("ps", "-o", "ucomm=,ppid=", "-p", str(p)).split()
            if name in ("sh", "bash", "dash"):
                p = int(pp)
        except ValueError:
            pass
        return p

def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except Exception:
        data = {}

    segs = []

    # --- dirs ---
    userhost = get_user_host()
    prefix = (f"\033]8;;ip:{local_ip()},session-pid:{claude_pid()}\033\\" + c(userhost, load_accent())
              + "\033]8;;\033\\" + c(":", load_accent())) if userhost else ""  # hover: pid

    current = dig(data, "workspace", "current_dir") or data.get("cwd") or os.getcwd()
    launch  = dig(data, "workspace", "project_dir") or current
    current, launch = os.path.normpath(current), os.path.normpath(launch)
    cur_s = shorten(current)
    dirs = prefix + (c(G["cur"], CYN) + " " if G["cur"] else "")
    lit = lit_from(current, launch, cur_s)
    if current == launch:
        dirs += c(cur_s, BOLD)
    elif lit >= 0:                            # one path, the new part lit
        dirs += c(cur_s[:lit], DIM) + c(cur_s[lit:], LIT)
    else:                                     # elsewhere: both paths
        dirs += c(shorten(launch), DIM) + " " + c(cur_s, LIT)
    segs.append(dirs)

    # --- model + context + usage ---
    model = dig(data, "model", "display_name") or dig(data, "model", "id") or "?"
    mstr = c(model, BOLD)
    if G["model"]:
        mstr = c(G["model"], MAG) + " " + mstr
    mid = [mstr]

    level = dig(data, "effort", "level")
    if isinstance(level, str) and level:
        mid.append(c(EFFORT_ABBR.get(level, level), DIM))

    ctx = dig(data, "context_window", "used_percentage")
    if ctx is None:
        ctx = dig(data, "context_window", "usedPercentage")
    if isinstance(ctx, (int, float)):
        cstr = c(f"{int(round(ctx))}%", pct_color(ctx))
        if G["ctx"]:
            cstr = c(G["ctx"], DIM) + cstr
        size = dig(data, "context_window", "context_window_size")
        if isinstance(size, (int, float)):
            cstr += c(human_tok(size), DIM)
        mid.append(cstr)

    # LABEL: usage-runway: the limits only reach the statusline; leave them for the prompt-context hook (C: usage_dump)
    lines = ""
    for node in ("five_hour", "seven_day"):
        used = dig(data, "rate_limits", node, "used_percentage")
        if used is None:
            used = dig(data, "rate_limits", node, "usedPercentage")
        if isinstance(used, (int, float)):
            reset = dig(data, "rate_limits", node, "resets_at")
            if reset is None:
                reset = dig(data, "rate_limits", node, "resetsAt")
            left = parse_reset(reset)
            lines += f"{node} {used:.1f} {(time.time() + left) if left is not None else 0:.0f}\n"
    if lines:
        upath = os.path.join(state_dir(), "claude-usage.txt")
        try:
            old = open(upath).read()
        except OSError:
            old = None
        if old != lines:
            try:
                with open(upath + ".tmp", "w") as f:
                    f.write(lines)
                os.replace(upath + ".tmp", upath)
            except OSError:
                pass

    def usage_seg(node, glyph):
        used = dig(data, "rate_limits", node, "used_percentage")
        if used is None:
            used = dig(data, "rate_limits", node, "usedPercentage")
        if not isinstance(used, (int, float)):
            return None
        reset = dig(data, "rate_limits", node, "resets_at")
        if reset is None:
            reset = dig(data, "rate_limits", node, "resetsAt")
        delta = parse_reset(reset)
        col = use_color(used)
        label = fmt_delta(delta)
        out = c(f"{int(round(used))}%", col) + c(f"{label}", DIM)
        if glyph:
            out = c(glyph, DIM) + out
        return out

    for node, glyph in (("five_hour", G["t5h"]), ("seven_day", G["t7d"])):
        s = usage_seg(node, glyph)
        if s:
            mid.append(s)
    calls, tools, misses = call_counts(data.get("transcript_path"))
    if calls:
        mid.append(f"\033]8;;session:{calls}-model-calls,{tools}-tool-calls,{misses}-cache-misses\033\\"
                   + c(f"{calls}{ICON_SEP}{G['calls']} {tools}{ICON_SEP}{G['tools']} {misses}{ICON_SEP}{G['misses']}", DIM)
                   + "\033]8;;\033\\")
    segs.append(" ".join(mid))

    # --- services (optional, opt-in via services.conf) ---
    svc = services_segment()
    if svc:
        segs.append(svc)

    # --- system metrics ---
    sfile = state_path(data.get("session_id"))
    state = load_state(sfile)
    rates, new_state = rate_metrics(state)
    battery_changed = False

    # Session count is only refreshed alongside the other rates (same
    # RATE_MIN_INTERVAL gate) - a burst of renders reuses the cached count
    # instead of re-scanning the state dir every time.
    if new_state is not state or "sessions" not in new_state:
        new_state["sessions"] = count_active_sessions(sfile)
    sessions = new_state["sessions"]

    sysparts = []

    ssh_from, ssh_open = ssh_in()
    ssh_n = len(ssh_from)              # LABEL: ssh-in
    if ssh_open:
        why = (f"ssh-toggle:red,connected-from-{','.join(ssh_from)},ctrl-click-to-disable" if ssh_n
               else "ssh-toggle:amber,open-nobody-connected,ctrl-click-to-disable")  # hover text
        sysparts.append(f"\033]8;;{why}\033\\" + c(G["shield"], RED if ssh_n else YLW) + "\033]8;;\033\\")
    elif os.access("/usr/sbin/sshd", os.X_OK):  # installed but off
        sysparts.append("\033]8;;ssh-toggle:off,ctrl-click-to-enable\033\\" + c(G["shieldoff"], DIM) + "\033]8;;\033\\")

    bat_pct, bat_chg = read_battery()
    if bat_pct is not None:
        bcol = bat_color(bat_pct, bat_chg)
        seg = c(f"{bat_pct}%", bcol) + ICON_SEP + c(bat_glyph(bat_pct, bat_chg), bcol)

        # The trigger is the charging -> discharging transition, not the
        # percentage: unplugging while the fuel gauge still reads a stale
        # 100% must start the clock immediately, not whenever the number
        # finally catches up. tainted tracks "still mid-charge, hasn't
        # reached >=99% this cycle" - re-anchoring full_ts only fires when we
        # go on-battery in a clean (untainted) state. Both fields are set
        # unconditionally on charging renders and edge-triggered on
        # discharging ones, so a long steady stretch at 100% (or at any fixed
        # discharging %) touches neither field again - no writes.
        now = time.time()
        orig_full_ts = state.get("full_ts", 0)
        orig_tainted = state.get("tainted", False)
        orig_was_charging = state.get("was_charging", False)
        full_ts, tainted = orig_full_ts, orig_tainted
        if bat_chg:
            tainted = bat_pct < 99
        elif orig_was_charging and not tainted:
            full_ts = now
        new_state["full_ts"] = full_ts
        new_state["tainted"] = tainted
        new_state["was_charging"] = bat_chg
        battery_changed = (full_ts != orig_full_ts or tainted != orig_tainted
                            or bat_chg != orig_was_charging)
        if full_ts and not tainted and not bat_chg:
            seg += ICON_SEP + c(fmt_delta(now - full_ts), DIM)
        sysparts.append(seg)

    if new_state is not state or battery_changed:
        save_state(sfile, new_state)

    ram_pct, ram_free = read_mem()
    if ram_pct is not None:
        sysparts.append(c(f"{int(round(ram_pct))}%", pct_color(ram_pct)) + ICON_SEP +
                        c(G["ram"], DIM) + ICON_SEP +
                        c(f"{gb(ram_free)}", DIM))

    cpu = rates.get("cpu")
    if cpu is None:
        cpu = loadavg_pct()   # first-render fallback until a delta exists
    if cpu is not None:
        cpu_seg = c(f"{int(round(cpu)):02d}%", pct_color(cpu)) + ICON_SEP + c(G["cpu"], DIM)
        tempc = read_cpu_temp()
        if tempc is not None:
            cpu_seg += ICON_SEP + c(f"{int(round(tempc))}°C", DIM)
        sysparts.append(cpu_seg)

    disk_pct, disk_free = read_disk()
    if disk_pct is not None:
        sysparts.append(c(f"{int(round(disk_pct))}%", pct_color(disk_pct)) + ICON_SEP +
                        c(G["disk"], DIM) + ICON_SEP +
                        c(f"{gb(disk_free)}", DIM))

    if "ior" in rates or "iow" in rates:
        iorb = rates.get("ior", 0); iowb = rates.get("iow", 0)
        sysparts.append(c("R", DIM) + c(human(iorb), rate_color(iorb)) + ICON_SEP +
                        c(G["io"], DIM) + ICON_SEP +
                        c("W", DIM) + c(human(iowb), rate_color(iowb)))

    if "rx" in rates or "tx" in rates:
        rxb = rates.get("rx", 0); txb = rates.get("tx", 0)
        sysparts.append(c(f"↓{human(rxb)}", rate_color(rxb)) + ICON_SEP +
                        c(G["net"], DIM) + ICON_SEP +
                        c(f"↑{human(txb)}", rate_color(txb)))

    sysparts.append(utc_link(time.strftime("%-d%b")) + " " +
                    c(G["sessions"], DIM) + ICON_SEP +
                    c(f"{sessions}", DIM))

    if sysparts:
        segs.append(" ".join(sysparts))

    segs.insert(0, utc_link(time.strftime("%H:%M:%S")))
    # LABEL: ssh-in, first when any
    if ssh_n:
        link = f"\033]8;;ssh-from:{','.join(ssh_from)}\033\\"  # OSC 8: hover shows who
        segs.insert(0, link + c(f"{G['ssh']}{ICON_SEP}{ssh_n}", YLW) + "\033]8;;\033\\")
    dsep = c("│", DIM)
    sys.stdout.write((f" {dsep} ").join(segs))

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Never let the statusline crash Claude's render.
        sys.stdout.write(f"\033[2mstatusline error: {e}\033[0m")
