from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/cspaper-review/scripts/review.py"


def load_client():
    spec = spec_from_file_location("cspaper_review_client", SCRIPT)
    client = module_from_spec(spec)
    spec.loader.exec_module(client)
    return client


@pytest.mark.parametrize("confirmed", [False, True])
def test_same_pdf_and_template_do_not_submit_twice(tmp_path, monkeypatch, confirmed):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CSPAPER_API_KEY", "csp_live_test")
    pdf = b"%PDF-1.7\nexample"
    args = SimpleNamespace(
        pdf=tmp_path / "draft.pdf", agent="example", confirm_upload=sha256(pdf).hexdigest()
    )
    args.pdf.write_bytes(pdf)
    calls = []

    def post(method, path, body, headers):
        calls.append((method, path))
        if not confirmed:
            raise TimeoutError
        return {"job_id": "review-123", "status": "PENDING"}

    client = load_client()
    monkeypatch.setattr(client, "request", post)
    if confirmed:
        client.submit(args)
    else:
        with pytest.raises(TimeoutError):
            client.submit(args)

    receipt = client.receipt_path(args.confirm_upload, args.agent)
    assert receipt.stat().st_mode & 0o777 == 0o600
    record = json.loads(receipt.read_text())
    assert record["status"] == ("PENDING" if confirmed else "SUBMISSION_UNCONFIRMED")
    assert record.get("job_id") == ("review-123" if confirmed else None)

    fresh_client = load_client()
    monkeypatch.setattr(fresh_client, "request", post)
    args.pdf = tmp_path / "renamed.pdf"
    args.pdf.write_bytes(pdf)
    with pytest.raises(ValueError, match="review already attempted"):
        fresh_client.submit(args)
    assert calls == [("POST", "/api/platform/review")]
