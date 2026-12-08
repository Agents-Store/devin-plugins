# Common endpoint recipes

Copy-paste recipes for the highest-traffic operations. Replace `${NB_URL}` with your host and `${TOKEN}` with the bearer token from the `auth` skill. All examples assume `Content-Type: application/json` for `POST` payloads.

```bash
H='Authorization: Bearer '"${TOKEN}"
J='Content-Type: application/json'
```

## 1. App lifecycle

```bash
# Health / metadata
curl -H "$H" "${NB_URL}/api/app:getInfo"

# Force restart (admin-level, useful after schema migration)
curl -X POST -H "$H" "${NB_URL}/api/app:restart"

# Clear server cache
curl -X POST -H "$H" "${NB_URL}/api/app:clearCache"
```

## 2. Plugin manager

```bash
# List all plugins
curl -H "$H" "${NB_URL}/api/pm:list"

# Enable / disable — the package name goes in the query (`filterByTk`), not in a body.
# Add `&awaitResponse=true` to wait until the operation finishes.
curl -X POST -H "$H" "${NB_URL}/api/pm:enable?filterByTk=@nocobase/plugin-api-keys"

curl -X POST -H "$H" "${NB_URL}/api/pm:disable?filterByTk=@nocobase/plugin-api-keys"
```

## 3. Collection schema

```bash
# Create a collection with two fields
curl -X POST -H "$H" -H "$J" -d '{
  "name": "posts",
  "title": "Posts",
  "fields": [
    { "type": "string", "name": "title", "uiSchema": { "title": "Title" } },
    { "type": "text",   "name": "body",  "uiSchema": { "title": "Body"  } }
  ]
}' "${NB_URL}/api/collections:create"

# List collections
curl -H "$H" "${NB_URL}/api/collections:list?pageSize=200"
```

## 4. Records — CRUD on a user-defined collection

```bash
# Create
curl -X POST -H "$H" -H "$J" \
     -d '{"title":"hello","body":"first post"}' \
     "${NB_URL}/api/posts:create"

# List with filter + relation eager-load
curl -H "$H" "${NB_URL}/api/posts:list?\
filter=%7B%22title%22%3A%7B%22%24includes%22%3A%22hello%22%7D%7D&\
appends=author&page=1&pageSize=20"

# Get one by primary key
curl -H "$H" "${NB_URL}/api/posts:get?filterByTk=42"

# Update
curl -X POST -H "$H" -H "$J" \
     -d '{"title":"hello, edited"}' \
     "${NB_URL}/api/posts:update?filterByTk=42"

# Delete
curl -X POST -H "$H" \
     "${NB_URL}/api/posts:destroy?filterByTk=42"
```

## 5. Relations

```bash
# Eager-load author and tags
curl -H "$H" "${NB_URL}/api/posts:list?appends=author&appends=tags"

# Add tags to post 42 (m2m) — the body is the bare array of target keys, no `values` wrapper
curl -X POST -H "$H" -H "$J" \
     -d '[1,2,3]' \
     "${NB_URL}/api/posts/42/tags:add"

# Replace tag set on post 42
curl -X POST -H "$H" -H "$J" \
     -d '[5,6]' \
     "${NB_URL}/api/posts/42/tags:set"
```

## 6. Workflows

```bash
# List
curl -H "$H" "${NB_URL}/api/workflows:list"

# Manually run a workflow — filterByTk is the integer workflow id; the whole body is the
# trigger context (here a collection-event trigger: `data` is the record), no extra envelope
curl -X POST -H "$H" -H "$J" \
     -d '{"data": {"id": 100, "status": "paid"}}' \
     "${NB_URL}/api/workflows:execute?filterByTk=12"

# Recent executions
curl -H "$H" "${NB_URL}/api/executions:list?pageSize=50&sort=-createdAt"

# Cancel a stuck execution
curl -X POST -H "$H" \
     "${NB_URL}/api/executions:cancel?filterByTk=12345"
```

## 7. ACL — roles and membership

```bash
# Roles
curl -H "$H" "${NB_URL}/api/roles:list"

# Attach a role to a user
curl -X POST -H "$H" -H "$J" \
     -d '["editor"]' \
     "${NB_URL}/api/users/7/roles:add"

# Make `member` the default role for new users (the previous default is unset).
# The bundled snapshot lists `roles:setDefaultRole`, but the server has no handler for it.
curl -X POST -H "$H" -H "$J" \
     -d '{"default":true}' \
     "${NB_URL}/api/roles:update?filterByTk=member"

# Change the default role of the signed-in user only
curl -X POST -H "$H" -H "$J" \
     -d '{"roleName":"member"}' \
     "${NB_URL}/api/users:setDefaultRole"
```

## 8. API keys

```bash
# Create a key (requires the API Keys plugin enabled). `role` is an object naming one of the
# caller's own roles; `expiresIn` is required: "1d", "30d", … or "never"
curl -X POST -H "$H" -H "$J" \
     -d '{"name":"agent-bot","role":{"name":"member"},"expiresIn":"30d"}' \
     "${NB_URL}/api/apiKeys:create"

# List
curl -H "$H" "${NB_URL}/api/apiKeys:list"

# Revoke
curl -X POST -H "$H" \
     "${NB_URL}/api/apiKeys:destroy?filterByTk=3"
```

## 9. UI schemas (low-level, used by ui-builder)

```bash
# Read a UI schema by uid
curl -H "$H" "${NB_URL}/api/uiSchemas:getJsonSchema/<uid>"

# Patch — the uid goes in the body as `x-uid`, not in the path
curl -X POST -H "$H" -H "$J" \
     -d '{"x-uid":"<uid>","x-component-props":{"title":"New title"}}' \
     "${NB_URL}/api/uiSchemas:patch"
```

For pages, blocks, popups, tabs, and linkage rules prefer the `flowSurfaces` resource — the `nocobase-ui-builder` skill has the full playbook.

## 10. Filter language quick reference

```jsonc
{
  "$and": [
    { "title":     { "$includes":  "hello" } },
    { "createdAt": { "$gte":       "2026-01-01" } },
    { "status":    { "$in":        ["draft","review"] } }
  ]
}
```

URL-encode and pass as `?filter=…`. Operators: `$eq`, `$ne`, `$gt`, `$gte`, `$lt`, `$lte`, `$in`, `$notIn`, `$includes`, `$notIncludes`, `$startsWith`, `$endsWith`, `$null`, `$notNull`, `$between`, `$and`, `$or`. Full grammar lives in `nocobase-data-modeling`.

## 11. Calling the API from n8n or another service

An automation tool reaches the same endpoints with a bearer token. In an **n8n HTTP Request node** keep the token in a credential (Generic Credential Type → Header Auth, name `Authorization`, value `Bearer <API key>`) and fix the base URL in the node. n8n 2.x blocks `$env` in expressions and Code nodes by default, so do not build the URL or token from `{{ $env.… }}`.

| Operation | Method and URL | Body |
|-----------|----------------|------|
| List with a filter | `GET ${NB_URL}/api/orders:list` with query `filter={"status":{"$eq":"pending"}}` and `pageSize=50` | — |
| Create | `POST ${NB_URL}/api/orders:create` | `{ "title": "New Order", "status": "pending" }` |
| Update | `POST ${NB_URL}/api/orders:update?filterByTk=1` | `{ "status": "completed" }` |

The same calls with `curl` (`-G` and `--data-urlencode` do the URL-encoding of the JSON filter):

```bash
curl -G -H "$H" "${NB_URL}/api/orders:list" \
     --data-urlencode 'filter={"status":{"$eq":"pending"}}' \
     --data-urlencode 'pageSize=50'

curl -X POST -H "$H" -H "$J" \
     -d '{"title":"New Order","status":"pending"}' \
     "${NB_URL}/api/orders:create"

curl -X POST -H "$H" -H "$J" \
     -d '{"status":"completed"}' \
     "${NB_URL}/api/orders:update?filterByTk=1"
```

- `:list` answers `{ "data": [...], "meta": { "count", "page", "pageSize", "totalPage" } }` — page through with `page` until `totalPage`
- The update body holds only the fields to change; `filterByTk` is the primary key of the record
- The token needs a role that may use those actions on that collection (a `403` is ACL, see `nocobase-acl-manage`)
