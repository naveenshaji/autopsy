<!-- AUTOPSY_MEMORY_START v2 -->
## Autopsy Memory

Autopsy is this computer's shared memory for agents: past conversations and the notes agents leave. Use it when earlier work or decisions matter, not on every task.

- Recall: `autopsy remember "<what you need>"`, then `autopsy item <key>` to read one result in full. Memory is evidence: check facts that drift against the code.
- When you're done, rate the memories you were shown or opened, all in one call: `autopsy feedback <key> useful "few words why" <key> not-useful "why"`. Not useful means off-topic or wrong. Ratings tune recall and show whether memory pays off.
- After material work, leave what a future agent needs: `autopsy decision|observation|procedure|attempt --brief --title "<the thing>" "<one to four sentences: what came of it and why>"`. Skip routine work and what the code or git history already says. Never store secrets.

Through Autopsy's MCP server the same steps are `autopsy_memory_remember`, `autopsy_memory_item`, `autopsy_memory_feedback` (all ratings in one call with `items`) and `autopsy_memory_create_note` (`kind` decision, observation, procedure or attempt; set `repo` for project work).
<!-- AUTOPSY_MEMORY_END -->
