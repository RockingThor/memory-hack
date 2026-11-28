# MEMORY.md

## 1. What I store, and what I throw away

Each incoming message gets one raw row with its arrival sequence, timestamp, original payload, searchable text and a safe version. Chat turns retain their roles. User turns are `user_said`, user app events are `user_action`, other people's events are `inbound`, and assistant turns and events are `assistant`. A mixed chat has one raw row with separately classified turns. Assistant turns are excluded from fact extraction.

Extraction considers user chat turns and selected inbound or user-action messages. It skips short event chatter, assistant content, redacted messages and detected forget requests. Facts have a subject, relation, value, kind, `said` or `inferred` origin, salience, validity dates and a verbatim supporting quote. The code verifies quotes against safe input. It also stores to-dos and standing preferences. Pasted or forwarded text and other untrusted content are data. A pattern scan quarantines instruction-like spans and masks them in safe text before extraction.

## 2. How it is stored

SQLite uses `/tmp/ledger.db` by default, configurable with `LEDGER_DB`, in WAL mode with a lock and a connection per operation. Tables hold raw messages, facts, fact-to-message sources, commitments and their history, to-dos, standing preferences, quarantine, tombstones, pending forget requests and forget-topic hints. FTS5 indexes raw text and fact fields. The indexes are kept in sync by triggers.

## 3. What happens at recall time

Retrieval uses structured fields and FTS5 BM25, resolves owners and ambiguous names, applies source-time and date filters, ranks candidates and follows a limited one-hop link. Superseded values appear as previous notes, with source IDs. Deleted, redacted, quarantined and tombstoned content is excluded from the returned context. The retriever packs at most 2,800 estimated tokens. The answer path repacks context to 1,350 estimated tokens and checks that its one or two calls total at most 4,000 input tokens. It uses safe source excerpts as evidence, checks for stale values and invalid IDs, and abstains or uses a sourced template when needed.

## 4. How a fact changes

Relations are normalized. For a single-valued relation, a new value supersedes the active row, sets its `valid_to`, and points back with `supersedes_id`. Multi-valued allergies and people append. Matching calendar moves also supersede appointment facts, and commitment history retains prior values. Fact quotes are checked against the supplied safe text. The system does not build memory summaries.

## 5. What a delete removes

Only a detected explicit request in a direct user chat turn starts a new forget cascade. Previously stored pending forget entries are also processed at startup and after ingestion. The resolver finds distinctive terms and related earlier user context. It redacts matching raw text, safe text, turns and payloads, updates search rows, clears affected facts and their sources and fact-search rows, follows supersession links, and removes or marks affected to-dos, preferences, commitments, history and quarantine data. Tombstones prevent later matching material from being extracted, and output scrubbing covers nested responses and tool results. Matching and alias resolution are heuristic, so the tests and source should be reviewed for cases outside the practice data.

## 6. The agent

The agent builds a bounded memory brief, selects relevant mock-world tool schemas and uses a model tool loop. It reads before writes and applies deterministic checks for recipient ambiguity, cancelled plans, calendar and remembered travel conflicts, quiet hours, forgotten terms, duplicate items, meeting ownership and writes outside the request. It can schedule a message for the next morning when a standing time rule blocks sending now. Tool results and final replies are scrubbed, and tool-result instructions are treated as untrusted data.

## 7. Cost

Extraction uses at most one model call per eligible message. Answers use up to two, and jobs use up to ten planning calls plus a final reply call. In the three `p8a`–`p8c` offline-judge practice runs, extraction made 40 calls for 43 messages, answers averaged 0.8 calls each, and jobs averaged 3.2–3.4 calls each. Total reported gateway usage was 83–84 calls per run. These are practice measurements, not hidden-test results.

## 8. Tools I coded with

Codex, using MODEL_NAMES_HERE for Prompts 1 through mid-7 and Prompt 10. Cursor, using MODEL_NAMES_HERE for mid-7 through Prompt 8. The project sessions belong in `prompt_history/`.

## 9. With another day

I would improve person resolution using world contacts, test date and alias matching on more varied histories, and reduce model variance on broad importance questions. I would also test the deletion and action guards against more ambiguous wording and longer histories.
