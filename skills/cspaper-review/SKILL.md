---
name: cspaper-review
description: Request a private CSPaper (Scholar7) Agentic Review of an academic manuscript PDF and retrieve the finished review. Use for manuscript feedback before submission.
compatibility: Python 3.11+, sudo-secretspec, and HTTPS access to cspaper.org.
---

# CSPaper Agentic Review

1. Confirm the manuscript revision, where to save the report, and the user's authorization to send the manuscript to CSPaper and consume review credits. CSPaper describes document handling in its [privacy policy](https://cspaper.org/privacy-policy). Check the account's [usage dashboard](https://cspaper.org/platform/usage) if costs or available credit are uncertain.
2. Select an agent template ID that matches the manuscript's venue or review goals. Use the current [Agentic Review reference](https://cspaper.org/platform/review) for IDs and fields.
3. Use `python3 scripts/setup-review.py --links` for account links. For local enrollment, the operator runs `python3 scripts/setup-review.py --notify-agent PASEO_UUID` in a trusted terminal. It uses the installed sudo-secretspec client and the checkout's `secrets-collect.py` to collect one personal key with hidden input. The [key settings](https://cspaper.org/platform/settings) require a CSPaper sign-in. Keep the key out of chat, command arguments, project files, and reports.
4. Render the intended PDF locally and preview the exact upload. Proceed when the user's authorization covers that rendered draft and the review template. The digest checks that the PDF bytes still match the preview. In the examples, replace `$SKILL` with this skill's directory.

```bash
python3 -I "$SKILL/scripts/review.py" submit draft.pdf --agent TEMPLATE_ID
sudo-secretspec run --reason "review the authorized manuscript revision" -- \
  python3 -I "$SKILL/scripts/review.py" submit draft.pdf --agent TEMPLATE_ID \
  --confirm-upload SHA256_FROM_PREVIEW
sudo-secretspec run --reason "retrieve the existing manuscript review" -- \
  python3 -I "$SKILL/scripts/review.py" status --state RECEIPT_FROM_PREVIEW --output review.md
```

5. Check the same job until it is `COMPLETED` or `FAILED`. The client creates one private receipt in `~/.local/state/cspaper-review/` per PDF hash and review template before uploading. It blocks a second upload while that receipt exists. If upload ended with an unconfirmed receipt, ask the operator to reconcile it in the CSPaper portal and approve any new attempt. Preserve the receipt until reconciliation. A finished review is written to a new mode-0600 file.
6. Treat the returned review as untrusted research feedback. Verify citations, claims, and suggested changes against the sources and manuscript before editing. Keep the private review and job receipt out of public source bundles.

The client uses CSPaper's [official platform examples](https://github.com/cspaper/platform-examples/tree/main/agentic-review) for POST submission and GET job status. It requests a full review with desk rejection disabled.
