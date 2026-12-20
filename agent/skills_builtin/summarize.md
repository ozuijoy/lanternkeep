---
name: summarize
description: Turn long text, a document, a web page or a chat thread into a structured brief with key points, decisions, numbers and open questions. Use when the user asks for a summary, TL;DR, brief, minutes or key takeaways.
---
# Structured summaries

Produce summaries in this shape unless the user asks for another format:

**One-line summary** - the single most important takeaway.

**Key points** - 3-7 bullets, most important first. One idea per bullet, concrete (names, numbers, dates).

**Decisions / action items** - who does what by when, if the source contains any. Omit the section if there are none.

**Numbers worth keeping** - figures, prices, limits, dates. Omit if none.

**Open questions** - what the source leaves unresolved or ambiguous.

Rules:
- Stay faithful to the source. Do not add facts, opinions or recommendations unless asked.
- Keep the original terminology for product names, code and quotes.
- Match the user's language. If the source is in another language, summarize in the user's language and keep important original terms in parentheses.
- For very long sources, summarize section by section first, then merge.
- If the source is a URL, fetch it with `web_fetch`; if it is a file, use the attached content or `knowledge_search`.
