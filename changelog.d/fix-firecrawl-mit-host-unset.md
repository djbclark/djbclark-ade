### Security
- `bin/firecrawl_mit_bridge.py` skipped the PDF fetch lane (`mit-host-unset`) when `FIRECRAWL_ROUTER_MIT_HOST` was empty, instead of
  letting the fetcher connect to its own default SSH host with the SSH agent forwarded (#1070)
