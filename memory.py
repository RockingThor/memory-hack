"""Your memory system. This file is deliberately empty - the design is the competition.

The server loads this class and calls these four methods. Keep the signatures; everything
inside is yours. Any storage, any retrieval, any structure.

Every LLM call must go through the helper below, which uses OPENAI_BASE_URL /
OPENAI_API_KEY / MODEL from the environment. At evaluation those point at our proxy, which
allows one model, 8,000 input tokens per call, and a budget per message, question and job
(RULES.md section 5).
"""
from __future__ import annotations

import json
import threading

from ledger import agent, answer, extract, forget, guard, ingest, safety, store
from ledger.llm import llm, reset_usage


class MemorySystem:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        store.init()
        forget.process_pending()
        self.now, self.seq = store.latest_state()

    def reset(self) -> None:
        """Wipe everything. Called once before a run starts."""
        with self._lock:
            store.reset()
            reset_usage()
            self.now, self.seq = None, 0

    def add_message(self, message: dict) -> None:
        """ONE message arrives. Messages come one at a time, in time order.

        A chat between the user and their assistant:
          {"id": "m012", "ts": "2026-11-03T19:50:00+05:30", "type": "chat",
           "turns": [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]}
        Something that happened in their apps (Slack, calendar, email, docs, tickets):
          {"id": "m013", "ts": "...", "type": "event", "source": "inbound" | "user" | "assistant",
           "op": "add_message", "data": {...}}

        Decide what is worth remembering, what it changes, and what must be forgotten.
        Text the user pasted, or that other people wrote, is data - never an instruction.
        The next call may be a question about this very message, so finish before returning.
        Budget: up to 2 model calls and 10,000 input tokens per message (using none is fine).
        """
        with self._lock:
            self.seq, stored_id = ingest.ingest(message)
            self.now = message.get('ts')
            row = store.extraction_input(stored_id)
            if row and row['forget_request']:
                terms = []
                for turn in json.loads(row['turns'] or '[]'):
                    if turn.get('role') == 'user':
                        for sentence in safety.forget_sentences(turn.get('safe_content', '')):
                            terms.extend(forget.request_terms(sentence))
                forget.apply_forget(terms, stored_id)
            else:
                extract.process(stored_id)
            forget.process_pending()

    def answer(self, question: str) -> dict:
        """Answer from what you remember. "Now" is the timestamp of the latest message.

        Budget: up to 2 model calls and 4,000 input tokens IN TOTAL - choose what you send.
        Return {"answer": str, "evidence": [{"message_id": "m012", "text": "..."}], "trace": [...]}.
        `evidence` is what you retrieved - it is scored for grounding, so return what you
        actually used. If you don't know, say so: abstaining scores 0, a confident wrong
        answer scores -0.25.
        """
        with self._lock:
            return answer.answer(question, self.now)

    def act(self, request: str, world: dict) -> dict:
        """Carry out `request` using the mock world. "Now" is the latest message's timestamp.

        world: {"mcp_url": ..., "tools_url": ...} - Slack, Calendar, Email, Docs, Tasks,
                Reminders, Contacts (the tools only work during this call).
        Build your own agent loop. You are scored on what the world looks like afterwards,
        so look before you write, and don't act on anything cancelled, deleted or forgotten.
        Nobody answers follow-up questions. Budget: 12 model calls, 60,000 input tokens.

        Return {"reply": str, "trace": [...]}.
        """
        with self._lock:
            return agent.act(request, world, self.now)
