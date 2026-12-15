"""Is the extraction backend still able to authenticate?

The outage this exists to catch ran for 47 days: the `claude` CLI's OAuth
session expired on 2026-10-28, every extraction returned rc=1, and the daily
run went on rebuilding the site and pushing it because each stage is
deliberately fault-tolerant. Nothing in the pipeline treats "no conference
extracted, at all, for seven weeks" as different from a quiet week.

`scripts/preflight.sh` cannot catch it either -- it probes `claude --version`,
which answers fine with a dead login, as its own comment admits.

So this runs the real thing: one tiny `claude -p` call, and mail if it fails.
An expired session is rejected before any model call, so the failure path is
free; the success path is one short Haiku request.

    python -m scraper.authcheck            # probe, mail on failure
    python -m scraper.authcheck --stdout   # print what it would mail
"""

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import date, timedelta

from . import config, mail

log = logging.getLogger(__name__)

# While the login stays broken, re-mail this often rather than daily -- a
# mail that arrives every morning becomes one more thing to filter away.
REALERT_DAYS = 3

# The probe only has to reach authentication, so it uses the cheapest model
# rather than the extraction model. Auth is not model-specific.
PROBE_MODEL = os.environ.get("CONFTRACKER_PROBE_MODEL", "claude-haiku-4-5-20251001")

STATE = config.LOG_DIR / ".auth_alert.json"

SUBJECT_BROKEN = "[ConfTracker] ACTION NEEDED -- extraction login expired"
SUBJECT_FIXED = "[ConfTracker] extraction login works again"


def probe() -> tuple[bool, str]:
    """(ok, detail). Runs the same backend the scraper would."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return True, "API key configured; the CLI login is not in use"
    if not shutil.which("claude"):
        return False, "no `claude` on PATH and no ANTHROPIC_API_KEY"

    try:
        proc = subprocess.run(
            [
                "claude",
                "-p", "Reply with: ok",
                "--system-prompt", "Reply with exactly: ok",
                "--model", PROBE_MODEL,
                "--output-format", "json",
                "--no-session-persistence",
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"could not run `claude -p`: {e}"

    if proc.returncode == 0:
        return True, "`claude -p` answered normally"

    # Same reason extract.py digs into stdout: the CLI reports the actual
    # reason as a JSON result object there, and stderr is usually empty, so
    # logging stderr alone reduces every cause to a bare "rc=1".
    detail = (proc.stderr or "").strip()
    if proc.stdout:
        try:
            payload = json.loads(proc.stdout)
            detail = (
                payload.get("result")
                or payload.get("error")
                or payload.get("subtype")
                or detail
            )
        except (json.JSONDecodeError, AttributeError):
            detail = detail or proc.stdout.strip()
    return False, f"rc={proc.returncode}: {str(detail)[:300]}"


def _load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(data: dict) -> None:
    try:
        STATE.write_text(json.dumps(data))
    except OSError as e:  # never fail the daily run over the state file
        log.warning("Could not write %s: %s", STATE, e)


def body(detail: str) -> str:
    return "\n".join(
        [
            "ConfTracker cannot authenticate its extraction backend, so every",
            "conference deadline extraction is failing. The daily run still",
            "exits 0, still commits and still publishes -- with unchanged data.",
            "",
            f"  {detail}",
            "",
            "FIX: on the lab machine, as the user that owns the cron jobs:",
            "",
            "    claude            # then /login, and complete it in the browser",
            "",
            "Confirm it took:",
            "",
            "    python -m scraper.authcheck --stdout",
            "",
            "Nothing is lost permanently -- the next nightly run re-scrapes all",
            f"{len(list(config.CONF_DIR.glob('*.yml')))} venues and the site catches up in one pass. What is lost",
            "is every CFP announced while the login was dead.",
            "",
            "-- ",
            f"Probe: scraper.authcheck on {os.uname().nodename}.",
            f"Logs: {config.LOG_DIR}/daily.log",
        ]
    )


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    ap = argparse.ArgumentParser(description="Check the extraction backend login")
    ap.add_argument("--stdout", action="store_true", help="print instead of emailing")
    ap.add_argument("--to", help=f"recipient (default {config.REPORT_TO})")
    args = ap.parse_args()

    ok, detail = probe()
    state = _load_state()
    today = date.today()

    if args.stdout:
        print(f"{'OK' if ok else 'FAILING'}: {detail}")
        if not ok:
            print()
            print(SUBJECT_BROKEN)
            print()
            print(body(detail))
        return 0 if ok else 1

    if ok:
        # Only worth a mail if it was previously broken: confirms the fix
        # landed, which otherwise takes until the next Monday report.
        if state.get("failing_since"):
            since = state["failing_since"]
            try:
                mail.send(
                    SUBJECT_FIXED,
                    f"Extraction authenticated again. It had been failing since {since}.\n"
                    f"The next nightly run will re-scrape every venue.\n",
                    args.to,
                )
            except Exception as e:
                log.error("Could not send recovery mail: %s", e)
            log.info("Login recovered (was failing since %s)", since)
        _save_state({})
        log.info("Extraction login OK: %s", detail)
        return 0

    log.error("Extraction login FAILING: %s", detail)
    last = state.get("last_alert")
    due = True
    if last:
        try:
            due = date.fromisoformat(last) <= today - timedelta(days=REALERT_DAYS)
        except ValueError:
            due = True

    if due:
        try:
            mail.send(SUBJECT_BROKEN, body(detail), args.to)
            log.info("Alert mailed to %s", args.to or config.REPORT_TO)
            state["last_alert"] = today.isoformat()
        except Exception as e:
            # Print it so the alert still lands in the cron log.
            log.error("Could not send alert: %s", e)
            print(SUBJECT_BROKEN)
            print(body(detail))
    else:
        log.info("Alert already sent %s; next in %s day(s)", last, REALERT_DAYS)

    state.setdefault("failing_since", today.isoformat())
    _save_state(state)
    return 1


if __name__ == "__main__":
    sys.exit(main())
