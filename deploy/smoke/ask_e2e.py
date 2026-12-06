"""Ask an installed app VM one question end to end, through Caddy, as an Admin would (for the install tests).

    python3 ask_e2e.py https://10.0.0.4 /opt/enterprise-rag/.env CHAT_MODEL

Creates, through the Keycloak admin API, a direct-grant client and an Admin user (the bundled realm's UI client
allows only the browser flow), then through the RAG API: a Knowledge Base, an ingested Document stating a fact, and
an Application using CHAT_MODEL; then asks the Application about the fact. Prints one JSON line:
{"answer": ..., "hits": <sources from the Document that contain the fact>}. Exits 1 with the reason on failure.
Standard library only: it runs on the bare test machine. The certificate is Caddy's internal one, so not verified.
"""

import json
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE, ENV_FILE, CHAT_MODEL = sys.argv[1].rstrip("/"), sys.argv[2], sys.argv[3]
FACT = "The install-test lighthouse keeper is named Wilhelmina Quartz."
QUESTION = "Who is the install-test lighthouse keeper?"
TLS = ssl._create_unverified_context()


def fail(why: str) -> None:
    raise SystemExit(why)


def env(key: str) -> str:
    value = ""
    for line in open(ENV_FILE):
        if line.startswith(key + "="):
            value = line.rstrip("\n").split("=", 1)[1]
    return value


def call(method, path, *, token=None, json_body=None, form=None, body=None, content_type=None, expect=(200,)):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if json_body is not None:
        body, content_type = json.dumps(json_body).encode(), "application/json"
    elif form is not None:
        body, content_type = urllib.parse.urlencode(form).encode(), "application/x-www-form-urlencoded"
    if content_type:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(BASE + path, body, headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=600, context=TLS) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    if status not in expect:
        fail(f"{method} {path}: HTTP {status} {raw[:300]!r}")
    return json.loads(raw) if raw.strip() else None


def token(realm, client_id, username, password):
    form = {"grant_type": "password", "client_id": client_id, "username": username, "password": password}
    return call("POST", f"/idp/realms/{realm}/protocol/openid-connect/token", form=form)["access_token"]


def seed_identity() -> tuple[str, str]:
    admin = token("master", "admin-cli", env("KEYCLOAK_ADMIN_USER"), env("KEYCLOAK_ADMIN_PASSWORD"))
    client = call("GET", "/idp/admin/realms/rag/clients?clientId=rag-ui", token=admin)[0]
    client.pop("id", None)
    for mapper in client.get("protocolMappers", []):
        mapper.pop("id", None)
    client.update(clientId="install-test-cli", name="install-test-cli", directAccessGrantsEnabled=True, standardFlowEnabled=False)
    call("POST", "/idp/admin/realms/rag/clients", token=admin, json_body=client, expect=(201, 409))
    username, password = "install-test-admin", secrets.token_hex(8) + "-Rag1"
    user = {
        "username": username, "email": username + "@rag.local", "firstName": "Install", "lastName": "Test",
        "enabled": True, "emailVerified": True, "groups": ["rag-admins"],
        "credentials": [{"type": "password", "value": password, "temporary": False}],
    }  # fmt: skip
    call("POST", "/idp/admin/realms/rag/users", token=admin, json_body=user, expect=(201,))
    return username, password


def main() -> None:
    username, password = seed_identity()
    user_token = token("rag", "install-test-cli", username, password)

    kb = call("POST", "/api/v1/knowledge-bases", token=user_token, json_body={"name": "Install test"}, expect=(201,))
    grants = {"grants": [{"principal_type": "group", "principal_value": "rag-admins"}]}
    call("PUT", f"/api/v1/knowledge-bases/{kb['id']}/grants", token=user_token, json_body=grants)

    boundary = secrets.token_hex(12)
    html = f"<html><head><title>Lighthouse</title></head><body><p>{FACT}</p></body></html>\n"
    upload = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="lighthouse.html"\r\n'
        f"Content-Type: text/html\r\n\r\n{html}\r\n--{boundary}--\r\n"
    ).encode()
    doc = call("POST", f"/api/v1/knowledge-bases/{kb['id']}/documents", token=user_token, body=upload,
               content_type="multipart/form-data; boundary=" + boundary, expect=(202,))  # fmt: skip
    deadline = time.time() + 600
    while (status := call("GET", f"/api/v1/documents/{doc['id']}", token=user_token))["status"] != "COMPLETED":
        if status["status"] == "FAILED":
            fail(f"ingestion failed: {status.get('error')}")
        if time.time() > deadline:
            fail(f"ingestion still {status['status']} after 600s")
        time.sleep(3)

    app = {"name": "Install test", "knowledge_base_ids": [kb["id"]], "llm_provider": "openai-compatible", "llm_model": CHAT_MODEL}
    app = call("POST", "/api/v1/applications", token=user_token, json_body=app, expect=(201,))
    answer = call("POST", f"/api/v1/applications/{app['id']}/ask", token=user_token, json_body={"query": QUESTION})
    hits = sum(1 for s in answer["sources"] if s.get("document_id") == doc["id"] and "Quartz" in s.get("chunk_text", ""))
    print(json.dumps({"answer": answer["answer"], "hits": hits}))


main()
