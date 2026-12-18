"""Post-deploy smoke test for pulumi-events, run by the Delivery ``smoke`` job.

Checks the deployed server at ``ENDPOINT`` (the app stack's ``public_url``):

1. ``GET /health`` returns 200 with ``{"status": "ok"}``. Retried until ``SMOKE_WAIT``
   seconds pass, because a new task and CloudFront changes take a while to go live.
2. The OAuth protected-resource metadata advertises ``ENDPOINT/mcp``, so OAuth clients
   (the claude.ai connector) are sent to the URL that was just deployed.
3. An unauthenticated ``POST /mcp`` gets 401 with ``resource_metadata`` on ``ENDPOINT``.
4. With the static bearer token, MCP ``initialize`` + ``tools/list`` returns exactly the
   tools declared with ``@mcp.tool`` in ``src/pulumi_events/tools`` at this commit.

The token comes from ``MCP_AUTH_TOKEN`` or, when unset, from ``pulumi env open`` on
``SMOKE_ESC_ENV`` (the job's ``PULUMI_ACCESS_TOKEN`` is the pipeline identity, which can
open that environment). It is never printed. Stdlib only: run from the repo root with
``python3 delivery/smoke.py``. On success it writes ``{"checked", "tools"}`` to the file
named by ``DELIVERY_OUTPUTS`` when that is set.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ENDPOINT = os.environ.get("ENDPOINT", "").rstrip("/")
WAIT = int(os.environ.get("SMOKE_WAIT", "600"))
ESC_ENV = os.environ.get("SMOKE_ESC_ENV", "pulumi/marketing/pulumi-events")
TOKEN_KEY = "pulumi-events-infra:authToken"  # noqa: S105 - config key name, not a secret
TOOLS_DIR = Path(__file__).resolve().parent.parent / "src" / "pulumi_events" / "tools"
MCP_ACCEPT = "application/json, text/event-stream"
HTTP_OK = 200
HTTP_UNAUTHORIZED = 401


def fail(msg: str) -> None:
    """Print the failure and exit non-zero, which fails the Delivery job."""
    print(f"FAIL: {msg}", file=sys.stderr)
    sys.exit(1)


def request(
    path: str, *, method: str = "GET", body: dict | None = None, headers: dict | None = None
) -> tuple[int, dict, str]:
    """Send a request to ENDPOINT and return status, lower-cased headers and body."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(ENDPOINT + path, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            headers_out = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers_out, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read().decode()


def check_health() -> None:
    """Wait until /health answers ok, or fail after WAIT seconds."""
    deadline = time.monotonic() + WAIT
    last = ""
    while True:
        try:
            status, _, text = request("/health")
            if status == HTTP_OK and json.loads(text).get("status") == "ok":
                print(f"ok   /health {status}")
                return
            last = f"{status} {text[:200]}"
        except Exception as e:  # noqa: BLE001 - DNS, TLS and connection errors all mean "not yet"
            last = repr(e)
        if time.monotonic() > deadline:
            fail(f"/health not ok after {WAIT}s: {last}")
        time.sleep(15)


def check_oauth_metadata() -> None:
    """Check that the protected-resource metadata points at ENDPOINT/mcp."""
    status, _, text = request("/.well-known/oauth-protected-resource/mcp")
    if status != HTTP_OK:
        fail(f"protected-resource metadata returned {status}")
    resource = json.loads(text).get("resource", "").rstrip("/")
    if resource != f"{ENDPOINT}/mcp":
        fail(f"metadata resource is {resource!r}, expected {ENDPOINT}/mcp")
    print(f"ok   protected-resource metadata -> {resource}")


def check_unauthenticated() -> None:
    """Check that /mcp rejects anonymous calls and points them at our metadata."""
    status, headers, _ = request(
        "/mcp",
        method="POST",
        body={"jsonrpc": "2.0", "id": 0, "method": "ping"},
        headers={"Accept": MCP_ACCEPT},
    )
    challenge = headers.get("www-authenticate", "")
    if status != HTTP_UNAUTHORIZED or f'resource_metadata="{ENDPOINT}/' not in challenge:
        fail(f"unauthenticated POST /mcp: {status}, www-authenticate={challenge!r}")
    print("ok   unauthenticated POST /mcp -> 401")


def auth_token() -> str:
    """Return the static bearer token from MCP_AUTH_TOKEN or the ESC environment."""
    token = os.environ.get("MCP_AUTH_TOKEN", "")
    if token:
        return token
    proc = subprocess.run(
        ["pulumi", "env", "open", ESC_ENV, "--format", "json"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        fail(f"pulumi env open {ESC_ENV} failed: {proc.stderr.strip()[:300]}")
    token = json.loads(proc.stdout).get("pulumiConfig", {}).get(TOKEN_KEY, "")
    if not token:
        fail(f"{TOKEN_KEY} not found in {ESC_ENV}")
    return token


def rpc_result(text: str, content_type: str) -> dict:
    """Return the JSON-RPC message from a JSON or SSE (streamable HTTP) response."""
    if "text/event-stream" in content_type:
        for line in text.splitlines():
            if line.startswith("data:"):
                msg = json.loads(line[5:].strip())
                if "result" in msg or "error" in msg:
                    return msg
        fail(f"no JSON-RPC message in SSE response: {text[:200]}")
    return json.loads(text)


def expected_tools() -> set[str]:
    """Return the tool names declared with @mcp.tool in src/pulumi_events/tools."""
    names: set[str] = set()
    for path in sorted(TOOLS_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                func = dec.func if isinstance(dec, ast.Call) else dec
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "tool"
                    and getattr(func.value, "id", "") == "mcp"
                ):
                    kw = {k.arg: k.value for k in getattr(dec, "keywords", [])}
                    names.add(ast.literal_eval(kw["name"]) if "name" in kw else node.name)
    return names


def check_tools() -> int:
    """Run MCP initialize + tools/list and compare the tools with the code."""
    headers = {"Accept": MCP_ACCEPT, "Authorization": f"Bearer {auth_token()}"}
    status, resp_headers, text = request(
        "/mcp",
        method="POST",
        headers=headers,
        body={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "delivery-smoke", "version": "1"},
            },
        },
    )
    if status != HTTP_OK:
        fail(f"initialize returned {status}: {text[:200]}")
    init = rpc_result(text, resp_headers.get("content-type", ""))
    if "error" in init:
        fail(f"initialize error: {init['error']}")
    if session := resp_headers.get("mcp-session-id"):
        headers["Mcp-Session-Id"] = session
    headers["MCP-Protocol-Version"] = init["result"]["protocolVersion"]
    request(
        "/mcp",
        method="POST",
        headers=headers,
        body={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )

    tools: set[str] = set()
    cursor = None
    for i in range(2, 20):
        params = {"cursor": cursor} if cursor else {}
        status, resp_headers, text = request(
            "/mcp",
            method="POST",
            headers=headers,
            body={"jsonrpc": "2.0", "id": i, "method": "tools/list", "params": params},
        )
        if status != HTTP_OK:
            fail(f"tools/list returned {status}: {text[:200]}")
        msg = rpc_result(text, resp_headers.get("content-type", ""))
        if "error" in msg:
            fail(f"tools/list error: {msg['error']}")
        tools |= {t["name"] for t in msg["result"]["tools"]}
        cursor = msg["result"].get("nextCursor")
        if not cursor:
            break

    expected = expected_tools()
    if tools != expected:
        fail(
            f"tools differ from code: missing={sorted(expected - tools)} "
            f"unexpected={sorted(tools - expected)}"
        )
    print(f"ok   tools/list -> {len(tools)} tools, matches src/pulumi_events/tools")
    return len(tools)


def main() -> None:
    """Run all checks against ENDPOINT."""
    if not ENDPOINT.startswith("https://"):
        fail(f"ENDPOINT must be an https URL, got {ENDPOINT!r}")
    print(f"smoke test against {ENDPOINT}")
    check_health()
    check_oauth_metadata()
    check_unauthenticated()
    count = check_tools()
    if out := os.environ.get("DELIVERY_OUTPUTS"):
        Path(out).write_text(json.dumps({"checked": ENDPOINT, "tools": count}))


if __name__ == "__main__":
    main()
