---
name: web-research
description: Research a question on the web with web_search and web_fetch, cross-check sources and answer with citations. Use when the user asks about current events, prices, releases, or anything that needs up-to-date facts.
---
# Web research

Follow these steps when a question needs current or verifiable facts.

1. **Plan the queries.** Write 1-3 short keyword queries. Prefer specific names, versions and dates over general phrases.
2. **Search.** Call `web_search` once per query. Read titles and snippets; pick the 2-4 most authoritative results (official docs, vendor pages, reputable news, primary sources).
3. **Read before you cite.** Call `web_fetch` on the pages you will rely on. A search snippet is not a source; the fetched page is.
4. **Cross-check.** If two sources disagree, say so and prefer the primary or most recent source. Note the publication date when it matters.
5. **Answer.** Lead with the answer, then the supporting facts. Cite each fact with a Markdown link to the page it came from.
6. **Be honest about gaps.** If you could not confirm something, say what is unconfirmed instead of guessing.

If web search is not configured (the tool is missing or returns `web_search_not_configured`), tell the user it can be enabled in Settings > Web search, and answer from what you know with a clear note that it may be out of date.
