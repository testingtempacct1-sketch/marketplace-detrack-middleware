"""
Zen Zu Fu Print Client
Runs on the laptop. Checks the printer is online, polls the VPS for label jobs, prints them.
The Brother must be the Windows default printer.
Install: pip install requests
Run: python laptop_print_client.py
"""
import base64
import json
import logging
import os
import platform
import subprocess
import sys
import tempfile
import time

import requests

API_URL = "https://api.zenzufudurians.com.sg"
API_KEY = "YOUR_ADMIN_KEY_HERE"
POLL_INTERVAL = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("print_client.log"),
    ],
)
logger = logging.getLogger(__name__)


def printer_status():
    """Returns (online, name) for the Windows default printer. Never blocks printing if the check itself breaks."""
    if platform.system() != "Windows":
        return True, None
    try:
        ps = (
            "Get-CimInstance Win32_Printer | Where-Object { $_.Default -eq $true } "
            "| Select-Object -First 1 Name,WorkOffline,PrinterStatus | ConvertTo-Json"
        )
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, timeout=20,
        )
        if out.returncode != 0 or not out.stdout.strip():
            logger.warning("No default printer found")
            return False, None
        info = json.loads(out.stdout)
        offline = bool(info.get("WorkOffline")) or info.get("PrinterStatus") == 7
        return (not offline), info.get("Name")
    except Exception as e:
        logger.warning(f"Printer check failed, assuming online: {e}")
        return True, None


def send_heartbeat(online, name):
    try:
        requests.post(
            f"{API_URL}/print-client/heartbeat",
            params={"key": API_KEY},
            json={"printer_online": online, "printer_name": name},
            timeout=10,
        )
    except Exception as e:
        logger.error(f"Heartbeat failed: {e}")


def get_pending_jobs() -> list:
    try:
        r = requests.get(f"{API_URL}/print-queue/pending", params={"key": API_KEY}, timeout=10)
        r.raise_for_status()
        return r.json().get("jobs", [])
    except Exception as e:
        logger.error(f"Failed to fetch jobs: {e}")
        return []


def mark_complete(job_id: int):
    try:
        requests.post(f"{API_URL}/print-queue/{job_id}/complete", params={"key": API_KEY}, timeout=10)
    except Exception as e:
        logger.error(f"Failed to mark job {job_id} complete: {e}")


def mark_failed(job_id: int, error: str):
    try:
        requests.post(
            f"{API_URL}/print-queue/{job_id}/fail",
            params={"key": API_KEY},
            json={"error": error},
            timeout=10,
        )
    except Exception as e:
        logger.error(f"Failed to mark job {job_id} failed: {e}")


def print_image(image_bytes: bytes, title: str) -> bool:
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(image_bytes)
            tmp_path = f.name
        system = platform.system()
        if system == "Windows":
            result = subprocess.run(
                ["powershell", "-Command", f"Start-Process -FilePath '{tmp_path}' -Verb Print -Wait"],
                capture_output=True, timeout=30,
            )
        else:
            result = subprocess.run(["lp", tmp_path], capture_output=True, timeout=30)
        os.unlink(tmp_path)
        if result.returncode == 0:
            logger.info(f"Printed: {title}")
            return True
        logger.error(f"Print failed: {result.stderr.decode(errors='ignore')}")
        return False
    except Exception as e:
        logger.error(f"Print error: {e}")
        return False


def process_job(job: dict):
    job_id = job["id"]
    title = job.get("title", f"Job #{job_id}")
    logger.info(f"Processing job #{job_id} - {title}")
    try:
        data = job.get("pdf_data")
        if not data:
            mark_failed(job_id, "No image data in job")
            return
        if print_image(base64.b64decode(data), title):
            mark_complete(job_id)
        else:
            mark_failed(job_id, "Print command failed")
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
