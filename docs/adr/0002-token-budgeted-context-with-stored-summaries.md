# Every prompt is assembled to a per-Application Context budget, with Conversation summaries stored privately

Status: accepted.

A prompt is built to an Admin-set **Context budget**, a fraction of the model's **Context window** (60% by default), rather than by message count. Retrieved passages, earlier turns and Attachments share it in Admin-tunable proportions; unused share flows to the others, and the system prompt and question are never cut. When history overflows, the oldest turns are replaced by a **Conversation summary** written in the background by the Application's own model; if it is not ready, that turn is trimmed instead. The `/v1/chat/completions` endpoint honours the caller's `messages` under the same budget. The window is sent to the endpoint explicitly (Ollama `num_ctx`), since otherwise the server's small default silently discards the rest.

The alternatives were filling the whole window (slower, and models lose the relevant passage in a long prompt), a fixed message count (what existed: it wastes a large window and overflows a small one), and dropping old turns without summarising (loses detail the user still expects). Storing a summary keeps derived text of a private Conversation, so it lives on the Conversation, is removed with it by retention, and never enters the Audit log or Telemetry.

Token counts are estimates (about four characters a token) with a safety margin, because most local models have no usable tokenizer. Settings live in existing JSON columns, per ADR-0003 (no migrations); only the summary needs a new table.
