"""
Starts a refresh of the Worklog Jira semantic model in the Power BI service,
waits for it to finish and emails the result when it did not succeed
(MAIL_ON_SUCCESS = True also emails successful refreshes).

Called at the end of JiraUpdatedAPIcall.py, after both SQL tables were written,
so the report picks up the new data straight away.

The Power BI token comes from the Azure CLI login of the Windows user that runs
the scheduled task (az account get-access-token). The email goes out through
Gmail SMTP with the account in MAIL_ENV_FILE (SMTP_USER / SMTP_PASSWORD, the
same file the maintenance report emails use). It is sent to SMTP_USER unless
that file has REFRESH_MAIL_TO (comma-separated addresses). Without a password
in that file no email is sent; the refresh still runs.

Every step is written to powerbi_refresh.log next to this file.

Run this file on its own to start a refresh by hand:
  python powerbi_refresh.py
"""

import logging
import shutil
import smtplib
import ssl
import subprocess
import time
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

import requests

MODEL_NAME = "Worklog Jira"
WORKSPACE_ID = "64e977b8-1398-452e-83ae-230ffb85f663"   # Data Masters Workspace
DATASET_ID = "5b418153-ab9e-4942-9f73-9e25eea7d1c2"     # Worklog Jira
PBI_RESOURCE = "https://analysis.windows.net/powerbi/api"
REFRESH_URL = (
    "https://api.powerbi.com/v1.0/myorg/"
    f"groups/{WORKSPACE_ID}/datasets/{DATASET_ID}/refreshes"
)
AZ_FALLBACK = r"C:\Program Files\Microsoft SDKs\Azure\CLI2\wbin\az.cmd"
LOG_FILE = Path(__file__).with_name("powerbi_refresh.log")

MAIL_ENV_FILE = Path(r"D:\DataMastersPBI\automation\maintenance_email\.env")
SMTP_HOST = "smtp.gmail.com"
SMTP_PORTS = (465, 587)            # tried in turn
SMTP_TIMEOUT_SECONDS = 20
SMTP_RETRY_WAITS = (15, 30, 60)    # seconds before attempts 2, 3 and 4
# False = email only when the refresh fails, is not started or does not finish.
MAIL_ON_SUCCESS = False

POLL_SECONDS = 15
MAX_WAIT_SECONDS = 20 * 60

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


def latest_refresh(headers):
    resp = requests.get(REFRESH_URL, params={"$top": 1}, headers=headers, timeout=60)
    resp.raise_for_status()
    entries = resp.json().get("value", [])
    return entries[0] if entries else None


def wait_for_refresh(headers):
    """Returns the latest refresh entry once it is no longer running, else None."""
    deadline = time.monotonic() + MAX_WAIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        entry = latest_refresh(headers)
        if entry and entry.get("status") != "Unknown":   # "Unknown" = still running
            return entry
    return None


def local_time(utc_text):
    if not utc_text:
        return None
    # The service returns e.g. 2026-11-15T11:26:45.577Z, with 1 to 3 decimals.
    parsed = datetime.fromisoformat(utc_text.split(".")[0].rstrip("Z") + "+00:00")
    return parsed.astimezone()


def load_mail_settings():
    values = {}
    if MAIL_ENV_FILE.exists():
        for line in MAIL_ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def is_permanent(exc):
    """True when the server refused with a 5xx answer (e.g. wrong password); a retry cannot help."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return all(code >= 500 for code, _ in exc.recipients.values())
    return isinstance(exc, smtplib.SMTPResponseException) and exc.smtp_code >= 500


def sign_in(smtp, sender, password):
    """
    Signs in with one AUTH PLAIN exchange, so a refusal (e.g. 535 wrong or revoked
    app password) is raised with Gmail's own answer. smtplib's login() would try a
    second method on the connection Gmail has already closed and report only
    "Connection unexpectedly closed".
    """
    smtp.user, smtp.password = sender, password
    smtp.auth("PLAIN", smtp.auth_plain)


def deliver(msg, sender, password):
    """
    Sends msg, trying again after a dropped connection and switching between the
    two Gmail ports. Logs the step that failed for every attempt. True when sent.
    If the connection drops while sending, Gmail may already have the message, so
    a retry can deliver it twice; for an alert that is better than losing it.
    """
    attempts = len(SMTP_RETRY_WAITS) + 1
    for attempt in range(1, attempts + 1):
        port = SMTP_PORTS[(attempt - 1) % len(SMTP_PORTS)]
        step, smtp = "connecting", None
        try:
            context = ssl.create_default_context()
            if port == 465:
                smtp = smtplib.SMTP_SSL(SMTP_HOST, port, timeout=SMTP_TIMEOUT_SECONDS, context=context)
            else:
                smtp = smtplib.SMTP(SMTP_HOST, port, timeout=SMTP_TIMEOUT_SECONDS)
                smtp.starttls(context=context)
            smtp.ehlo()
            step = "signing in"
            sign_in(smtp, sender, password)
            step = "sending"
            smtp.send_message(msg)
            return True
        except Exception as exc:
            log.warning("Email attempt %d of %d failed while %s (port %d): %s: %s",
                        attempt, attempts, step, port, type(exc).__name__, exc)
            if is_permanent(exc):
                break
        finally:
            if smtp is not None:
                try:
                    smtp.quit()
                except Exception:   # the message is already sent or the attempt already logged
                    smtp.close()
        if attempt < attempts:
            time.sleep(SMTP_RETRY_WAITS[attempt - 1])
    log.error("Email '%s' was not sent.", msg["Subject"])
    return False


def build_email(subject, body):
    """Returns (message, sender, password) for the Gmail account in MAIL_ENV_FILE, or Nones."""
    settings = load_mail_settings()
    sender = settings.get("SMTP_USER")
    password = settings.get("SMTP_PASSWORD")
    if not (sender and password):
        log.warning("No email sent: SMTP_USER / SMTP_PASSWORD missing in %s", MAIL_ENV_FILE)
        return None, None, None
    recipients = [a.strip() for a in settings.get("REFRESH_MAIL_TO", sender).split(",") if a.strip()]

    msg = EmailMessage()
    msg["From"] = f"{settings.get('SMTP_FROM_NAME', 'Data Masters')} <{sender}>"
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg.set_content(body)
    return msg, sender, password


def send_email(subject, body):
    """Sends a plain-text email to REFRESH_MAIL_TO (or SMTP_USER). Never raises; True when sent."""
    try:
        msg, sender, password = build_email(subject, body)
        if msg is None:
            return False
        if not deliver(msg, sender, password):
            return False
        log.info("Email '%s' sent to %s.", subject, msg["To"])
        return True
    except Exception as exc:
        log.error("Email was not sent: %s", exc)
        return False


def send_result_email(outcome, details):
    """outcome: short word for the subject (Completed, Failed, ...)."""
    send_email(
        f"{MODEL_NAME} refresh: {outcome}",
        f"Semantic model: {MODEL_NAME}\n"
        f"Result: {outcome}\n"
        f"{details}\n\n"
        "Started automatically after the data load on DATAMASTERSRACK finished.\n",
    )


def report(entry):
    """Logs and emails the outcome of a finished (or still running) refresh."""
    if entry is None:
        log.warning("%s refresh still running after %d minutes.", MODEL_NAME, MAX_WAIT_SECONDS // 60)
        send_result_email("still running",
                          f"It had not finished {MAX_WAIT_SECONDS // 60} minutes after it started.")
        return False

    status = entry.get("status")
    start, end = local_time(entry.get("startTime")), local_time(entry.get("endTime"))
    lines = []
    if start:
        lines.append(f"Started: {start:%d.%m.%Y %H:%M:%S}")
    if end:
        lines.append(f"Finished: {end:%d.%m.%Y %H:%M:%S}")
    if start and end:
        lines.append(f"Duration: {int((end - start).total_seconds())} seconds")
    if entry.get("serviceExceptionJson"):
        lines.append(f"Error: {entry['serviceExceptionJson']}")

    log.info("%s refresh finished with status %s.", MODEL_NAME, status)
    if status == "Completed" and not MAIL_ON_SUCCESS:
        return True
    send_result_email(status, "\n".join(lines))
    return status == "Completed"


def trigger_worklog_jira_refresh():
    """
    Starts the refresh, waits for it and emails the result. Returns True when
    the refresh completed. Never raises: a failure here must not mark the ETL
    run, which already loaded its data, as failed. Failures are in the log file.
    """
    try:
        headers = {"Authorization": f"Bearer {az_token()}"}

        running = latest_refresh(headers)
        if running and running.get("status") == "Unknown":
            log.info("A refresh of %s is already running; waiting for that one.", MODEL_NAME)
        else:
            resp = requests.post(
                REFRESH_URL, json={"notifyOption": "MailOnFailure"}, headers=headers, timeout=60
            )
            if resp.status_code != 202:
                log.error("%s refresh was not started: %s %s", MODEL_NAME, resp.status_code, resp.text)
                send_result_email("not started", f"The service answered {resp.status_code}: {resp.text}")
                return False
            log.info("%s refresh started (request id %s).", MODEL_NAME,
                     resp.headers.get("x-ms-request-id") or resp.headers.get("RequestId"))

        return report(wait_for_refresh(headers))
    except Exception as exc:
        log.error("%s refresh could not be started or followed: %s", MODEL_NAME, exc)
        send_result_email("not started", f"Error: {exc}")
        return False


if __name__ == "__main__":
    raise SystemExit(0 if trigger_worklog_jira_refresh() else 1)
