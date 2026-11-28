### Fixed

- Rebound the `codex` router service in `config/ade.toml` (`pool = ["codex", "default"]`, `billing = "subscription"`) and `bin/route_agent.py` to the ChatGPT/Codex monthly subscription (`openai:codex`), unblocking Codex `frontier` (`gpt-*-astra`) and everyday (`gpt-*-sol`/`gpt-*-luna`) routing while keeping exhausted `openai_api` prepaid credits isolated (#1034).
