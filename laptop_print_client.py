"""
Zen Zu Fu Print Client
Runs on the laptop (Windows or Mac). Checks the printer is online, polls the VPS for label jobs, prints them.
Windows: the Brother must be the default printer, with its paper set to the label roll loaded.
Mac: the Brother must be the default printer (System Settings > Printers & Scanners > Default printer),
     or put its name in MAC_PRINTER below.
Install: pip install requests
Run: python laptop_print_client.py
"""
import base64
import json
import logging
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import time
import uuid

import requests

API_URL = "https://api.zenzufudurians.com.sg"
API_KEY = "YOUR_ADMIN_KEY_HERE"
POLL_INTERVAL = 5
# Name of the paper size to use, exactly as the Brother driver lists it in Printing preferences > Paper Size.
# Leave "" to let the client ask for a custom size instead.
PAPER_NAME = "103mm"

# --- Mac only ---
# Printer name as macOS knows it (run: lpstat -p). Leave "" to use the Mac's default printer.
MAC_PRINTER = ""
# How to size the page on Mac:
#   "custom" - ask for a page exactly as long as each label (best for the continuous DK-22246 roll)
#   "default" - use the paper size set in the printer's own settings
#   anything else - used as the exact paper name, e.g. "103x164" (see: lpoptions -p <printer> -l)
MAC_PAPER = "custom"
LABEL_DPI = 300
LAST_PRINT_ERROR = ""
RELEASE_JOB = False
LAST_BLOCK_LOG = 0
CLIENT_ID = None


def client_identity():
    """A random ID kept next to this file, so the server can tell this computer apart from any other."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "print_client_id.txt")
    try:
        with open(path) as f:
            cid = f.read().strip()
        if cid:
            return cid
    except OSError:
        pass
    cid = str(uuid.uuid4())
    try:
        with open(path, "w") as f:
            f.write(cid)
    except OSError as e:
        logger.warning(f"Could not save the print client ID: {e}")
    return cid


def headers():
    global CLIENT_ID
    if CLIENT_ID is None:
        CLIENT_ID = client_identity()
    return {"X-Admin-Key": API_KEY, "X-Print-Client-Id": CLIENT_ID,
            "X-Print-Client-Name": (socket.gethostname() or "unknown")[:100]}


def note_blocked(r):
    """Log (at most every 10 min) when the server says this computer is not the approved printer."""
    global LAST_BLOCK_LOG
    if r is not None and r.status_code == 403:
        if time.time() - LAST_BLOCK_LOG > 600:
            logger.warning("This computer is NOT the approved label printer. Labels go to the approved one. "
                           "To print here instead: admin bot -> Check the printer -> Use this computer.")
            LAST_BLOCK_LOG = time.time()
        return True
    return False

# Mac: wait until the Mac's print queue has really finished each label before reporting it printed.
MAC_JOB_TIMEOUT = 90   # seconds; a label still stuck after this is cancelled and reported failed (it is retried)
MAC_JOB_GAP = 3        # seconds between labels, so the printer is never sent two at once

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(os.path.join(os.path.dirname(os.path.abspath(__file__)), "print_client.log")),
    ],
)
logger = logging.getLogger(__name__)


def mac_printer_name():
    if MAC_PRINTER:
        return MAC_PRINTER
    try:
        out = subprocess.run(["lpstat", "-d"], capture_output=True, text=True, timeout=10).stdout
        # "system default destination: Brother_QL_1110NWB"
        if ":" in out and "no system default" not in out.lower():
            return out.split(":", 1)[1].strip() or None
    except Exception:
        pass
    return None


def _tcp_open(host, port, timeout=3):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


_LAST_PRESENCE = {"value": None, "reason": ""}


def mac_printer_present(name):
    """Is the printer physically reachable? macOS keeps a printer 'idle' even when it is unplugged or away,
    so check the connection itself: USB -> is it on the USB bus; network -> does it answer.
    Returns True/False, or None if it can't be told (then printing is not blocked)."""
    try:
        out = subprocess.run(["lpstat", "-v", name], capture_output=True, text=True, timeout=10).stdout or ""
    except Exception:
        return None
    m = re.search(r":\s*([a-z0-9]+)://(\S+)", out, re.I)
    if not m:
        return None
    scheme, rest = m.group(1).lower(), m.group(2)
    try:
        if scheme == "usb":
            # usb://Brother/QL-1110NWB?serial=000G1234567
            from urllib.parse import unquote
            model = unquote(rest.split("?")[0].split("/")[-1]).strip()
            serial = (re.search(r"serial=([^&]+)", rest) or [None, None])[1]
            bus = subprocess.run(["ioreg", "-p", "IOUSB", "-l", "-w", "0"], capture_output=True, text=True, timeout=10).stdout or ""
            if not bus:
                return None
            if serial and serial in bus:
                return True
            return bool(model) and model.lower() in bus.lower()
        if scheme in ("ipp", "ipps", "socket", "lpd", "http", "https"):
            hostport = rest.split("/")[0].split("@")[-1]
            host, _, port = hostport.rpartition(":") if hostport.count(":") == 1 else (hostport, "", "")
            port = port or {"ipp": 631, "ipps": 631, "http": 631, "https": 443, "socket": 9100, "lpd": 515}[scheme]
            return _tcp_open(host, port)
        if scheme == "dnssd":
            # dnssd://Brother%20QL-1110NWB._ipp._tcp.local./?uuid=...  -> resolve with dns-sd, then connect
            from urllib.parse import unquote
            inst = unquote(rest.split("/")[0])
            mm = re.match(r"(.+?)\.(_[a-z0-9-]+\._tcp)\.", inst, re.I)
            if not mm:
                return None
            try:
                r = subprocess.run(["dns-sd", "-L", mm.group(1), mm.group(2), "local"], capture_output=True, text=True, timeout=4)
                txt = r.stdout or ""
            except subprocess.TimeoutExpired as te:
                txt = te.stdout.decode() if isinstance(te.stdout, bytes) else (te.stdout or "")
            hm = re.search(r"can be reached at\s+(\S+?):(\d+)", txt)
            if not hm:
                return False  # nothing answered on the network
            return _tcp_open(hm.group(1).rstrip("."), hm.group(2))
    except Exception as e:
        logger.warning(f"Printer presence check failed, not blocking: {e}")
        return None
    return None


def mac_printer_status():
    name = mac_printer_name()
    if not name:
        logger.warning("No default printer set on this Mac (System Settings > Printers & Scanners)")
        return False, None
    try:
        out = subprocess.run(["lpstat", "-p", name], capture_output=True, text=True, timeout=10)
        text_out = (out.stdout or "").lower()
        if out.returncode != 0 or not text_out:
            return False, name
        # "printer X is idle.  enabled since ..." / "printer X disabled since ..." (paused)
        if "disabled" in text_out:
            return False, name
    except Exception as e:
        logger.warning(f"Printer check failed, assuming online: {e}")
        return True, name
    if time.time() - _LAST_PRESENCE.get("at", 0) < 15 and _LAST_PRESENCE.get("name") == name:
        present = _LAST_PRESENCE["value"]  # checked a moment ago
    else:
        present = mac_printer_present(name)
        _LAST_PRESENCE.update(at=time.time(), name=name)
    if present != _LAST_PRESENCE["value"]:
        _LAST_PRESENCE["value"] = present
        if present is False:
            logger.info(f"Printer {name} is not connected (unplugged, switched off or away) - labels will wait")
        elif present is None:
            logger.info(f"Can't tell if printer {name} is connected - printing as normal")
    return (present is not False), name


def png_size(image_bytes: bytes):
    """(width, height) in pixels from a PNG header, or None."""
    if len(image_bytes) >= 24 and image_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(image_bytes[16:20], "big"), int.from_bytes(image_bytes[20:24], "big")
    return None


def mac_lp_args(image_bytes: bytes, path: str) -> list:
    args = ["lp"]
    name = mac_printer_name()
    if name:
        args += ["-d", name]
    if MAC_PAPER == "custom":
        size = png_size(image_bytes)
        if size:
            w_mm = round(size[0] / LABEL_DPI * 25.4)
            h_mm = round(size[1] / LABEL_DPI * 25.4)
            args += ["-o", f"media=Custom.{w_mm}x{h_mm}mm"]
    elif MAC_PAPER and MAC_PAPER != "default":
        args += ["-o", f"media={MAC_PAPER}"]
    args += ["-o", "fit-to-page", path]
    return args


def printer_status():
    """Returns (online, name) for the default printer. Never blocks printing if the check itself breaks."""
    system = platform.system()
    if system == "Darwin":
        return mac_printer_status()
    if system != "Windows":
        return True, None
    if time.time() - _WIN_STATUS.get("at", 0) < 15 and _WIN_STATUS.get("value"):
        return _WIN_STATUS["value"]
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", WIN_STATUS_PS1],
                             capture_output=True, text=True, timeout=25)
        if out.returncode != 0 or not out.stdout.strip():
            logger.warning("No default printer found")
            return False, None
        info = json.loads(out.stdout)
        name = info.get("Name")
        offline = bool(info.get("WorkOffline")) or info.get("PrinterStatus") == 7
        present = info.get("Present")  # True / False / None (can't tell)
        if present != _LAST_PRESENCE.get("value"):
            _LAST_PRESENCE["value"] = present
            if present is False:
                logger.info(f"Printer {name} is not connected (unplugged, switched off or away) - labels will wait")
        online = (not offline) and present is not False
        _WIN_STATUS.update(at=time.time(), value=(online, name))
        return online, name
    except Exception as e:
        logger.warning(f"Printer check failed, assuming online: {e}")
        return True, None


_WIN_STATUS = {}
WIN_STATUS_PS1 = r"""
$ErrorActionPreference = "SilentlyContinue"
$p = Get-CimInstance Win32_Printer | Where-Object { $_.Default -eq $true } | Select-Object -First 1
if (-not $p) { exit 1 }
$present = $null
$port = [string]$p.PortName
if ($port -like "USB*" -or $port -like "DOT4*") {
    $m = [regex]::Match(($p.Name + " " + $p.DriverName), "[A-Z]{1,4}-?[0-9]{3,5}[A-Z]*")
    if ($m.Success) {
        $dev = Get-PnpDevice -PresentOnly | Where-Object { $_.FriendlyName -like ("*" + $m.Value + "*") }
        $present = [bool]$dev
    }
} else {
    $pp = Get-PrinterPort -Name $port
    $h = $pp.PrinterHostAddress; $n = $pp.PortNumber
    if ($h) {
        if (-not $n) { $n = 9100 }
        $c = New-Object System.Net.Sockets.TcpClient
        $present = $c.ConnectAsync($h, [int]$n).Wait(3000)
        $c.Close()
    }
}
[pscustomobject]@{ Name = $p.Name; WorkOffline = $p.WorkOffline; PrinterStatus = $p.PrinterStatus; Port = $port; Present = $present } | ConvertTo-Json -Compress
"""

WIN_JOBS_PS1 = r"""
param([string]$Printer, [switch]$Remove)
$ErrorActionPreference = "SilentlyContinue"
$jobs = @(Get-PrintJob -PrinterName $Printer | Where-Object { $_.DocumentName -eq "ZenZuFu label" })
if ($Remove) { foreach ($j in $jobs) { Remove-PrintJob -InputObject $j } }
@($jobs | ForEach-Object { [string]$_.JobStatus }) | ConvertTo-Json -Compress
"""


_WIN_JOBS_FILE = {}


def _win_jobs(printer, remove=False):
    """Statuses of our labels still in the Windows print queue, or None if it can't be read."""
    try:
        if not _WIN_JOBS_FILE.get("path") or not os.path.exists(_WIN_JOBS_FILE["path"]):
            with tempfile.NamedTemporaryFile(suffix=".ps1", delete=False, mode="w", encoding="utf-8-sig") as pf:
                pf.write(WIN_JOBS_PS1)
                _WIN_JOBS_FILE["path"] = pf.name
        args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", _WIN_JOBS_FILE["path"], "-Printer", printer or ""]
        if remove:
            args.append("-Remove")
        out = subprocess.run(args, capture_output=True, text=True, timeout=25)
        if out.returncode != 0:
            return None
        t = (out.stdout or "").strip()
        if not t:
            return []
        v = json.loads(t)
        return [v] if isinstance(v, str) else list(v or [])
    except Exception:
        return None


def wait_for_windows_job(printer) -> tuple:
    """After a label is handed to Windows: wait until it has left the Windows print queue.
    Same rules as the Mac: 90 seconds of awake time, sleep restarts the clock, printer unplugged -> back to the queue."""
    global RELEASE_JOB
    awake = 0.0
    last_m, last_w = time.monotonic(), time.time()
    first = True
    while awake < MAC_JOB_TIMEOUT:
        jobs = _win_jobs(printer)
        if jobs is None:
            if first:
                return True, "sent to Windows (print queue can't be read on this PC)"
        elif not [j for j in jobs if not re.search(r"Printed|Complete|Deleted", j or "", re.I)]:
            return True, "completed"
        first = False
        _WIN_STATUS.clear()
        online, _ = printer_status()
        if not online:
            _win_jobs(printer, remove=True)
            if _LAST_PRESENCE.get("value") is False:
                RELEASE_JOB = True
                return False, "the printer was disconnected while printing; the label goes back in the queue"
            return False, "the printer is offline or paused in Windows (Settings > Printers > open the printer)"
        time.sleep(2)
        now_m, now_w = time.monotonic(), time.time()
        if (now_w - last_w) - (now_m - last_m) > 30:
            logger.info("The PC was asleep while a label was printing - giving it another 90s now that it is awake")
            awake = 0.0
        else:
            awake += now_m - last_m
        last_m, last_w = now_m, now_w
    _win_jobs(printer, remove=True)
    return False, "label stuck in the Windows print queue for 90s (printer asleep, jammed or out of labels?)"


def send_heartbeat(online, name):
    try:
        r = requests.post(
            f"{API_URL}/print-client/heartbeat",
            headers={**headers(), "X-Print-Client-Printer": f"{'online' if online else 'offline'}|{(name or '')[:100]}"},
            json={"printer_online": online, "printer_name": name},
            timeout=10,
        )
        note_blocked(r)
    except Exception as e:
        logger.error(f"Heartbeat failed: {e}")


def get_pending_jobs() -> list:
    try:
        r = requests.get(f"{API_URL}/print-queue/pending", headers=headers(), timeout=10)
        if note_blocked(r):
            return []
        r.raise_for_status()
        return r.json().get("jobs", [])
    except Exception as e:
        logger.error(f"Failed to fetch jobs: {e}")
        return []


def mark_complete(job_id: int):
    try:
        requests.post(f"{API_URL}/print-queue/{job_id}/complete", headers=headers(), timeout=10)
    except Exception as e:
        logger.error(f"Failed to mark job {job_id} complete: {e}")


def release_job(job_id: int) -> bool:
    """Hand a label back to the queue without counting it as a failed try (printer disconnected)."""
    try:
        r = requests.post(f"{API_URL}/print-client/release/{job_id}", headers=headers(), timeout=10)
        return r.status_code == 200
    except Exception as e:
        logger.error(f"Failed to put job {job_id} back in the queue: {e}")
        return False


def mark_failed(job_id: int, error: str):
    try:
        requests.post(
            f"{API_URL}/print-queue/{job_id}/fail",
            headers=headers(),
            json={"error": error},
            timeout=10,
        )
    except Exception as e:
        logger.error(f"Failed to mark job {job_id} failed: {e}")


# Prints the label PNG straight to the Windows default printer (no photo viewer involved).
# The label is 300 DPI; it is drawn at its real size, centred on a page as wide as the DK-22246 tape (103.6 mm = 408 hundredths of an inch),
# or shrunk to fit if the printer's paper is smaller.
PRINT_PS1 = r"""
param([Parameter(Mandatory=$true)][string]$Path, [int]$Dpi = 300, [int]$PaperWidth = 408, [string]$PaperName = "")
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Drawing
$img = [System.Drawing.Image]::FromFile($Path)
try {
    $wH = [int][math]::Round($img.Width * 100.0 / $Dpi)
    $hH = [int][math]::Round($img.Height * 100.0 / $Dpi)
    $pd = New-Object System.Drawing.Printing.PrintDocument
    $pd.DocumentName = "ZenZuFu label"
    $pd.OriginAtMargins = $false
    $pd.DefaultPageSettings.Margins = New-Object System.Drawing.Printing.Margins(0, 0, 0, 0)
    $names = @(); foreach ($ps in $pd.PrinterSettings.PaperSizes) { $names += $ps.PaperName }
    Write-Host ("Paper sizes offered by the driver: " + ($names -join " | "))
    $chosen = $null
    if ($PaperName -ne "") {
        foreach ($ps in $pd.PrinterSettings.PaperSizes) { if ($ps.PaperName -eq $PaperName) { $chosen = $ps } }
        if ($chosen -eq $null) { Write-Host ("Paper size '" + $PaperName + "' not found in the list above, asking for a custom size instead.") }
    }
    if ($chosen -ne $null) {
        $pd.DefaultPageSettings.PaperSize = $chosen
    } else {
        try {
            $pd.DefaultPageSettings.PaperSize = New-Object System.Drawing.Printing.PaperSize("ZenZuFuLabel", $PaperWidth, $hH)
        } catch {
            Write-Host ("Custom paper size not accepted, using the printer's paper: " + $_.Exception.Message)
        }
    }
    $handler = {
        param($sender, $e)
        $pw = $e.PageBounds.Width
        $ph = $e.PageBounds.Height
        $scale = [math]::Min(1.0, [math]::Min($pw / $wH, $ph / $hH))
        $x = [math]::Max(0, ($pw - ($wH * $scale)) / 2)
        Write-Host ("Printer: " + $sender.PrinterSettings.PrinterName + " | page " + $pw + "x" + $ph + " (1/100 in) | label " + $wH + "x" + $hH + " | scale " + [math]::Round($scale, 3))
        if ($scale -lt 0.999) { $e.Graphics.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic }
        else { $e.Graphics.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::NearestNeighbor }
        $e.Graphics.DrawImage($img, [single]$x, [single]0, [single]($wH * $scale), [single]($hH * $scale))
        $e.HasMorePages = $false
    }.GetNewClosure()
    $pd.add_PrintPage($handler)
    $pd.Print()
} finally {
    $img.Dispose()
}
"""


def _lpstat_ids(*args):
    out = subprocess.run(["lpstat"] + list(args), capture_output=True, text=True, timeout=15).stdout or ""
    return {line.split()[0] for line in out.splitlines() if line.strip()}


def wait_for_mac_job(request_id: str) -> tuple:
    """Follow a job in the Mac's print queue. Returns (ok, reason)."""
    name = mac_printer_name()
    queue_args = ["-o", name] if name else ["-o"]
    # Count only time the Mac is awake: if it sleeps mid-label (lid closed), start the 90s again after it wakes.
    awake = 0.0
    last_m, last_w = time.monotonic(), time.time()
    while awake < MAC_JOB_TIMEOUT:
        try:
            waiting = _lpstat_ids("-W", "not-completed", *queue_args)
        except Exception as e:
            logger.warning(f"Could not read the Mac print queue: {e}")
            return True, "queue unreadable, assumed printed"
        if request_id not in waiting:
            try:
                done = _lpstat_ids("-W", "completed", *queue_args)
            except Exception:
                done = {request_id}
            if request_id in done:
                return True, "completed"
            return False, "the Mac cancelled or aborted the label (check the printer)"
        online, _ = mac_printer_status()
        if not online:
            subprocess.run(["cancel", request_id], capture_output=True, timeout=15)
            if _LAST_PRESENCE.get("value") is False:
                global RELEASE_JOB
                RELEASE_JOB = True  # printer unplugged/switched off: put the label back in the queue, not a failure
                return False, "the printer was disconnected while printing; the label goes back in the queue"
            return False, "the printer is paused or offline on the Mac (Printers & Scanners > Printer Queue > Resume)"
        time.sleep(2)
        now_m, now_w = time.monotonic(), time.time()
        if (now_w - last_w) - (now_m - last_m) > 30:
            logger.info("The Mac was asleep while a label was printing - giving it another 90s now that it is awake")
            awake = 0.0
        else:
            awake += now_m - last_m
        last_m, last_w = now_m, now_w
    subprocess.run(["cancel", request_id], capture_output=True, timeout=15)
    return False, f"label stuck in the Mac print queue for {MAC_JOB_TIMEOUT}s (printer asleep, jammed or out of labels?)"


def print_image(image_bytes: bytes, title: str) -> bool:
    tmp_path = None
    ps_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(image_bytes)
            tmp_path = f.name
        system = platform.system()
        if system == "Windows":
            with tempfile.NamedTemporaryFile(suffix=".ps1", delete=False, mode="w", encoding="utf-8-sig") as pf:
                pf.write(PRINT_PS1)
                ps_path = pf.name
            result = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps_path, "-Path", tmp_path]
                + (["-PaperName", PAPER_NAME] if PAPER_NAME else []),
                capture_output=True, timeout=60,
            )
        else:
            args = mac_lp_args(image_bytes, tmp_path) if system == "Darwin" else ["lp", tmp_path]
            logger.info("Print command: " + " ".join(args[:-1]))
            result = subprocess.run(args, capture_output=True, timeout=30)
        out = (result.stdout or b"").decode(errors="ignore").strip()
        if out:
            logger.info(f"Print output: {out}")
        if result.returncode == 0 and system == "Darwin":
            m = re.search(r"request id is (\S+)", out)
            if not m:
                logger.warning(f"No print job id from the Mac for {title}; assuming printed")
                return True
            ok, why = wait_for_mac_job(m.group(1))
            if ok:
                logger.info(f"Printed: {title} ({m.group(1)} {why})")
                time.sleep(MAC_JOB_GAP)
                return True
            logger.error(f"NOT printed: {title}: {why}")
            global LAST_PRINT_ERROR
            LAST_PRINT_ERROR = why
            return False
        if result.returncode == 0 and system == "Windows":
            pname = (re.search(r"Printer: (.+?) \|", out) or [None, None])[1] or printer_status()[1]
            ok, why = wait_for_windows_job(pname)
            if ok:
                logger.info(f"Printed: {title} ({why})")
                return True
            logger.error(f"NOT printed: {title}: {why}")
            LAST_PRINT_ERROR = why
            return False
        if result.returncode == 0:
            logger.info(f"Printed: {title}")
            return True
        logger.error(f"Print failed: {(result.stderr or b'').decode(errors='ignore')}")
        return False
    except Exception as e:
        logger.error(f"Print error: {e}")
        return False
    finally:
        for p in (tmp_path, ps_path):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


def process_job(job: dict):
    job_id = job["id"]
    title = job.get("title", f"Job #{job_id}")
    logger.info(f"Processing job #{job_id} - {title}")
    try:
        data = job.get("pdf_data")
        if not data:
            mark_failed(job_id, "No image data in job")
            return
        global LAST_PRINT_ERROR, RELEASE_JOB
        LAST_PRINT_ERROR = ""
        RELEASE_JOB = False
        if print_image(base64.b64decode(data), title):
            mark_complete(job_id)
        elif RELEASE_JOB and release_job(job_id):
            logger.info(f"Job #{job_id} put back in the queue - it prints when the printer is connected again")
        else:
            mark_failed(job_id, LAST_PRINT_ERROR or "Print command failed")
    except Exception as e:
        logger.error(f"Job #{job_id} error: {e}")
        mark_failed(job_id, str(e))


def main():
    logger.info(f"Zen Zu Fu Print Client started, polling every {POLL_INTERVAL}s")
    last_online = None
    while True:
        try:
            online, name = printer_status()
            send_heartbeat(online, name)
            if online != last_online:
                logger.info(f"Printer {name or ''} is {'ONLINE' if online else 'OFFLINE - waiting'}")
                last_online = online
            if online:
                jobs = get_pending_jobs()
                if jobs:
                    logger.info(f"Found {len(jobs)} pending job(s)")
                for job in jobs:
                    if not printer_status()[0]:
                        logger.info("Printer went offline, leaving remaining jobs pending")
                        break
                    process_job(job)
            time.sleep(POLL_INTERVAL)
        except KeyboardInterrupt:
            logger.info("Print client stopped")
            break
        except Exception as e:
            logger.error(f"Unexpected error: {e}")
            time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
