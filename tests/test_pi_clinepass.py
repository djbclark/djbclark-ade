"""Provider contract and real Pi error-path tests; no external inference."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "pi-extensions/clinepass/index.mjs"


def test_subscription_catalog_and_registration():
    script = """
import { registerHooks } from "node:module";
registerHooks({
  resolve(specifier, context, next) {
    if (specifier === "@earendil-works/pi-ai") {
      return { url: "data:text/javascript,export function openAICompletionsApi() { return { stream(){}, streamSimple(){} }; }", shortCircuit: true };
    }
    return next(specifier, context);
  },
});
const { default: provider } = await import("./pi-extensions/clinepass/index.mjs");
const registration = [];
provider({
  registerProvider: (p) => registration.push({
    id: p.id,
    name: p.name,
    models: p.getModels(),
    authSourcePromise: p.auth.apiKey.check({}),
  }),
});
const out = [];
for (const r of registration) {
  out.push({ id: r.id, name: r.name, models: r.models, authCheck: await r.authSourcePromise });
}
console.log(JSON.stringify(out));
"""
    data = json.loads(subprocess.check_output(["node", "--input-type=module", "-e", script], cwd=ROOT))
    assert [r["id"] for r in data] == ["clinepass", "clinepass-t-e", "clinepass-dclark-us"]
    assert [r["authCheck"] for r in data] == [
        {"type": "api_key", "source": "CLINE_API_KEY"},
        {"type": "api_key", "source": "CLINE_PASS_KEY_2_TE"},
        {"type": "api_key", "source": "CLINE_API_KEY_DCLARKUS"},
    ]
    models = data[0]["models"]
    assert len(models) == 15
    assert len({m["id"] for m in models}) == 15
    assert all(m["provider"] == "clinepass" and m["baseUrl"] == "https://api.cline.bot/api/v1"
               and m["api"] == "openai-completions"
               and m["headers"] == {"X-Response-Format": "openai"}
               and m["id"].startswith("cline-pass/") and m["contextWindow"] > m["maxTokens"] > 0
               and m["compat"]["maxTokensField"] == "max_tokens"
               for m in models)


@pytest.mark.parametrize("provider", ["clinepass", "clinepass-t-e", "clinepass-dclark-us"])
@pytest.mark.parametrize("failure", ["missing", 401, 402])
def test_pi_reports_credential_and_provider_failures(tmp_path, failure, provider):
    pi = shutil.which("pi")
    if not pi:
        pytest.skip("real Pi CLI installed by pi-clinepass CI")
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.headers.get("Authorization"))
            self.send_response(failure if isinstance(failure, int) else 500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": {"message": "fixture authentication failure" if failure == 401
                                                 else "fixture subscription balance exhausted"}}).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    broker = bindir / "sudo-secretspec"
    broker.write_text("#!/bin/sh\n" + ("exit 1\n" if failure == "missing" else "printf fixture-key\n"))
    broker.chmod(0o700)
    wrapper = tmp_path / "provider.mjs"
    wrapper.write_text(f"import provider from {json.dumps(EXTENSION.as_uri())};\n"
                       f"export default pi => provider({{registerProvider:p=>pi.registerProvider({{...p,"
                       f"getModels:()=>p.getModels().map(m=>({{...m,baseUrl:'http://127.0.0.1:{server.server_port}/v1'}})),"
                       f"getAllModels:()=>p.getModels().map(m=>({{...m,baseUrl:'http://127.0.0.1:{server.server_port}/v1'}}))"
                       f"}})}});\n")
    agent = tmp_path / "agent"
    agent.mkdir()
    settings = agent / "settings.json"
    before = '{"defaultProvider":"retain","extensions":[],"customSetting":"retain"}\n'
    settings.write_text(before)
    env = {**os.environ, "PI_CODING_AGENT_DIR": str(agent), "PATH": str(bindir) + os.pathsep + os.environ["PATH"]}
    env.pop("CLINE_API_KEY", None)
    try:
        result = subprocess.run([pi, "--no-extensions", "-e", str(wrapper), "--no-skills", "--no-context-files",
                                 "--no-mcp", "--no-tools", "--no-session", "--provider", provider,
                                 "--model", "cline-pass/deepseek-v4.1-flash", "--mode", "json", "-p", "Reply OK"],
                                cwd=tmp_path, env=env, capture_output=True, text=True, timeout=45)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    output = result.stdout + result.stderr
    assert "fixture-key" not in output
    if failure == "missing":
        assert not calls
        assert "broker exited with code 1" in output
    else:
        assert calls and all(key == "Bearer fixture-key" for key in calls)
        assert "fixture authentication failure" in output if failure == 401 else "fixture subscription balance exhausted" in output
    assert settings.read_text() == before
