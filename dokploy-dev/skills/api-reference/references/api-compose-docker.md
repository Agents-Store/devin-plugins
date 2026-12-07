# API Reference: Compose, Docker, Mounts, Registry

## Contents
- [Compose (28 endpoints)](#compose-28-endpoints)
- [Docker (7 endpoints)](#docker-7-endpoints)
- [Mounts (6 endpoints)](#mounts-6-endpoints)
- [Registry (7 endpoints)](#registry-7-endpoints)

## Compose (28 endpoints)

Compose services deploy multi-container apps from docker-compose.yml files.

### Read operations

| Method | Path | operationId | Description |
|--------|------|-------------|-------------|
| GET | `/compose.one` | compose.one | Get a compose service by ID |
| GET | `/compose.search` | compose.search | Search compose services — free-text param is `q` (plus `name`, `appName`, `projectId`, `environmentId`, `limit`, `offset`) |
| GET | `/compose.templates` | compose.templates | List available compose templates |
| GET | `/compose.getTags` | compose.getTags | Get available template tags |
| GET | `/compose.loadServices` | compose.loadServices | Parse and list services from a compose file |
| GET | `/compose.loadMountsByService` | compose.loadMountsByService | List mounts for a specific compose service |
| GET | `/compose.getConvertedCompose` | compose.getConvertedCompose | Get the resolved/converted compose YAML |
| GET | `/compose.getDefaultCommand` | compose.getDefaultCommand | Get the default docker compose command |
| GET | `/compose.fetchSourceType` | compose.fetchSourceType | Detect the source type (git, raw, etc.) |

### Create & delete

| Method | Path | operationId | Description |
|--------|------|-------------|-------------|
| POST | `/compose.create` | compose.create | Create a new compose service. `environmentId`, `name` required; optional `sourceType` (`git` \| `github` \| `gitlab` \| `bitbucket` \| `gitea` \| `raw`), `composeType`, `composeFile`, `serverId` |
| POST | `/compose.delete` | compose.delete | Delete a compose service |
| POST | `/compose.import` | compose.import | Import a compose file from raw YAML |

### Lifecycle

| Method | Path | operationId | Description |
|--------|------|-------------|-------------|
| POST | `/compose.deploy` | compose.deploy | Deploy the compose stack. Optional `title`, `description`, `freshVolumes` (v0.30.5+: runs `docker compose down --volumes` first — deletes the stack's volumes; `docker-compose` type only) |
| POST | `/compose.redeploy` | compose.redeploy | Force redeploy from scratch. Same optional `freshVolumes` |
| POST | `/compose.start` | compose.start | Start all compose containers |
| POST | `/compose.stop` | compose.stop | Stop all compose containers |
| POST | `/compose.cancelDeployment` | compose.cancelDeployment | Cancel an in-progress deployment |
| POST | `/compose.killBuild` | compose.killBuild | Kill a running build |
| POST | `/compose.cleanQueues` | compose.cleanQueues | Clear the deployment queue |
| POST | `/compose.clearDeployments` | compose.clearDeployments | Remove all deployment history |
| POST | `/compose.isolatedDeployment` | compose.isolatedDeployment | **DEPRECATED (v0.30.0)** — clones the source and returns the compose file (`composeId`, optional `suffix`; default suffix = the compose `appName`) — rewritten with that suffix only when the stack's `isolatedDeployment` flag is already on, otherwise returned unmodified; the mode itself is `compose.update { isolatedDeployment }` (still in Compose advanced settings). Replaced by per-service networks: `compose.update { serviceNetworks: [{ serviceName, networkIds, detachDokployNetwork }] }` and the `network.*` endpoints (see `api-full-index-resources.md`) |

### Update & configuration

| Method | Path | operationId | Description |
|--------|------|-------------|-------------|
| POST | `/compose.update` | compose.update | Update compose configuration |
| POST | `/compose.move` | compose.move | Move to a different project |
| POST | `/compose.randomizeCompose` | compose.randomizeCompose | Randomize ports/names to avoid conflicts |

### Templates

| Method | Path | operationId | Description |
|--------|------|-------------|-------------|
| POST | `/compose.deployTemplate` | compose.deployTemplate | Deploy from a predefined template |
| POST | `/compose.processTemplate` | compose.processTemplate | Process template variables |

### Git provider

| Method | Path | operationId | Description |
|--------|------|-------------|-------------|
| POST | `/compose.disconnectGitProvider` | compose.disconnectGitProvider | Disconnect git source |
| POST | `/compose.refreshToken` | compose.refreshToken | Refresh git provider OAuth token |

### Key parameters

**compose.create**
```json
{
  "name": "string (required)",
  "environmentId": "string (required)",
  "description": "string",
  "composeFile": "string (raw docker-compose.yml content)",
  "serverId": "string"
}
```

**compose.deploy / compose.redeploy**
```json
{
  "composeId": "string (required)"
}
```

**compose.import**
```json
{
  "composeId": "string (required — existing compose service to import into)",
  "base64": "string (required — encoded template)"
}
```

**compose.deployTemplate**
```json
{
  "environmentId": "string (required)",
  "id": "string (required — template id)",
  "serverId": "string (optional)"
}
```

---

## Docker (7 endpoints)

Direct Docker container inspection and management.

| Method | Path | operationId | Description |
|--------|------|-------------|-------------|
| GET | `/docker.getConfig` | docker.getConfig | Inspect one container's config (`containerId`; `Env` is `[REDACTED]` through MCP by default) |
| GET | `/docker.getContainers` | docker.getContainers | List all containers on the host |
| GET | `/docker.getContainersByAppLabel` | docker.getContainersByAppLabel | Find containers by Dokploy app label |
| GET | `/docker.getContainersByAppNameMatch` | docker.getContainersByAppNameMatch | Find containers matching an app name |
| GET | `/docker.getServiceContainersByAppName` | docker.getServiceContainersByAppName | Get service containers for a specific app |
| GET | `/docker.getStackContainersByAppName` | docker.getStackContainersByAppName | Get all stack containers for an app |
| POST | `/docker.restartContainer` | docker.restartContainer | Restart a specific container |

### Key parameters

**docker.getContainersByAppNameMatch**
- Query: `appName` (required)

v0.30.0 added host diagnostics (`docker.getServerHealth`, `docker.getEvents`), container file access (`docker.listContainerFiles` / `readContainerFile` / `writeContainerFile` / `deleteContainerFile`), and the `dockerVolume.*`, `dockerImage.*`, `dockerDiskUsage.*` and `network.*` routers — documented in `ai-and-debugging.md` and listed per operation in `api-full-index-resources.md`.

**docker.restartContainer**
```json
{
  "containerId": "string (required)",
  "serverId": "string (optional)"
}
```

---

## Mounts (6 endpoints)

Volume and bind mounts for applications and compose services.

| Method | Path | operationId | Description |
|--------|------|-------------|-------------|
| GET | `/mounts.allNamedByApplicationId` | mounts.allNamedByApplicationId | List named volumes for an application |
| GET | `/mounts.listByServiceId` | mounts.listByServiceId | List mounts for a compose service |
| GET | `/mounts.one` | mounts.one | Get a single mount by ID |
| POST | `/mounts.create` | mounts.create | Create a new mount |
| POST | `/mounts.remove` | mounts.remove | Remove a mount |
| POST | `/mounts.update` | mounts.update | Update mount configuration |

### Key parameters

**mounts.create**
```json
{
  "mountPath": "string (required — path inside container)",
  "hostPath": "string (for bind mounts)",
  "volumeName": "string (for named volumes)",
  "type": "bind | volume | file",
  "content": "string (for file mounts — file content)",
  "filePath": "string (for file mounts)",
  "serviceId": "string (required — id of the application, compose stack or database)",
  "serviceType": "application | compose | postgres | mysql | mariadb | mongo | redis | libsql"
}
```

On 0.31.1+, members cannot bind-mount sensitive host paths (`/`, `/etc`, `/root`, `/var/run`, `/var/lib/docker`, `/usr` and similar, or a parent of one).

---

## Registry (7 endpoints)

Docker registry connections for pulling private images.

| Method | Path | operationId | Description |
|--------|------|-------------|-------------|
| GET | `/registry.all` | registry.all | List all configured registries |
| GET | `/registry.one` | registry.one | Get a single registry |
| POST | `/registry.create` | registry.create | Add a new registry |
| POST | `/registry.remove` | registry.remove | Remove a registry |
| POST | `/registry.update` | registry.update | Update registry credentials |
| POST | `/registry.testRegistry` | registry.testRegistry | Test registry connection with credentials |
| POST | `/registry.testRegistryById` | registry.testRegistryById | Test an existing registry connection |

### Key parameters

**registry.create**
```json
{
  "registryName": "string (required)",
  "registryType": "selfHosted | dockerHub | gcr | ghcr | ecr | digitalocean | azure",
  "registryUrl": "string (required for selfHosted)",
  "username": "string (required)",
  "password": "string (required)",
  "imagePrefix": "string (optional — e.g. my-org)"
}
```
