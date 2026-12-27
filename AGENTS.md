# AGENTS.md

This file guides future agent work in this repository. Read it before changing
KingdeeMCP.

## OAuth gateway

- The main and kingdee-oauth branches use the same gateway. Keep the single
  Casdoor issuer, audience and PKCE callback. Never copy the old MCP's tokens.
- Each enabled center has its own systemd credential and separate ERP client.
  Production is the default. A historical center is always read-only. The
  active_legacy policy is only for an explicitly authorized, still-active
  history center. Sandbox is opt-in and never a default. Do not route on
  a mutable global selection or widen inherited center permissions.
- An authenticated subject alone has no ERP access. Verified bindings default
  to write unless an administrator restricts them. Keep single-center calls
  compatible, check the binding version again before dispatch, never retry
  a write on ambiguous failure, and verify the ERP UID of the exact cookie used.
- Use only mocked centers for destructive tests. See docs/multi-center.md.
- Account management uses the same Casdoor PKCE callback. Do not infer employee
  identity from ERP names. Test access requires an explicit per-subject grant
  for the configured database and verified ERP UID; never grant on JIT signup.
- Unbinding must preserve admin limits and increment the binding generation.

## Architecture and verification

- See README.md, docs/deployment.md, docs/oauth-gateway.md and docs/multi-center.md.
  The historical Bearer deployment is on kingdee-bearer. Do not mix systemd units.
- Python standard library HTTP/JSON-RPC, httpx HTTP/1.1 for ERP, PyJWT verification
  of the configured Casdoor signing keys. Do not trust Host or forwarded headers
  to choose a credential destination. Treat site.json as administrator-owned.
- Preserve the fixed client and PKCE path. DCR is opt-in. Freeze permissions at
  consent and check them again at exchange, dispatch and response delivery.
  A client registration is not proof of employment or ERP permissions.
- Keep downstream tokens opaque, store only hashes and encrypted upstream credentials.
  Never log OAuth URLs, request bodies, credentials, approval codes or cookie headers.
- Run the non-production suite in a clean environment:
  PYTHONPATH=src python -m pytest -q --ignore=tests/e2e tests
- See docs/ha-release.md for shared PostgreSQL state and rolling release
  checks. Verify the actual load balancer mode, retain shared write guards and
  claims, and verify the effective runtime package against the release;
  an old systemd bind mount can mask a new checkout.
- Run HA lock and revocation tests only against disposable PostgreSQL with
  mock ERP. Do not start integration tests against the live namespace.
- Keep examples fictional. Do not stage local site policies, employee data, state
  databases, deployment credentials, audit files or session captures.

## Development Rules

- Preserve existing MCP tool names unless a breaking change is explicitly
  planned.
- Prefer small, verifiable changes.
- Prefer typed helper objects for auth/session context over loose strings.
- Do not change Kingdee request formatting unless verified against a real
  Kingdee environment.
- Treat save, submit, audit, unaudit, delete, and push operations as high-risk
  surfaces.
- Workflow approval must use official DynamicFormService.WorkflowAudit, never
  Audit/UnAudit as a substitute. Bind UserId to LoginByAppSecret Context.UserId.
- Workflow task tools must filter by that authenticated user, require an exact
  receiver-task id before writing, and check the task is still pending.
- Never automatically retry a workflow write. Read task state after ambiguous
  results; changing a bill status is not evidence of workflow completion.
- Workflow tests may advance only explicitly authorized purpose-created samples.
- Material image integration uses `BD_Material`: upload writes `FIMAGE1`, while
  View/download reads `Image`. Keep the first version on database image storage
  (`ImgStorageType=A`) and accept only PNG/JPEG within
  `MCP_MATERIAL_IMAGE_MAX_BYTES`.
- Never upload an image to an audited material. `kingdee_material_image` upload
  must reject every status except `DocumentStatus=A`, must require a write-level
  scope, and must verify the saved bytes by size and SHA-256 before success.
- Serialize large image transfers through the dedicated material-image
  semaphore. Keep Base64 out of `structuredContent`; return it once as an MCP
  `image` content block so HTTP responses do not duplicate large payloads.
- Material image tests may use only purpose-created, unreviewed test materials.
  The tool must not submit, audit, unaudit, delete, or otherwise advance their
  business state.
- Keep read-only and write/high-risk tools clearly separated in code and docs.
- New config examples must use placeholders only.
- Never commit real tokens, AppSecret, SessionId, cookies, phone numbers, or
  environment-specific secrets.
