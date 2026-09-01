# Docker HTTP SQL Server

这个目录提供一套独立的 Docker 化 HTTP SQL 查询服务，当前推荐的部署方式是“环境变量注入数据库配置”。

## 提供能力

- 单个运行时脚本：`http_sql_server.py`
- `GET /health` 健康检查接口
- `POST /v1/query` 只读 SQL 查询接口
- Streamable HTTP MCP 接口，默认地址 `http://127.0.0.1:8788/mcp`
- Dockerfile、docker-compose.yml、`.env.example`、联调脚本
- 配置默认走环境变量，`config/db.json` 仅作为可选回退

## 推荐部署方式

推荐使用环境变量方式启动，这也是当前默认说明和默认联调方式。

1. 复制环境变量模板：

```bash
cp .env.example .env
```

2. 按实际数据库修改以下变量：

- `SQL_DB_HOST`
- `SQL_DB_PORT`
- `SQL_DB_USER`
- `SQL_DB_PASSWORD`
- `SQL_DB_NAME`

3. 启动服务：

```bash
docker compose up --build -d
```

4. 停止服务：

```bash
docker compose down
```

如果当前环境访问 Docker Hub 较慢，可以在构建时覆盖基础镜像：

```bash
PYTHON_IMAGE=m.daocloud.io/docker.io/library/python:3.12-slim docker compose up --build -d
```

## 接口说明

### `GET /health`

返回服务状态，并在内部执行一次轻量 `SELECT 1` 检查数据库连通性。

### `POST /v1/query`

请求体示例：

```json
{
  "sql": "SELECT 1 AS ok",
  "max_rows": 5,
  "request_id": "demo-request"
}
```

响应结构沿用现有 runtime 习惯：`ok`、`rowcount`、`rows`、`meta`、`timing_ms`。

### `POST /mcp`

默认在独立的 MCP 端口 `8788` 上提供 streamable HTTP MCP 服务，路径默认为 `/mcp`。

当前暴露两个工具：

- `sql_service_health`
- `sql_query_readonly`

这两个工具和传统 HTTP 查询接口共用同一套数据库连接池与只读 SQL 执行逻辑。

## 运行参数

数据库相关环境变量：

- `SQL_DB_HOST`
- `SQL_DB_PORT`
- `SQL_DB_USER`
- `SQL_DB_PASSWORD`
- `SQL_DB_NAME`

可选运行参数：

- `PYTHON_IMAGE`
- `HOST_SQL_HTTP_PORT`
- `HOST_SQL_MCP_PORT`
- `SQL_RUNTIME_DB_JSON`
- `SQL_MCP_ENABLE`
- `SQL_MCP_HOST`
- `SQL_MCP_PORT`
- `SQL_MCP_PATH`
- `SQL_DEFAULT_MAX_ROWS`
- `SQL_MAX_ROWS_LIMIT`
- `SQL_POOL_MAX_CONN`
- `SQL_DB_CONNECT_TIMEOUT_SEC`
- `SQL_STATEMENT_TIMEOUT_MS`
- `SQL_IDLE_IN_TX_TIMEOUT_MS`
- `SQL_API_TOKEN`

说明：

- 当前推荐直接使用环境变量。
- 只有在不方便注入环境变量时，才建议挂载 `config/db.json`。
- 如果环境变量和 `db.json` 同时存在，以环境变量为准。

## 查询示例

健康检查：

```bash
curl -sS http://127.0.0.1:8787/health
```

执行查询：

```bash
curl -sS http://127.0.0.1:8787/v1/query \
  -H 'Content-Type: application/json' \
  -d '{"sql":"SELECT 1 AS ok","max_rows":5,"request_id":"demo"}'
```

如果启用了 token：

```bash
curl -sS http://127.0.0.1:8787/v1/query \
  -H 'Authorization: Bearer your-token' \
  -H 'Content-Type: application/json' \
  -d '{"sql":"SELECT 1 AS ok"}'
```

MCP 地址示例：

```text
http://127.0.0.1:8788/mcp
```

Nanobot 侧可以直接按 URL 接入：

```json
{
  "mcp-sql-http": {
    "type": "streamableHttp",
    "url": "http://127.0.0.1:8788/mcp"
  }
}
```

## run-sql 对接

当前 `run-sql` 已可以改走 HTTP 服务，默认请求本机 `http://127.0.0.1:8787/v1/query`。

可选环境变量：

- `SQL_HTTP_BASE_URL`：例如 `http://127.0.0.1:8787`
- `SQL_HTTP_QUERY_URL`：直接指定完整查询地址，优先级高于 `SQL_HTTP_BASE_URL`
- `SQL_API_TOKEN`：如果服务端启用了 Bearer Token，可在这里注入

示例：

```bash
SQL_HTTP_BASE_URL=http://127.0.0.1:8787 run-sql "SELECT 1 AS ok" --max-rows 5
```

## 联调脚本

服务启动后可直接运行：

```bash
./test.sh
```

也可以指定其它地址：

```bash
./test.sh http://127.0.0.1:8787
```

## 可选的 db.json 回退方式

如果确实要走文件配置，可以把 `config/db.json.example` 复制成 `config/db.json` 后挂载进容器：

```bash
docker run --rm -p 8787:8787 \
  -v "$PWD/config:/app/config:ro" \
  -e SQL_RUNTIME_DB_JSON=/app/config/db.json \
  docker-http-sql-server
```

这条链路目前保留为回退方案，不是主推荐方式。

## 说明

- 服务会按 SQL 首关键字阻止明显写入语句。
- 数据库连接会强制设置 `default_transaction_read_only=on`。
- `SQL_API_TOKEN` 当前只保护传统 HTTP 查询接口；MCP 端口默认不复用这个 Bearer Token，如需鉴权建议在反向代理或内网边界层处理。
- 当前实现面向本机或受控内网使用。
