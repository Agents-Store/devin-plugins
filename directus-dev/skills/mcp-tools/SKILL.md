---
name: mcp-tools
description: All Directus MCP tools reference — action patterns, parameters, query system. This skill should be used when the user asks about "Directus MCP tools", "which Directus tools are available", "how to use Directus MCP", "Directus tool parameters", or needs to know which MCP operations are available for Directus and how to use them correctly.
---

# Directus MCP Tool Patterns

Reference for all 12 available MCP tools, their parameters, and usage patterns. The Directus MCP server is built in and needs Directus v11.12 or later (tested up to v12.7.0). It is disabled until an administrator enables it in Settings → AI → Model Context Protocol, and every call runs with the permissions of the connected user. `collections`, `fields`, `relations`, `flows` and `operations` are administrator tools: a user without admin access does not see them, and calling one answers `403 You must be an admin to access this tool`. Policy permissions on the system collections do not change that.

## Connection Modes

Directus offers two tool modes on the same endpoint:

| URL | The client sees | Use it when |
|-----|-----------------|-------------|
| `${DIRECTUS_URL}/mcp` (default) | The 12 tools below, each with its own description and approval setting | The client searches or loads tools on demand (Claude Code enables MCP tool search by default), or you want per-tool approval rules |
| `${DIRECTUS_URL}/mcp?tool_mode=registry` | Three root tools: `search`, `execute`, `schema` | The client sends every tool definition to the model up front, has no tool search, or hits a tool-count limit |

Prefer the default mode when the client already does tool search. Registry mode would duplicate that step.

Registry mode works in three steps:

1. `search` with a query to find the relevant tools
2. `search` with the chosen tool names to load their instructions and input types
3. `execute` with the tool name and its input (take the parameter names from step 2, not from memory)

`schema` stays a direct tool, because the data model is needed before almost any other call. Trade-offs: extra `search` calls add latency, and the client shows nearly everything as `execute`, so approval rules and allow lists cannot tell `items` from `files` or `collections`. Do not auto-approve `execute`: it runs reads and writes. Authentication, Directus permissions and the **Allow Deletes** setting behave the same in both modes.

Connect with OAuth where the client supports it (Claude Code, Claude Desktop, claude.ai, VS Code, Cursor, Raycast and ChatGPT do): no token in the URL or headers, and the user approves access in the browser. The server side needs `MCP_OAUTH_ENABLED=true`, a registration method (`MCP_OAUTH_CIMD_ENABLED=true`, preferred, or `MCP_OAUTH_DCR_ENABLED=true`) and `PUBLIC_URL`, then the matching toggles in the MCP settings. When the client cannot do OAuth, use a static token of a dedicated user, sent as `Authorization: Bearer <token>`. A client that only accepts a URL can pass it as `?access_token=<token>`, combined with the mode as `/mcp?tool_mode=registry&access_token=<token>`. A token in a URL ends up in logs, so prefer the header.

## Critical: The Action Pattern

The Directus data tools use a **unified action-based CRUD pattern**. Instead of separate tools per operation, `items`, `files`, `folders`, `collections`, `fields`, `relations`, `flows` and `operations` each take an `action` parameter:

```
action: "create" | "read" | "update" | "delete"
```

Always include the `action` parameter for these tools (`files` has `import` instead of `create`). `system-prompt`, `schema`, `assets` and `trigger-flow` take **no** `action`; `schema`, `assets` and `trigger-flow` reject it as an unrecognized key. This is different from platforms with separate `list_*`, `create_*`, `get_*` tools.

## Getting Started

Always begin a session with these two calls:

1. Call `system-prompt` (no parameters) — returns the AI usage guidance the project administrator configured, or the generic Directus Assistant prompt when none is set. Read it for instance rules. An administrator can switch the tool off, then it is not listed
2. Call `schema` (no parameters) — discovers all collections (discovery mode)

## Tool Reference

| Tool | Actions | Purpose |
|------|---------|---------|
| `system-prompt` | — | AI usage guidance (administrator-configured or the built-in default). Call first. |
| `schema` | — | Explore data model — collections, fields, relations |
| `collections` | create, read, update, delete | Manage collections (tables). Admin only |
| `fields` | create, read, update, delete | Manage fields (columns). Admin only |
| `relations` | create, read, update, delete | Define relationships between collections. Admin only |
| `items` | create, read, update, delete | CRUD data within collections |
| `files` | read, update, delete, import | File metadata and URL imports |
| `assets` | — | Retrieve base64 content of an image or audio file by ID |
| `folders` | create, read, update, delete | Virtual folders for files **and** for flows (`type: "files"` default, or `"flows"`) |
| `flows` | create, read, update, delete | Automation flow definitions (`folder` places a flow in a flow folder). Admin only |
| `operations` | create, read, update, delete | Operations within flows. Admin only |
| `trigger-flow` | — | Run an active flow with a `manual` trigger |

## Schema Discovery

### Discovery Mode (list all collections)

```text
Tool: schema
Input: {}
```

Returns: `collections` (names), `collection_folders` (UI grouping), `notes` (descriptions).

### Detailed Mode (specific collections)

```text
Tool: schema
Input: { "keys": ["posts", "categories"] }
```

Returns: field definitions (type, validation, defaults) and relationship mappings.

## Items Tool — The Workhorse

### Read with Query

```text
Tool: items
Input: {
  "action": "read",
  "collection": "posts",
  "query": {
    "fields": ["id", "title", "status", "author.name"],
    "filter": { "status": { "_eq": "published" } },
    "sort": ["-date_created"],
    "limit": 25
  }
}
```

### Create Items

Pass `data` as an array, also for a single item. The exception is a singleton collection: its `data` is one object (an array answers `INVALID_PAYLOAD`).

```text
Tool: items
Input: {
  "action": "create",
  "collection": "posts",
  "data": [{
    "title": "New Post",
    "status": "draft",
    "content": "Post content here"
  }]
}
```

### Update Items

```text
Tool: items
Input: {
  "action": "update",
  "collection": "posts",
  "keys": ["uuid-1"],
  "data": { "status": "published" }
}
```

Always send `keys` (or a `query` with a `filter`). An `update` with neither is not rejected: it changes every item the user may update, up to `QUERY_LIMIT_DEFAULT` (100 by default).

### Delete Items

```text
Tool: items
Input: {
  "action": "delete",
  "collection": "posts",
  "keys": ["uuid-1", "uuid-2"]
}
```

`delete` takes `keys` only. It fails with `Delete actions are disabled` unless **Allow Deletes** is on.

## Collections Tool

### Create Collection

```text
Tool: collections
Input: {
  "action": "create",
  "data": [{
    "collection": "articles",
    "schema": {},
    "meta": {
      "icon": "article",
      "note": "Blog articles",
      "color": "#2196F3"
    },
    "fields": [
      { "field": "id", "type": "uuid", "meta": { "special": ["uuid"], "hidden": true, "readonly": true }, "schema": { "is_primary_key": true } }
    ]
  }]
}
```

Use `"schema": {}` for real tables, `"schema": null` for folder-only collections. Without a primary key in `fields`, the new collection gets an auto-increment **integer** `id`. A many-to-one field must have the same type as the key it points to, so pass the `uuid` key as above when your relation fields are `uuid`.

## Fields Tool

### Create Fields

Pass `data` as an array of field objects.

```text
Tool: fields
Input: {
  "action": "create",
  "collection": "articles",
  "data": [{
    "field": "title",
    "type": "string",
    "meta": { "interface": "input", "note": "Article title" },
    "schema": { "is_nullable": false }
  }]
}
```

### Field Types

`string` (max 255), `text` (unlimited), `uuid`, `hash`, `integer`, `bigInteger`, `float`, `decimal`, `timestamp`, `dateTime` (camelCase, the interface is `datetime`), `date`, `time`, `boolean`, `json`, `csv`, `alias` (virtual/relational).

## Relations Tool

### Create M2O Relation

```text
Tool: relations
Input: {
  "action": "create",
  "collection": "posts",
  "field": "author",
  "data": {
    "collection": "posts",
    "field": "author",
    "related_collection": "authors",
    "schema": { "on_delete": "SET NULL" },
    "meta": {}
  }
}
```

## Flows and Operations

`flows` and `operations` have no `keys`, and their `read` takes no `key`: select records with `query.filter` (`{ "id": { "_eq": "flow-uuid" } }`). `update` and `delete` take `key`, the record UUID (not the operation's `key` name). `trigger-flow` runs only active flows whose trigger is `manual`; a webhook flow answers `403` there.

## Query System

Shared across `items`, `files`, `folders`, `flows`, `operations`:

| Parameter | Type | Description |
|-----------|------|-------------|
| `fields` | string[] | Field selection. Supports dot notation: `["title", "author.name"]`, wildcard: `["*"]` |
| `filter` | object | Filter operators (see below) |
| `sort` | string[] | Sort fields. Prefix `-` for descending: `["-date_created"]` |
| `limit` | number | Max results |
| `offset` | number | Skip N results |
| `page` | number | Page number (with limit) |
| `search` | string | Full-text search |
| `deep` | object | Nested relation filtering/sorting/limiting |
| `aggregate` | object | Aggregation: `{ count: ["*"], sum: ["price"], avg: ["rating"] }` |
| `groupBy` | string[] | Group results |
| `version` | string | Read a content version of a versioned collection: `"draft"`, `"published"` or a custom version key (`"main"` still works as an alias for `"published"`) |
| `versionRaw` | boolean | With `version`, return the raw relational delta of the version instead of the merged item. Single-item reads only |

### Reading Content Versions

For collections with `versioning: true`, read the pending draft of an item instead of the published item:

```text
Tool: items
Input: {
  "action": "read",
  "collection": "posts",
  "query": {
    "fields": ["id", "title", "status"],
    "filter": { "id": { "_eq": "uuid-1" } },
    "version": "draft"
  }
}
```

Versioned items carry a `$meta` field with the version id. Relational data of a version must be requested with explicit field expansion (`"tags.*"`). A version that does not exist never falls back to the published item: the MCP `items` read returns an empty list, a REST single-item read answers `403 FORBIDDEN`. That includes `"draft"` for an item with no saved draft. Publishing a version (promote) is a REST call, see `api-reference`.

### Filter Operators

| Operator | Meaning | Example |
|----------|---------|---------|
| `_eq` | Equals | `{ "status": { "_eq": "active" } }` |
| `_neq` | Not equals | `{ "status": { "_neq": "draft" } }` |
| `_in` | In array | `{ "status": { "_in": ["active", "published"] } }` |
| `_nin` | Not in array | `{ "role": { "_nin": ["admin"] } }` |
| `_null` | Is null | `{ "deleted_at": { "_null": true } }` |
| `_nnull` | Is not null | `{ "author": { "_nnull": true } }` |
| `_gt` / `_gte` | Greater than | `{ "price": { "_gt": 100 } }` |
| `_lt` / `_lte` | Less than | `{ "price": { "_lt": 50 } }` |
| `_between` | Between | `{ "price": { "_between": [10, 100] } }` |
| `_contains` | Contains (case-sensitive) | `{ "title": { "_contains": "Guide" } }` |
| `_icontains` | Contains (case-insensitive) | `{ "title": { "_icontains": "guide" } }` |
| `_starts_with` | Starts with | `{ "name": { "_starts_with": "A" } }` |
| `_ends_with` | Ends with | `{ "email": { "_ends_with": ".com" } }` |
| `_empty` / `_nempty` | Empty / not empty | `{ "tags": { "_empty": false } }` |
| `_some` / `_none` | O2M: some/none match | `{ "comments": { "_some": { "status": { "_eq": "approved" } } } }` |

### Logical Operators

```json
{
  "_and": [
    { "status": { "_eq": "published" } },
    { "date": { "_gte": "2024-01-01" } }
  ]
}
```

```json
{
  "_or": [
    { "role": { "_eq": "admin" } },
    { "role": { "_eq": "editor" } }
  ]
}
```

### Deep Queries

Filter/sort/limit nested relations:

```json
{
  "fields": ["title", "comments.text", "comments.author.name"],
  "deep": {
    "comments": {
      "_filter": { "status": { "_eq": "approved" } },
      "_sort": ["-date_created"],
      "_limit": 5
    }
  }
}
```

## Best Practices

- Always call `schema` before write operations to understand field requirements
- Use `fields` parameter to reduce response size — avoid fetching `["*"]` on large collections
- Filter server-side rather than fetching everything
- Paginate large datasets with `limit` and `offset`
- Process batch creates in groups of 10-25 items
- Check results after write operations
- Use `search` for full-text queries, `filter` for precise matching

## Error Reference

| Error | Meaning | Fix |
|-------|---------|-----|
| `Invalid discriminator value ... at "action"` | Missing or unknown `action` | Add `"action": "read"` (or create/update/delete) |
| `expected string, received undefined at "collection"` | Missing collection name | Add `"collection": "your_collection"` |
| `Invalid data payload, object exptected` (server spelling) | Array sent to a singleton | Send `data` as one object |
| `Item in update misses primary key` | `data` array sent together with `keys` | With `keys` send one object; an array is a batch update and every entry needs its `id` |
| `Unrecognized key: "..."` | A parameter this action does not take (`key` on a flow read, `query` on an item delete) | Remove it |
| `Cannot provide a core collection` | `items` called on a `directus_*` collection | Use the dedicated tool or REST |
| `Delete actions are disabled` | Allow Deletes is off | Enable it in the MCP settings if deletes are wanted |
| 403 Forbidden | Missing permission, **or** the item or collection does not exist | Verify the name with `schema`, then the policies of the MCP user (`troubleshoot` skill) |
| 403 `COLLECTION_INACTIVE` | The collection status is Inactive (Directus 12.4+) | Set it back to Active in the collection settings |
| 400 `FAILED_VALIDATION` / `RECORD_NOT_UNIQUE` | Required field missing, wrong value or duplicate | Read schema first, check field types |
