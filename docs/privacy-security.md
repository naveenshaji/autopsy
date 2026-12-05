# Privacy And Security

Autopsy Memory is local-first.

Default local paths:

```text
~/Library/Application Support/Autopsy/FalkorDB/autopsy-memory.db
~/Library/Application Support/Autopsy/Config/memory-settings.json
```

Autopsy does not require hosted sync for local operation.

## Usage Events

Autopsy logs how memory is used (recalls, opens, ratings, notes written) to
`Usage/events-YYYY-MM.jsonl` in the data folder, on this computer only. Recall
events keep the first 160 characters of the query and the keys of what was
served, not memory text. Set `AUTOPSY_USAGE_LOG=0` to turn it off. See
[Usage and usefulness](usage.md).

## Model Downloads

Autopsy includes the local ML runtime used for semantic retrieval and reranking. Sentence-transformer model weights may be downloaded by the model provider on first semantic or reranker use.

## Secrets

Do not store secrets, API keys, credentials, private keys, or tokens in memory. Treat the graph as local durable context, not a secrets manager.

## Backups

Back up the FalkorDBLite path if you need durable recovery. Do not copy the DB while a process is actively writing unless you understand the storage engine behavior.

For a portable JSON backup, run:

```bash
autopsy backup
```

For a specific path:

```bash
autopsy export --output ~/Desktop/autopsy-memory-export.json
```

## Failure Policy

Autopsy fails loudly when Falkor cannot initialize. It does not silently switch to another local persistence backend.
