# API Reference: Databases

## Contents
- [Common endpoint pattern](#common-endpoint-pattern)
- [Database type prefixes](#database-type-prefixes)
- [Key parameters](#key-parameters)
- [Full endpoint count](#full-endpoint-count)

Dokploy supports 6 managed database types. The five below share one endpoint pattern; LibSQL (`libsql`) differs (no `search` / `changePassword`, port tool `saveExternalPorts`, default image `ghcr.io/tursodatabase/libsql-server:v0.24.32`).

## Common endpoint pattern

All database types share the same operations. Replace `{db}` with the database prefix:

| Method | Path | operationId | Description |
|--------|------|-------------|-------------|
| GET | `/{db}.one` | {db}.one | Get database service by ID |
| GET | `/{db}.search` | {db}.search | Search database services — free-text param is `q` (plus `name`, `appName`, `projectId`, `environmentId`, `limit`, `offset`; not for libsql) |
| POST | `/{db}.create` | {db}.create | Create a new database service |
| POST | `/{db}.update` | {db}.update | Update database configuration |
| POST | `/{db}.remove` | {db}.remove | Delete a database service |
| POST | `/{db}.move` | {db}.move | Move database to another environment |
| POST | `/{db}.deploy` | {db}.deploy | Deploy/redeploy the database container |
| POST | `/{db}.start` | {db}.start | Start a stopped database |
| POST | `/{db}.stop` | {db}.stop | Stop a running database |
| POST | `/{db}.reload` | {db}.reload | Reload the database container |
| POST | `/{db}.rebuild` | {db}.rebuild | Rebuild the database from scratch |
| POST | `/{db}.changeStatus` | {db}.changeStatus | Change the application status |
| POST | `/{db}.saveExternalPort` | {db}.saveExternalPort | Expose database on a host port |
| POST | `/{db}.saveEnvironment` | {db}.saveEnvironment | Set environment variables |

## Database type prefixes

| Prefix | Database | Default image |
|--------|----------|---------------|
| `postgres` | PostgreSQL | `postgres:18` |
| `mysql` | MySQL | `mysql:8` |
| `mariadb` | MariaDB | `mariadb:6` — not on Docker Hub, always pass `dockerImage` (e.g. `mariadb:11`) |
| `mongo` | MongoDB | `mongo:15` |
| `redis` | Redis | `redis:8` |

### Endpoint examples by type

```
GET  /postgres.one?postgresId=uuid
POST /mysql.create
POST /mariadb.deploy
POST /mongo.stop
POST /redis.saveExternalPort
```

## Key parameters

### create (all types)

```json
{
  "name": "string (required)",
  "environmentId": "string (required — resources live under a project environment)",
  "databasePassword": "string (REQUIRED for all types)",
  "dockerImage": "string (default: type-specific, e.g. postgres:18)",
  "description": "string",
  "serverId": "string (optional — target server)"
}
```

Type-specific create fields:

| Type | Extra fields |
|------|-------------|
| postgres | `databaseName` (REQUIRED), `databaseUser` (REQUIRED) |
| mysql | `databaseName` (REQUIRED), `databaseUser` (REQUIRED), `databaseRootPassword` (optional) |
| mariadb | `databaseName` (REQUIRED), `databaseUser` (REQUIRED), `databaseRootPassword` (optional) |
| mongo | `databaseUser` (REQUIRED) |
| redis | _(none — `databasePassword` only, required)_ |

### one (all types)

Uses the type-specific ID parameter:

| Type | ID parameter |
|------|-------------|
| postgres | `postgresId` |
| mysql | `mysqlId` |
| mariadb | `mariadbId` |
| mongo | `mongoId` |
| redis | `redisId` |

### update

```json
{
  "{type}Id": "string (required)",
  "name": "string",
  "dockerImage": "string",
  "description": "string",
  "memoryLimit": "number",
  "cpuLimit": "number",
  "command": "string",
  "env": "string"
}
```

### deploy / start / stop / reload / rebuild

```json
{
  "{type}Id": "string (required)"
}
```

### saveExternalPort

```json
{
  "{type}Id": "string (required)",
  "externalPort": "number | null (null to remove)"
}
```

### saveEnvironment

```json
{
  "{type}Id": "string (required)",
  "env": "string (KEY=VALUE format, newline-separated)"
}
```

### move

```json
{
  "{type}Id": "string (required)",
  "targetEnvironmentId": "string (required — target environment)"
}
```

## Full endpoint count

The table above lists the core operations only; every database operation is in [api-full-index-resources.md](api-full-index-resources.md).
