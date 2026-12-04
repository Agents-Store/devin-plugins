# Schema API — Detailed Reference

## Collections

| Method | Path | Description |
|--------|------|-------------|
| GET | `/collections` | List all collections |
| POST | `/collections` | Create collection |
| GET | `/collections/{collection}` | Get collection info |
| PATCH | `/collections/{collection}` | Update collection |
| DELETE | `/collections/{collection}` | Delete collection |

### Create Collection

```bash
curl -X POST "${DIRECTUS_URL}/collections" \
  -H "Authorization: Bearer ${DIRECTUS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "collection": "articles",
    "schema": {},
    "meta": {
      "icon": "article",
      "note": "Blog articles",
      "singleton": false
    },
    "fields": [
      {
        "field": "title",
        "type": "string",
        "meta": { "interface": "input" },
        "schema": { "is_nullable": false }
      },
      {
        "field": "content",
        "type": "text",
        "meta": { "interface": "input-rich-text-md" }
      }
    ]
  }'
```

## Fields

| Method | Path | Description |
|--------|------|-------------|
| GET | `/fields` | List all fields (all collections) |
| GET | `/fields/{collection}` | List fields for collection |
| POST | `/fields/{collection}` | Create field |
| GET | `/fields/{collection}/{field}` | Get field info |
| PATCH | `/fields/{collection}/{field}` | Update field |
| DELETE | `/fields/{collection}/{field}` | Delete field |

### Create Field

```bash
curl -X POST "${DIRECTUS_URL}/fields/articles" \
  -H "Authorization: Bearer ${DIRECTUS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "field": "published_date",
    "type": "dateTime",
    "meta": {
      "interface": "datetime",
      "display": "datetime",
      "width": "half"
    },
    "schema": {
      "is_nullable": true
    }
  }'
```

## Relations

| Method | Path | Description |
|--------|------|-------------|
| GET | `/relations` | List all relations |
| POST | `/relations` | Create relation |
| GET | `/relations/{collection}/{field}` | Get relation |
| PATCH | `/relations/{collection}/{field}` | Update relation |
| DELETE | `/relations/{collection}/{field}` | Delete relation |

### Create M2O Relation

```bash
curl -X POST "${DIRECTUS_URL}/relations" \
  -H "Authorization: Bearer ${DIRECTUS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "collection": "articles",
    "field": "author",
    "related_collection": "authors",
    "schema": { "on_delete": "SET NULL" },
    "meta": { "one_field": "articles" }
  }'
```

## Schema Migration

### Snapshot (Export)

```bash
# Get current schema as JSON (keep the object inside "data")
curl -s "${DIRECTUS_URL}/schema/snapshot" \
  -H "Authorization: Bearer ${DIRECTUS_TOKEN}" | jq .data > snapshot.json
```

### Diff (Compare)

```bash
# Compare snapshot against current state
curl -s -X POST "${DIRECTUS_URL}/schema/diff" \
  -H "Authorization: Bearer ${DIRECTUS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d @snapshot.json | jq .data > diff.json
```

`204` with an empty body means no changes. The default mode removes what the snapshot lacks; `?mode=merge` only adds and changes.

### Apply (Migrate)

```bash
# Apply diff to update schema
curl -s -X POST "${DIRECTUS_URL}/schema/apply" \
  -H "Authorization: Bearer ${DIRECTUS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d @diff.json
```

### CI/CD Migration Workflow

```bash
#!/bin/bash
set -euo pipefail
# Export from staging (the diff endpoint wants the snapshot without the "data" wrapper)
curl -sSf "${STAGING_URL}/schema/snapshot" \
  -H "Authorization: Bearer ${STAGING_TOKEN}" | jq '.data' > snapshot.json

# Generate diff against production: 204 means no changes
STATUS=$(curl -sS -o diff.json -w '%{http_code}' -X POST "${PROD_URL}/schema/diff" \
  -H "Authorization: Bearer ${PROD_TOKEN}" \
  -H "Content-Type: application/json" \
  -d @snapshot.json)

case "$STATUS" in
  204) echo "No schema changes to apply." ;;
  200)
    echo "Applying schema changes..."
    jq '.data' diff.json | curl -sSf -X POST "${PROD_URL}/schema/apply" \
      -H "Authorization: Bearer ${PROD_TOKEN}" \
      -H "Content-Type: application/json" \
      -d @-
    echo "Schema migration complete." ;;
  *) echo "Schema diff failed with HTTP $STATUS" >&2; cat diff.json >&2; exit 1 ;;
esac
```

## Extensions

| Method | Path | Description |
|--------|------|-------------|
| GET | `/extensions` | List installed extensions |
| PATCH | `/extensions/{id}` | Enable/disable an extension (`id` is the UUID from the list) |
