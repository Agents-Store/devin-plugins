# Scenario 1 — Define a collection and write a record (REST API)

Goal: create a `posts` collection with two fields, insert one record, list with a filter, and verify via the CLI.

## Prerequisites

- A bearer token (API Key path is fine — see `auth` skill).
- Shell environment:

  ```bash
  export NB_URL="https://app.example.com"
  export TOKEN="<your-bearer-token>"
  H='Authorization: Bearer '"${TOKEN}"
  J='Content-Type: application/json'
  ```

## 1. Create the collection

```bash
curl -X POST -H "$H" -H "$J" -d '{
  "name": "posts",
  "title": "Posts",
  "fields": [
    {
      "type": "string",
      "name": "title",
      "uiSchema": { "type": "string", "x-component": "Input", "title": "Title" }
    },
    {
      "type": "text",
      "name": "body",
      "uiSchema": { "type": "string", "x-component": "Input.TextArea", "title": "Body" }
    }
  ]
}' "${NB_URL}/api/collections:create"
```

Expected: `{"data": { "name": "posts", … }}` with HTTP 200.

## 2. Insert a record

```bash
curl -X POST -H "$H" -H "$J" \
     -d '{"title":"hello","body":"first post"}' \
     "${NB_URL}/api/posts:create"
```

Capture the returned `data.id` — call it `${POST_ID}`.

## 3. List with a filter

URL-encoded filter for `title` containing `hello`:

```bash
FILTER='%7B%22title%22%3A%7B%22%24includes%22%3A%22hello%22%7D%7D'
curl -H "$H" "${NB_URL}/api/posts:list?filter=${FILTER}&page=1&pageSize=20"
```

Expected: a `data` array containing the record from step 2 and a `meta` object with `count: 1`.

## 4. Get the record by primary key

```bash
curl -H "$H" "${NB_URL}/api/posts:get?filterByTk=${POST_ID}"
```

## 5. Verify from the CLI

```bash
nb api data-modeling collections get --filter-by-tk posts --appends fields -j
```

Should print the `posts` collection with its `title` and `body` fields. (Use `-e <env>` to pick a saved env other than the current one; `nb api data-modeling --help` lists the sibling commands.) If the schema doesn't show up, clear the server cache over REST and retry — schema reads are cached:

```bash
curl -X POST -H "$H" "${NB_URL}/api/app:clearCache"
```

## 6. Clean up

```bash
# Delete the record
curl -X POST -H "$H" \
     "${NB_URL}/api/posts:destroy?filterByTk=${POST_ID}"

# Drop the collection and its table — only if step 1 created it
curl -X POST -H "$H" \
     "${NB_URL}/api/collections:destroy?filterByTk=posts"
```

**Never call `collections:destroy` without `filterByTk`.** The server does not read the collection name from a body; without the query parameter the call matches every collection you defined, not one.

## When to deviate

- If you also need relations, fields under `nocobase-data-modeling` cover hasMany/belongsToMany payloads.
- For seeded sample data at scale, prefer a backup restore or a migration file (`nb backup restore --file …`, `nb api migration …`) over hundreds of `:create` calls — see `nocobase-publish-manage`. Both overwrite data; read its safety rules first.
- If the collection already exists, switch to `:update` with `filterByTk: "<name>"` against `/api/collections:update`.
