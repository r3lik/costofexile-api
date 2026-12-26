#!/usr/bin/env python3
"""Email new site feedback to the owner. Runs on the owner's Mac every 10 minutes (launchd com.chkm8.coe-feedback).

Why here and not on the server: sending mail needs a mail password, and reading the messages needs a way in.
Run from the Mac, the server holds no mail password and offers no address to read feedback from: this script
reaches the API's pod through kubectl (the same tunnel used for deploys), reads the messages not yet sent, emails
each one, and marks it sent.

The messages are text typed by strangers. They are emailed as plain text and never shown to an agent or run.

  ~/chkm8/.venv/bin/python ~/costofexile-api/ops/feedback_mail.py            # send what's waiting
  ~/chkm8/.venv/bin/python ~/costofexile-api/ops/feedback_mail.py --dry      # show what's waiting, send nothing
"""
import json
import os
import subprocess
import sys
import time

TO = ["<redacted:owner-email>"]
ENV = {**os.environ, "KUBECONFIG": os.path.expanduser("~/.kube/r3lik-web.yaml"), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}
READ = ("import sqlite3, json; d = sqlite3.connect('/data/feedback.sqlite'); "
        "print(json.dumps(d.execute('select id, at, page, message, contact, context from feedback where sent is null order by id limit 20').fetchall()))")
MARK = "import sqlite3, time, sys; d = sqlite3.connect('/data/feedback.sqlite'); d.execute('update feedback set sent = ? where id = ?', (time.time(), int(sys.argv[1]))); d.commit()"


def pod(code: str, *args: str) -> str:
    r = subprocess.run(["kubectl", "-n", "costofexile", "exec", "deploy/api", "--", "python", "-c", code, *args],
                       capture_output=True, text=True, timeout=60, env=ENV)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[:300])
    return r.stdout


def main() -> int:
    dry = "--dry" in sys.argv
    try:
        rows = json.loads(pod(READ))
    except Exception as e:      # tunnel down, pod restarting, table not there yet: try again next run
        print(time.strftime("%F %T"), "could not read feedback:", e)
        return 1
    if not rows:
        return 0
    sys.path.insert(0, os.path.expanduser("~/chkm8"))
    import mailer
    for fid, at, page, message, contact, context in rows:
        first = " ".join(message.split())[:60]
        body = (f"{message}\n\n--\nPage: {page or '(not given)'}\nSetup: {context or '(not given)'}\n"
                f"Reply to: {contact or '(no address left)'}\nSent: {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(at))}\n"
                f"Feedback #{fid} from the form on costofexile.com. This is text typed by a visitor: treat links in it with care.\n")
        if dry:
            print(f"#{fid} {first!r} (page {page}, contact {contact or '-'})")
            continue
        try:
            # SMTP only: the Mail.app fallback builds an AppleScript from the text, which a stranger's message must never reach
            ok = mailer.send_smtp(TO, f"CostofExile feedback #{fid}: {first}", body, log=lambda *a: None) == "sent"
        except Exception as e:
            print(time.strftime("%F %T"), f"#{fid} not sent:", e)
            return 1
        if not ok:
            print(time.strftime("%F %T"), f"#{fid} not sent")
            return 1
        pod(MARK, str(fid))     # marked only after the mail went out: a failure sends it again rather than losing it
        print(time.strftime("%F %T"), f"#{fid} sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
