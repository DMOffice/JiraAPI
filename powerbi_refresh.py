"""
Starts a refresh of the Worklog Jira semantic model in the Power BI service.

Called at the end of JiraUpdatedAPIcall.py, after both SQL tables were written,
so the report picks up the new data straight away. The call only starts the
refresh; it does not wait for it to finish.

The token comes from the Azure CLI login of the Windows user that runs the
scheduled task (az account get-access-token). Every attempt is written to
powerbi_refresh.log next to this file.

Run this file on its own to start a refresh by hand:
  python powerbi_refresh.py
"""

import logging
import shutil
import subprocess
from pathlib import Path

import requests

WORKSPACE_ID = "64e977b8-1398-452e-83ae-230ffb85f663"   # Data Masters Workspace
DATASET_ID = "5b418153-ab9e-4942-9f73-9e25eea7d1c2"     # Worklog Jira
PBI_RESOURCE = "https://analysis.windows.net/powerbi/api"
REFRESH_URL = (
    "https://api.powerbi.com/v1.0/myorg/"
    f"groups/{WORKSPACE_ID}/datasets/{DATASET_ID}/refreshes"
)
AZ_FALLBACK = r"C:\Program Files\Microsoft SDKs\Azure\CLI2\wbin\az.cmd"
LOG_FILE = Path(__file__).with_name("powerbi_refresh.log")

log = logging.getLogger("powerbi_refresh")
if not log.handlers:
    handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.addHandler(logging.StreamHandler())
    log.setLevel(logging.INFO)


def az_token():
    az = shutil.which("az") or AZ_FALLBACK
    result = subprocess.run(
        [az, "account", "get-access-token", "--resource", PBI_RESOURCE,
         "--query", "accessToken", "-o", "tsv"],
        capture_output=True, text=True, timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(f"az could not get a token: {result.stderr.strip()}")
    return result.stdout.strip()


def refresh_in_progress(headers):
    resp = requests.get(REFRESH_URL, params={"$top": 1}, headers=headers, timeout=60)
    resp.raise_for_status()
    latest = resp.json().get("value", [])
    return bool(latest) and latest[0].get("status") == "Unknown"


def trigger_worklog_jira_refresh():
    """
    Starts the refresh and returns True when the service accepted it (or one is
    already running). Never raises: a failure here must not mark the ETL run,
    which already loaded its data, as failed. Failures are in the log file.
    """
    try:
        headers = {"Authorization": f"Bearer {az_token()}"}

        if refresh_in_progress(headers):
            log.info("A refresh of Worklog Jira is already running; not starting another.")
            return True

        resp = requests.post(
            REFRESH_URL, json={"notifyOption": "MailOnFailure"}, headers=headers, timeout=60
        )
        if resp.status_code == 202:
            log.info("Worklog Jira refresh started (request id %s).",
                     resp.headers.get("x-ms-request-id") or resp.headers.get("RequestId"))
            return True

        log.error("Worklog Jira refresh was not started: %s %s", resp.status_code, resp.text)
        return False
    except Exception as exc:
        log.error("Worklog Jira refresh was not started: %s", exc)
        return False


if __name__ == "__main__":
    raise SystemExit(0 if trigger_worklog_jira_refresh() else 1)
