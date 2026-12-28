# KnowledgeFS integration (Dify 1.18.0 to 1.21.0, removed in 1.21.1)

Community Edition 1.21.1 no longer bundles the unsupported KnowledgeFS server, its dedicated parser or its six workers, and the `knowledge-fs`, `knowledge-fs-celery` and `knowledge-fs-unstructured` Compose profiles are gone. Do not enable it on a new install. Standard Knowledge Bases, vector stores and the regular `unstructured` service stay as they were.

Source: https://github.com/langgenius/dify/releases/tag/1.21.1 (section "Breaking Changes").

## What an install of 1.18.0 to 1.21.0 may be running

| Profile | Services |
|---------|----------|
| `knowledge-fs` | `knowledge_fs`, `worker_knowledge_fs_upgrade` |
| `knowledge-fs-unstructured` | `knowledge_fs_unstructured` (data in `volumes/knowledge-fs-unstructured`) |
| `knowledge-fs-celery` | five `knowledge_fs_*_worker` services |

Its settings are in `envs/core-services/knowledge-fs*.env`, and its engine uses a database of its own.

## Updating such an install to 1.21.1 or newer

1. Back up the KnowledgeFS database and env files. The `update-workflow` backup archives `volumes/` only, so a database outside it needs its own dump.
2. Stop the old stack with the profiles still in `COMPOSE_PROFILES`, so that Compose removes their containers.
3. Then remove the three profiles from `COMPOSE_PROFILES` and drop `knowledge-fs-unstructured-sandbox.compose.yaml` from custom Compose commands.
4. Remove `knowledge_fs_lifecycle` from custom `CELERY_QUEUES` or `CELERY_WORKER_QUEUES` lists.
5. Plan the move of what was stored there separately: the upgrade leaves the data in place and migrates none of it.
