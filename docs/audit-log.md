# Audit log

`AUDIT__LEVEL` turns on a structured audit trail in the platform's own
PostgreSQL (`audit_events`). It's a record a compliance team can query and
export: who asked what, which knowledge they were allowed to search, what was
retrieved, and what was answered.

| Level | Recorded |
|-------|----------|
| `off` (default) | Nothing. No database writes. |
| `metadata` | Everything below except text: the query and answer are kept only as SHA-256 digests. To check whether a particular question was asked, hash it and compare the digests. |
| `full` | As `metadata`, plus the query and answer text. |

**What produces an event**

| Action | When | Notable fields |
|--------|------|----------------|
| `query.answer` | `/api/v1/ask`, `/stream`, `/ask-agentic`, the playground, `/v1/chat/completions` (streaming too) | caller (end user and/or API key), application, knowledge bases *requested / permitted / dropped* by grants, retrieved chunk IDs with scores, model, cache hit, latency, outcome |
| `query.search` | `/api/v1/hybrid-search` | as above, without an answer |
| `admin.mutation` | every POST/PUT/PATCH/DELETE on the control plane | route template, path parameters, status code, caller |
| `access.denied` | any other `401`/`403` | route, caller if known |
| `audit.export` | an export of the audit log | format and filters |
| `audit.purge` | `make audit-purge` | cutoff, rows deleted, OS user |
| `uploads.cleanup` | `make uploads-cleanup` | days, files removed, bytes freed, OS user |
| `chat.attachment` | a document attached to or removed from a Conversation | event, Conversation and Attachment ids, type, size, tokens, content digest (never name or text) |
| `chat.purge` | the daily chat retention purge, `make chat-purge` | cutoff, days, Conversations deleted (counts only) |

Every event also has the `X-Request-ID`, the client IP (taken from
`X-Forwarded-For` only when the peer is in `AUTH__TRUSTED_PROXY_CIDRS`) and the
user agent. The outcome is `ok`, `denied` (the caller could read none of the
knowledge they asked about, or got a 401/403) or `error`. In the knowledge-base
fields, `null` means unrestricted or global and `[]` means none.

**Reading it.** Anyone with the `auditor` role can use the **Audit Log** page in
the admin UI or the API. Admins hold that role unless
`AUTH__ADMIN_CAN_READ_AUDIT=false`.

- `GET /api/v1/audit/events` accepts filters `actor`, `action`, `outcome`,
  `application_id`, `knowledge_base_id`, `request_id`, `since` and `until`.
  Results are newest first; pass `next_cursor` back as `cursor` for the next page.
- `GET /api/v1/audit/events/{id}` returns one event.
- `GET /api/v1/audit/export?format=csv|ndjson` streams every matching event.
  In CSV, cells a spreadsheet would execute are prefixed with `'`.

There is no API to change or delete events.

**When the audit write fails.** With `AUDIT__FAIL_MODE=log` (the default) the
error is logged and the response is served. With `deny`, an answer or export
that can't be audited is refused with `503`. A stream has already delivered its
answer by then, so it ends with an error event instead. Admin changes are
recorded after they complete, so a failed write never alters their response.

**Retention.** Nothing is deleted automatically.
`make audit-purge DAYS=365` (or `AUDIT__RETENTION_DAYS` plus `make audit-purge`)
deletes older events inside the `rag-api` container. It leaves an `audit.purge`
event in the same transaction. There is no HTTP endpoint for purging.

**Append-only at the database level.** For stricter deployments, have the API
connect as a role that can insert and read audit rows but not change them, and
run purges as a separate role. A table's owner can always grant its rights
back, so `audit_events` must be owned by a third role. Start the API once as
that owner so it creates the tables, then switch the API to `rag_app`:

```sql
ALTER TABLE audit_events OWNER TO rag_owner;
GRANT SELECT, INSERT ON audit_events TO rag_app;
GRANT SELECT, INSERT, DELETE ON audit_events TO rag_retention;  -- purge job only
```

**Limits.** Reads of the audit log itself are not recorded; exports are. For
`admin.mutation` events on create endpoints, `resource_id` is empty because the
new ID is only in the response body. A tamper-evidence hash chain is a planned
follow-up.
