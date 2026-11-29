#!/usr/bin/env python3
"""Submit a single PDF to CSPaper and retrieve its private review."""

import argparse
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import quote
from uuid import uuid4


HOST = "cspaper.org"
REVIEW_PATH = "/api/platform/review"
RESPONSE_LIMIT = 8 * 1024 * 1024
KEY_FORMAT = re.compile(r"csp_live_[A-Za-z0-9_-]+")


def request(method, path, body=None, headers=None):
    key = os.environ.pop("CSPAPER_API_KEY", "")
    if not KEY_FORMAT.fullmatch(key):
        raise ValueError("enroll a csp_live_ CSPaper key and use sudo-secretspec run")
    connection = HTTPSConnection(HOST, timeout=60)
    try:
        connection.request(method, path, body=body, headers={"X-API-Key": key, **(headers or {})})
        response = connection.getresponse()
        if not 200 <= response.status < 300:
            raise ValueError(f"CSPaper returned HTTP {response.status}")
        raw = response.read(RESPONSE_LIMIT + 1)
    finally:
        connection.close()
    if len(raw) > RESPONSE_LIMIT:
        raise ValueError("CSPaper response exceeded the size limit")
    result = json.loads(raw).get("data")
    if not isinstance(result, dict):
        raise ValueError("CSPaper response is missing its data object")
    return result


def form(pdf, agent):
    boundary = uuid4().hex
    fields = {"agent_id": agent, "desk_rejection_enabled": "false"}
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    parts.extend((
        (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="manuscript.pdf"\r\n'
         'Content-Type: application/pdf\r\n\r\n').encode(),
        pdf,
        f"\r\n--{boundary}--\r\n".encode(),
    ))
    return b"".join(parts), {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def save_file(path, value, *, replace=False):
    # Publish a complete mode-0600 file, atomically refusing an existing destination on creation.
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(value.encode("utf-8"))
            file.flush()
            os.fsync(file.fileno())
            if replace:
                temp.replace(path)
            else:
                os.link(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def save_state(path, record, *, replace=False):
    save_file(path, json.dumps(record, indent=2) + "\n", replace=replace)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def receipt_path(pdf_digest, agent):
    identity = sha256(f"{pdf_digest}:{agent}".encode("ascii")).hexdigest()
    return Path.home() / ".local/state/cspaper-review" / f"{identity}.json"


def submit(args):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.agent):
        raise ValueError("use an agent ID from the CSPaper platform")
    if not args.pdf.is_file():
        raise ValueError("input must be a PDF file")
    pdf = args.pdf.read_bytes()
    if not pdf.startswith(b"%PDF-"):
        raise ValueError("input is missing the PDF header")
    digest = sha256(pdf).hexdigest()
    state_path = receipt_path(digest, args.agent)
    if not args.confirm_upload:
        print(f"PDF SHA-256 {digest}\nAgent {args.agent}\nDestination https://{HOST}{REVIEW_PATH}"
              f"\nJob receipt {state_path}")
        return
    if args.confirm_upload != digest:
        raise ValueError("PDF SHA-256 changed since preview")
    if not KEY_FORMAT.fullmatch(os.environ.get("CSPAPER_API_KEY", "")):
        raise ValueError("enroll a csp_live_ CSPaper key and use sudo-secretspec run")

    record = {"pdf_sha256": digest, "agent_id": args.agent, "status": "SUBMISSION_UNCONFIRMED"}
    state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        save_state(state_path, record)
    except FileExistsError:
        raise ValueError(f"review already attempted for this PDF and template. Use receipt {state_path}") from None
    body, headers = form(pdf, args.agent)
    result = request("POST", REVIEW_PATH, body, headers)
    job = result.get("job_id")
    if not isinstance(job, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", job):
        raise ValueError("CSPaper did not return a valid job ID")
    print(f"Accepted review job {job}", flush=True)
    record.update(job_id=job, status=result.get("status", "PENDING"))
    save_state(state_path, record, replace=True)
    print(f"Job receipt {state_path}")


def status(args):
    record = json.loads(args.state.read_text())
    job = record.get("job_id")
    if not isinstance(job, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", job):
        raise ValueError("no confirmed job ID. Reconcile the attempt in CSPaper before another upload")
    review = request("GET", f"{REVIEW_PATH}s/{quote(job, safe='')}")
    state = str(review.get("status", "")).strip().upper()
    if state not in {"PENDING", "PROCESSING", "COMPLETED", "FAILED"}:
        raise ValueError("CSPaper returned an unknown job status")
    print(f"{job}: {state}")
    if state == "FAILED":
        return 1
    if state == "COMPLETED" and args.output:
        content = review.get("result")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("completed job has no review text")
        save_file(args.output, content.rstrip() + "\n")
        print(f"Saved review to {args.output}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    create = commands.add_parser("submit", help="preview or submit one PDF")
    create.add_argument("pdf", type=Path)
    create.add_argument("--agent", required=True, help="CSPaper review template ID")
    create.add_argument("--confirm-upload", metavar="SHA256", help="confirm upload of the previewed PDF")
    create.set_defaults(action=submit)
    fetch = commands.add_parser("status", help="check one job and optionally save the finished review")
    fetch.add_argument("--state", type=Path, required=True)
    fetch.add_argument("--output", type=Path, help="new output Markdown path")
    fetch.set_defaults(action=status)
    args = parser.parse_args()
    try:
        return args.action(args) or 0
    except FileExistsError:
        print("A receipt or output already exists. Reuse the recorded job before initiating another.", file=sys.stderr)
    except (HTTPException, OSError, ValueError, AttributeError, TypeError) as error:
        message = str(error) if type(error) is ValueError else type(error).__name__
        print(f"CSPaper: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
