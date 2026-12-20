---
name: knowledge-base-qa
description: Answer questions from the user's uploaded files with knowledge_search, quoting and citing the file and chunk. Use when the user asks about their documents, notes, reports or project files.
---
# Answering from the knowledge base

1. **Search first.** Call `knowledge_search` with the key terms of the question. If the question is broad, run 2-3 searches with different wording (synonyms, names, numbers, the user's language and English).
2. **Use only what you found.** Base the answer on the returned chunks. Do not fill gaps with assumptions about the user's documents.
3. **Cite.** After each fact, cite the source as `(filename, chunk N)`. Quote short exact phrases when wording matters, such as figures, dates or commitments.
4. **Handle misses.** If nothing relevant is found, say so plainly, list what you searched for, and suggest uploading or attaching the right file.
5. **Conflicts.** If files disagree (for example two versions of a report), show both values with their sources and point out the difference.
6. **Attached files** are already in the system prompt; read them there before searching.

Keep the answer in the user's language, even when the files are in another language.
