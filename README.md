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

使用 Compose 前，请检查 `docker-compose.yml` 的网络模式和配置挂载路径，并按部署环境调整。容器监听地址不等于宿主机端口已发布，客户端访问地址由实际网络和端口映射决定。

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

### 可选请求头 `X-Login-Id`

传统 HTTP 和 MCP 都从请求头读取 `X-Login-Id`，不是从 SQL 或工具参数读取。

- 未传或仅空白：以连接账号执行，不查询组织、不切换业务角色。`SQL_ORGAN_IDS` 非空时开启事务并注入配置组织；否则保留自动提交模式，不注入授权组织列表。连接账号没有表权限时正常返回数据库错误。所有请求均先清除连接残留的角色与组织状态。
- 已传：去除首尾空白后，先以连接账号通过现有 `ORGAN_IDS_SQL` 查询组织，再参数绑定查询 `pg_catalog.pg_roles` 检查同名角色。存在时以 `psycopg2.sql.Identifier` 安全引用该值执行 `SET LOCAL ROLE`；不存在时跳过切换，保留连接账号。两种情况均设置事务级 `app.organ_ids` 并执行业务 SQL。
- 目标数据库角色与请求身份完全同名，例如请求身份为 `example_user` 时，对应数据库角色也应为 `example_user`。角色存在时需要连接账号有切换资格；角色检查失败或实际切换失败仍返回错误，不自动创建角色。检查后角色被并发删除也会报错，不兜底。
- 组织查询、角色切换和业务查询使用同一连接、同一事务。成功提交，失败回滚；事务内 LOCAL 设置在事务结束后恢复。每次取出和归还连接还会先回滚未结束事务、开启自动提交、执行 `SET ROLE NONE` 恢复连接账号，并将会话级 `app.organ_ids` 清为空字符串。清理失败则丢弃连接；取出时清理失败不执行组织或业务查询。
- 连接账号需要必要授权查询列的权限。角色切换前先查询组织，切换后使用目标角色的表权限和适用 RLS。角色不存在时使用连接账号权限；设置 `app.organ_ids` 本身不会强制过滤，超级用户仍绕过 RLS，普通账号是否过滤取决于适用策略。

**安全边界：** `X-Login-Id` 必须由可信调用方根据登录态提供，不能开放任意身份。角色名安全引用防止的是标识符拼接注入，不代表用户提交的 SQL 已安全；SQL 首词校验不能可靠阻止多语句、角色/事务控制或 `set_config()` 等上下文修改。切换资格基于会话连接账号，只读事务也不能阻止这些操作。仅适用于 SQL 来源受控的场景，不构成任意 SQL 下的完整权限隔离。

### 可选无身份默认组织配置 `SQL_ORGAN_IDS`

启动时可配置 JSON 字符串数组，例如在 `.env` 中设置：

```dotenv
SQL_ORGAN_IDS='["org_default","org_other"]'
```

- 有 `X-Login-Id` 时始终执行实时组织查询，完全使用实时结果，不覆盖、不合并配置组织；即使结果为空，也设置空数组，不使用配置值。
- 未传身份或仅空白时，`SQL_ORGAN_IDS` 为非空数组则开启事务，使用配置值设置 `app.organ_ids` 后执行业务 SQL；不查询用户组织、不检查或切换业务角色。
- 实时查询报错时请求仍失败，不使用兜底；角色是否存在和是否切换的规则保持不变。
- 未传身份且配置未提供、空白或 `[]` 时，不注入授权组织，保持原自动提交查询路径。连接取出和归还的残留清理仍执行。
- 配置必须为非空字符串组成的 JSON 数组，格式错误在启动时失败。仅启动时读取，修改后需重建容器使环境变量生效。
- 组织仍以参数绑定设置到事务级 `app.organ_ids`，请求结束后清理；不会将配置值固化到连接会话。

配置组织仅用于无身份请求，不为组织查询为空的账号补组织。组织变量不代替表授权或强制 RLS，超级用户仍绕过 RLS。健康检查也复用无身份执行路径，配置非空时同样开启事务并注入组织。

### 角色切换回归测试

`test_role_switch.py` 使用模拟连接，不启动服务或连接数据库，覆盖组织配置校验、有身份完全使用实时结果（含空数组）、查询报错不兜底、无身份配置事务注入及失败回滚、无配置兼容和配置组织不跨请求残留，以及角色存在性参数绑定、角色安全引用、缺失角色保留连接身份并设置组织、角色检查及实际切换失败停止、异常回滚、残留角色与组织清理、取出/归还时清理失败丢弃和连接复用。运行前需安装项目依赖。

```bash
python3 -m unittest -v test_role_switch
```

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
- `SQL_ORGAN_IDS`：可选默认组织 JSON 数组，仅无身份且配置非空时使用；有身份时完全使用实时查询结果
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

## 可选 run-sql 对接

如使用支持 HTTP 后端的 `run-sql` 客户端，可配置其访问本服务。该客户端需单独安装，以下地址仅为服务与客户端同机时的示例。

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
docker run --rm -p 8787:8787 -p 8788:8788 \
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