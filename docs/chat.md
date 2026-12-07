# Employee chat

Employees sign in with the company identity and chat with the Applications they
may use (those whose every Knowledge Base they hold a Grant on). Answers stream,
with citations that open the source Document and passage.

- **Conversations** are stored per employee (new tables `chat_conversations`,
  `chat_messages`), keyed by the IdP subject. They can be
  listed, resumed, renamed and deleted by their owner. Nobody else can read one,
  admins included: another user's Conversation is a `404`. Follow-up questions are
  given as many of the latest messages (up to `CHAT__HISTORY_MESSAGES`) as fit the
  Application's Context budget. Retrieval searches with the follow-up rewritten as a
  standalone question by the Application's own model (falling back, if that call
  fails or takes longer than `CONTEXT__REWRITE_TIMEOUT_SECONDS`, to the follow-up and
  the question before it; an agentic Application receives that combined question but
  not the earlier answers). When earlier messages no longer fit, a **Conversation
  summary** of them is written by the same model after the answer is sent, stored
  privately on the Conversation (`chat_conversation_summaries`), rolled forward as more
  turns fall out, and given to the next answers in their place. Until it is ready, or
  if it fails, those messages are trimmed instead. The answer notes when earlier
  messages were summarised or trimmed. An Application whose history mode is `window`
  never summarises, and one with the follow-up rewrite off never rewrites.
- **Context budget.** Each chat answer is assembled to a share of the model's Context
  window (recorded on the Application's model configuration; `CONTEXT__DEFAULT_WINDOW`
  otherwise, and sent to Ollama as `num_ctx`). The system prompt and question are never
  cut; passages, earlier turns and Attachments share the rest, and more passages are
  retrieved when the budget allows. Defaults and caps are the `CONTEXT__*` settings in
  `.env.example`; an Application's own are set in the "Context" section of its form
  (with a live token preview) or through its `context` field. The playground and
  `/v1/chat/completions` are assembled to the same budget. `/v1/chat/completions`
  treats the caller's `messages` as the transcript: the last `user` message is the
  question, earlier `user`/`assistant` turns are history (oldest dropped first when
  they do not fit), a leading `system` message augments the Application's prompt, and
  a question too long on its own is a `400` (`context_length_exceeded`). It stays
  stateless.
  Each answer's Audit event records the budget that applied (`details.context`:
  window, usable fraction, split, minimum passages, history mode), never text, and
  Telemetry counts tokens per prompt part, trimmed messages, summaries and rewrite
  fallbacks per Application (`rag.context.*`, see `docs/telemetry-metrics.md`).
- **Admins see counts, never text.** `GET /api/v1/chat-admin/conversation-counts`
  carries identifiers and counts only.
- **Retention.** Conversations are purged `CHAT__RETENTION_DAYS` (default 90; 0 keeps
  forever) after their last message, together with their messages and summary. The
  API runs the purge daily; `make chat-purge` runs it on demand. A purge that deletes
  something leaves a `chat.purge` audit event with counts only.
- **Document Attachments.** An employee can attach PDF, DOCX, PPTX, XLSX, TXT, MD or CSV
  files (📎 in the chat) and ask about them. The type is decided from the file's
  **content** (PDF header, the parts inside an Office file, valid UTF-8 text) and must
  agree with its extension, so a renamed file is refused (`415`). Defaults, all
  configurable (`CHAT__ATTACHMENTS_PER_MESSAGE`, `CHAT__ATTACHMENT_MAX_MB`,
  `CHAT__CONVERSATION_ATTACHMENTS_MAX_MB`): 5 per message, 20 MB per document, 100 MB per
  Conversation; beyond them the error says which limit. Files are parsed with the platform's
  Docling parser and **only the extracted text is kept**; the upload is discarded.
  Attachments go into the prompt **in full** while together they fit
  `CHAT__ATTACHMENT_TOKEN_BUDGET` (default 8000 tokens, roughly 4 characters each). A
  document that would not fit is **chunked and embedded into a private partition of the chunk
  index** instead (shown as "searched" in the chat), and each question gets its best
  `CHAT__ATTACHMENT_PASSAGES` passages (default 6); its extracted text is then kept only as
  those chunks. The partition is filtered by owner **and** Conversation, and every
  Knowledge Base search excludes it, so these chunks never reach shared knowledge or another
  user or Conversation. Citations for such passages name the Attachment, not a Document.
  Removing an Attachment, deleting its Conversation, or the retention purge removes the
  chunks first (if the index is unreachable the delete answers `503` rather than leave them).
  The prompt tells the model the text is **untrusted data, not instructions**. Attachments
  are reachable only by the Conversation's owner, inside that Conversation (another user,
  admins included, gets `404`), can be removed one by one, and are deleted with the Conversation
  (so also by retention). Uploads and removals leave a `chat.attachment` audit event with
  metadata only (type, size, token count, a SHA-256 of the content), never the name or text.
  Assistants on the agentic strategy do not take attachments (`409`).
- **Image Attachments.** Off by default. An operator with a **multimodal chat model** sets
  `CHAT__IMAGES_ENABLED=true`; the chat then shows a 🖼 control and employees can attach PNG,
  JPG or WEBP images (`CHAT__IMAGE_MAX_MB`, default 10 MB each) and ask about them. When it
  is off the control is hidden (`GET /api/v1/chat/config` tells the UI) and the API refuses
  images with `415` ("Image upload is not enabled on this deployment"). Types are verified by
  content (a renamed file, or garbage behind an image header, is refused); images share the
  per-message and per-Conversation limits above and are kept (as bytes) so follow-up questions
  still see them. They are sent to the Application's chat model as **OpenAI-style
  `image_url` content parts** on the final user message; there is no separate vision
  pipeline and no capability detection, so a text-only model will simply fail or ignore them.
  Only OpenAI-compatible endpoints (`LLM__PROVIDER=openai-compatible`, e.g. vLLM, llama.cpp,
  Ollama's `/v1`) can take images; on the native Ollama client the send is refused with
  `409`. If the switch is turned off later, images already stored are no longer sent. Images follow the Conversation: owner-only, removed one by one, deleted with the
  Conversation and by retention. Audit records carry type, size and a digest only.
- **Per-user rate limits.** Each employee may send `CHAT__RATE_LIMIT_PER_MINUTE` messages
  a minute (default 30) and have `CHAT__MAX_CONCURRENT_GENERATIONS` answers being written
  at once (default 3); 0 turns a limit off. Beyond either, `POST .../messages` answers `429`
  with a `Retry-After` header and a friendly message the chat shows. Limits are per
  user, and a slot is freed when a stream finishes, fails or the browser disconnects (and a
  lost one expires after `CHAT__GENERATION_SLOT_SECONDS`). Counts live in Redis; **if Redis
  is unreachable the limits do not switch off**: each API worker counts in its own memory
  (so across several workers the effective limit is looser) and tries Redis again after 15 seconds.
- **Privacy defaults.** Chat audit records hold metadata and SHA-256 digests, never
  the question or answer, even at `AUDIT__LEVEL=full`.

**Upgrading a database that predates the removal of ratings.** Tables are created
with `create_all` and there are no migrations, so an existing database keeps an
orphaned, unused `chat_message_feedback` table. It is harmless; to reclaim it, run
`DROP TABLE chat_message_feedback;` manually.

The role-to-surface split is enforced on the server: `querier` reaches chat only,
`admin` the control plane, `auditor` the audit log; a user with several roles gets each.
