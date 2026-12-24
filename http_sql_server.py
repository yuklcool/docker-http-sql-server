#!/usr/bin/env python3
import argparse
import contextlib
import json
import os
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Tuple

try:
    from mcp.server import FastMCP
    from mcp.server.fastmcp import Context
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
except Exception as exc:
    FastMCP = None
    Context = Any
    Request = Any
    JSONResponse = None
    Response = Any
    MCP_IMPORT_ERROR = exc
else:
    MCP_IMPORT_ERROR = None

SERVICE_NAME = 'docker-http-sql-server'
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_JSON = SCRIPT_DIR / 'config' / 'db.json'
QUERY_ENDPOINT = '/v1/query'
HEALTH_ENDPOINT = '/health'
ORGAN_IDS_SQL = '''
SELECT DISTINCT bor.organ_id
FROM usermanger.user_info ui
JOIN sl.auth_user_extend aue
    ON aue.user_id = ui.yhid
JOIN sl.b_organ_organrole bor
    ON bor.organrole_id = aue.organrole_id
WHERE ui.dlzh = %s
    AND bor.organ_id IS NOT NULL
'''


def get_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    return int(raw)


def get_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name, '').strip().lower()
    if not raw:
        return default
    if raw in ('1', 'true', 'yes', 'on'):
        return True
    if raw in ('0', 'false', 'no', 'off'):
        return False
    raise ValueError(f'Invalid boolean env {name}: {raw}')


def get_organ_ids_env() -> list[str]:
    raw = os.environ.get('SQL_ORGAN_IDS', '').strip()
    if not raw:
        return []
    try:
        organ_ids = json.loads(raw)
    except ValueError as exc:
        raise ValueError('SQL_ORGAN_IDS must be a JSON array of non-empty strings') from exc
    if not isinstance(organ_ids, list) or any(
        not isinstance(organ_id, str) or not organ_id.strip() for organ_id in organ_ids
    ):
        raise ValueError('SQL_ORGAN_IDS must be a JSON array of non-empty strings')
    return organ_ids


def normalize_url_path(value: str, default: str) -> str:
    normalized = (value or '').strip() or default
    if not normalized.startswith('/'):
        normalized = '/' + normalized
    return normalized


DB_JSON = Path(os.environ.get('SQL_RUNTIME_DB_JSON', str(DEFAULT_DB_JSON)))
DEFAULT_HTTP_HOST = os.environ.get('SQL_HTTP_HOST', '0.0.0.0')
DEFAULT_HTTP_PORT = get_int_env('SQL_HTTP_PORT', 8787)
DEFAULT_MCP_ENABLED = get_bool_env('SQL_MCP_ENABLE', True)
DEFAULT_MCP_HOST = os.environ.get('SQL_MCP_HOST', '0.0.0.0')
DEFAULT_MCP_PORT = get_int_env('SQL_MCP_PORT', 8788)
DEFAULT_MCP_PATH = normalize_url_path(os.environ.get('SQL_MCP_PATH', '/mcp'), '/mcp')
DEFAULT_MAX_ROWS = get_int_env('SQL_DEFAULT_MAX_ROWS', 500)
MAX_ROWS_LIMIT = get_int_env('SQL_MAX_ROWS_LIMIT', 500)
DB_CONNECT_TIMEOUT_SEC = get_int_env('SQL_DB_CONNECT_TIMEOUT_SEC', 10)
STATEMENT_TIMEOUT_MS = get_int_env('SQL_STATEMENT_TIMEOUT_MS', 9000)
IDLE_IN_TX_TIMEOUT_MS = get_int_env('SQL_IDLE_IN_TX_TIMEOUT_MS', 9000)
POOL_MAX_CONN = get_int_env('SQL_POOL_MAX_CONN', 10)
FALLBACK_ORGAN_IDS = get_organ_ids_env()
API_TOKEN = os.environ.get('SQL_API_TOKEN', '').strip()

ENV_DB_KEYS = {
    'host': 'SQL_DB_HOST',
    'port': 'SQL_DB_PORT',
    'user': 'SQL_DB_USER',
    'password': 'SQL_DB_PASSWORD',
    'database': 'SQL_DB_NAME',
}
BLOCKED_PREFIXES = (
    'INSERT', 'UPDATE', 'DELETE', 'DROP', 'CREATE', 'ALTER',
    'TRUNCATE', 'RENAME', 'GRANT', 'REVOKE', 'COMMENT',
    'COPY', 'VACUUM', 'REINDEX', 'CLUSTER', 'LOCK',
)
RETRYABLE_CONNECTION_ERROR_MARKERS = (
    'connection already closed',
    'connection not open',
    'server closed the connection unexpectedly',
    'terminating connection due to administrator command',
    'could not connect to server',
    'connection to server',
    'ssl syscall error',
    'eof detected',
)


try:
    import psycopg2
    import psycopg2.extras
    import psycopg2.sql
    from psycopg2.pool import PoolError, ThreadedConnectionPool
except Exception as exc:
    print(json.dumps({'ok': False, 'error': f'psycopg2 import failed: {exc}'}, ensure_ascii=False))
    sys.exit(4)


POOL = None
CONFIG_SOURCE = None
CURRENT_HTTP_HOST = DEFAULT_HTTP_HOST
CURRENT_HTTP_PORT = DEFAULT_HTTP_PORT
CURRENT_MCP_ENABLED = DEFAULT_MCP_ENABLED
CURRENT_MCP_HOST = DEFAULT_MCP_HOST
CURRENT_MCP_PORT = DEFAULT_MCP_PORT
CURRENT_MCP_PATH = DEFAULT_MCP_PATH


def now_ms() -> int:
    return int(time.perf_counter() * 1000)


def describe_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(SCRIPT_DIR.resolve()))
    except ValueError:
        return str(path)


def load_db_config() -> Tuple[Dict[str, Any], str]:
    file_cfg: Dict[str, Any] = {}
    source_parts = []

    if DB_JSON.exists():
        file_cfg = json.loads(DB_JSON.read_text(encoding='utf-8'))
        source_parts.append(f'file:{describe_path(DB_JSON)}')

    env_cfg = {
        'host': os.environ.get(ENV_DB_KEYS['host'], '').strip(),
        'port': os.environ.get(ENV_DB_KEYS['port'], '').strip(),
        'user': os.environ.get(ENV_DB_KEYS['user'], '').strip(),
        'password': os.environ.get(ENV_DB_KEYS['password'], '').strip(),
        'database': os.environ.get(ENV_DB_KEYS['database'], os.environ.get('SQL_DB_DATABASE', '')).strip(),
    }

    cfg: Dict[str, Any] = {}
    used_env = False
    for key in ('host', 'port', 'user', 'password', 'database'):
        if env_cfg.get(key):
            cfg[key] = env_cfg[key]
            used_env = True
            continue
        if file_cfg.get(key) not in (None, ''):
            cfg[key] = file_cfg[key]

    if used_env:
        source_parts.insert(0, 'env')

    missing = [key for key in ('host', 'port', 'user', 'password', 'database') if not cfg.get(key)]
    if missing:
        raise RuntimeError(f"Missing DB config: {', '.join(missing)}")

    source = ' + '.join(source_parts) if source_parts else 'unspecified'
    return cfg, source


def init_pool() -> None:
    global POOL, CONFIG_SOURCE
    cfg, CONFIG_SOURCE = load_db_config()

    POOL = ThreadedConnectionPool(
        minconn=1,
        maxconn=POOL_MAX_CONN,
        host=cfg['host'],
        port=int(cfg['port']),
        user=cfg['user'],
        password=cfg['password'],
        dbname=cfg['database'],
        connect_timeout=DB_CONNECT_TIMEOUT_SEC,
        application_name=SERVICE_NAME,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=3,
        options=(
            f'-c statement_timeout={STATEMENT_TIMEOUT_MS} '
            f'-c idle_in_transaction_session_timeout={IDLE_IN_TX_TIMEOUT_MS} '
            '-c default_transaction_read_only=on'
        ),
    )


def is_retryable_connection_error(error: Exception) -> bool:
    if not isinstance(error, (psycopg2.OperationalError, psycopg2.InterfaceError)):
        return False

    message = str(error).lower()
    if 'statement timeout' in message or 'query canceled' in message:
        return False
    if 'does not exist' in message or 'authentication failed' in message:
        return False

    return isinstance(error, psycopg2.InterfaceError) or any(
        marker in message for marker in RETRYABLE_CONNECTION_ERROR_MARKERS
    )


def put_connection(conn, discard: bool = False) -> None:
    if conn is None:
        return

    try:
        POOL.putconn(conn, close=discard)
    except Exception:
        with contextlib.suppress(Exception):
            conn.close()


def reset_connection_context(conn) -> None:
    # Roll back first: failed or unfinished transactions cannot run cleanup SQL.
    conn.rollback()
    conn.autocommit = True
    with conn.cursor() as cur:
        # NONE restores session_user rather than a possibly configured role default.
        cur.execute('SET ROLE NONE')
        # Explicitly clear even a session-level value committed by a previous query.
        cur.execute("SELECT set_config('app.organ_ids', '', false)")


def build_error_payload(
    error: Exception,
    *,
    max_rows: int,
    request_id: str = None,
    attempts: int = 1,
    started_at_ms: int,
) -> Dict[str, Any]:
    return {
        'ok': False,
        'error': str(error),
        'meta': {
            'config_source': CONFIG_SOURCE,
            'max_rows': max_rows,
            'request_id': request_id,
            'mode': 'http',
            'attempts': attempts,
            'retried': attempts > 1,
        },
        'timing_ms': {
            'total': now_ms() - started_at_ms,
        },
    }


def execute_sql_once(
    sql: str,
    *,
    max_rows: int = DEFAULT_MAX_ROWS,
    request_id: str = None,
    attempt: int = 1,
    login_id: str = None,
) -> Dict[str, Any]:
    t0 = now_ms()
    conn = None
    discard_conn = False
    login_id = (login_id or '').strip()
    use_transaction = bool(login_id or FALLBACK_ORGAN_IDS)

    try:
        connect_start = now_ms()
        conn = POOL.getconn()
        try:
            reset_connection_context(conn)
        except Exception:
            discard_conn = True
            raise
        connect_end = now_ms()
        conn.autocommit = not use_transaction

        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            organ_ids = FALLBACK_ORGAN_IDS
            if login_id:
                cur.execute(ORGAN_IDS_SQL, (login_id,))
                organ_ids = [str(row['organ_id']) for row in cur.fetchall()]
                cur.execute(
                    'SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s) AS role_exists',
                    (login_id,),
                )
                if cur.fetchone()['role_exists']:
                    cur.execute(
                        psycopg2.sql.SQL('SET LOCAL ROLE {}').format(
                            psycopg2.sql.Identifier(login_id)
                        )
                    )
            if use_transaction:
                cur.execute(
                    "SELECT set_config('app.organ_ids', %s::text[]::text, true)",
                    (organ_ids,),
                )
            execute_start = now_ms()
            cur.execute(sql)
            execute_end = now_ms()

            if cur.description is None:
                payload = {
                    'ok': True,
                    'rowcount': cur.rowcount,
                    'rows': [],
                    'meta': {
                        'config_source': CONFIG_SOURCE,
                        'max_rows': max_rows,
                        'truncated': False,
                        'request_id': request_id,
                        'mode': 'http',
                        'attempts': attempt,
                        'retried': attempt > 1,
                    },
                    'timing_ms': {
                        'connect': connect_end - connect_start,
                        'execute': execute_end - execute_start,
                        'fetch': 0,
                        'serialize': 0,
                        'total': now_ms() - t0,
                    },
                }
            else:
                fetch_start = now_ms()
                rows = cur.fetchmany(max_rows + 1)
                fetch_end = now_ms()
                truncated = len(rows) > max_rows
                if truncated:
                    rows = rows[:max_rows]

                payload = {
                    'ok': True,
                    'rowcount': len(rows),
                    'rows': rows,
                    'meta': {
                        'config_source': CONFIG_SOURCE,
                        'max_rows': max_rows,
                        'truncated': truncated,
                        'request_id': request_id,
                        'mode': 'http',
                        'attempts': attempt,
                        'retried': attempt > 1,
                    },
                    'timing_ms': {
                        'connect': connect_end - connect_start,
                        'execute': execute_end - execute_start,
                        'fetch': fetch_end - fetch_start,
                        'serialize': 0,
                        'total': now_ms() - t0,
                    },
                }

            if use_transaction:
                conn.commit()
            serialize_start = now_ms()
            _ = json.dumps(payload, ensure_ascii=False, default=str)
            serialize_end = now_ms()
            payload['timing_ms']['serialize'] = serialize_end - serialize_start
            payload['timing_ms']['total'] = serialize_end - t0
            return payload
    except Exception:
        discard_conn = discard_conn or getattr(conn, 'closed', 0) != 0
        raise
    finally:
        if conn is not None and not discard_conn:
            try:
                reset_connection_context(conn)
            except Exception:
                discard_conn = True
        put_connection(conn, discard=discard_conn)


def execute_sql(
    sql: str, max_rows: int = DEFAULT_MAX_ROWS, request_id: str = None,
    *, login_id: str = None,
) -> Dict[str, Any]:
    if not sql or not sql.strip():
        return {'ok': False, 'error': 'Empty SQL'}
    if max_rows <= 0:
        return {'ok': False, 'error': 'max_rows must be > 0'}

    first_word = sql.strip().split()[0].upper().rstrip(';')
    if first_word in BLOCKED_PREFIXES:
        return {'ok': False, 'error': f'仅允许查询语句，禁止执行 {first_word}'}

    started_at_ms = now_ms()
    attempts = 0
    for attempt in (1, 2):
        attempts = attempt
        try:
            return execute_sql_once(
                sql=sql, max_rows=max_rows, request_id=request_id, attempt=attempt,
                login_id=login_id,
            )
        except PoolError as exc:
            return build_error_payload(
                exc,
                max_rows=max_rows,
                request_id=request_id,
                attempts=attempts,
                started_at_ms=started_at_ms,
            )
        except Exception as exc:
            if attempt == 1 and is_retryable_connection_error(exc):
                continue
            return build_error_payload(
                exc,
                max_rows=max_rows,
                request_id=request_id,
                attempts=attempts,
                started_at_ms=started_at_ms,
            )


def build_health_payload() -> Tuple[Dict[str, Any], int]:
    db_payload = execute_sql('SELECT 1 AS ok', max_rows=1, request_id='health-check')
    payload = {
        'ok': db_payload.get('ok', False),
        'service': SERVICE_NAME,
        'config_source': CONFIG_SOURCE,
        'http': {
            'host': CURRENT_HTTP_HOST,
            'port': CURRENT_HTTP_PORT,
        },
        'db': db_payload,
    }
    status = HTTPStatus.OK if payload['ok'] else HTTPStatus.SERVICE_UNAVAILABLE
    return payload, status


def build_startup_payload() -> Dict[str, Any]:
    return {
        'ok': True,
        'service': SERVICE_NAME,
        'mode': 'http+mcp' if CURRENT_MCP_ENABLED else 'http',
        'config_source': CONFIG_SOURCE,
        'http': {
            'host': CURRENT_HTTP_HOST,
            'port': CURRENT_HTTP_PORT,
        },
        'mcp': {
            'enabled': CURRENT_MCP_ENABLED,
            'host': CURRENT_MCP_HOST,
            'port': CURRENT_MCP_PORT,
            'path': CURRENT_MCP_PATH,
        },
        'db_json_path': describe_path(DB_JSON),
        'max_rows': {
            'default': DEFAULT_MAX_ROWS,
            'limit': MAX_ROWS_LIMIT,
        },
        'auth_enabled': bool(API_TOKEN),
    }


def build_bad_request_payload(message: str) -> Dict[str, Any]:
    return {'ok': False, 'error': message}


def response_status(payload: Dict[str, Any]) -> int:
    if payload.get('ok'):
        return HTTPStatus.OK

    error = str(payload.get('error', ''))
    if error in ('Empty SQL', 'max_rows must be > 0') or error.startswith('仅允许查询语句'):
        return HTTPStatus.BAD_REQUEST
    return HTTPStatus.INTERNAL_SERVER_ERROR


class SqlHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class SqlHttpHandler(BaseHTTPRequestHandler):
    server_version = SERVICE_NAME

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write('%s - - [%s] %s\n' % (
            self.address_string(),
            self.log_date_time_string(),
            fmt % args,
        ))

    def send_json(self, payload: Dict[str, Any], status: int) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def require_auth(self) -> bool:
        if not API_TOKEN:
            return True

        auth = self.headers.get('Authorization', '').strip()
        if auth == f'Bearer {API_TOKEN}':
            return True

        self.send_json(build_bad_request_payload('Unauthorized'), HTTPStatus.UNAUTHORIZED)
        return False

    def read_json_body(self) -> Dict[str, Any]:
        content_length = int(self.headers.get('Content-Length', '0'))
        if content_length <= 0:
            raise ValueError('Request body is required')

        raw = self.rfile.read(content_length)
        if not raw:
            raise ValueError('Request body is empty')

        try:
            payload = json.loads(raw.decode('utf-8'))
        except json.JSONDecodeError as exc:
            raise ValueError(f'Invalid JSON: {exc}') from exc

        if not isinstance(payload, dict):
            raise ValueError('JSON body must be an object')
        return payload

    def do_GET(self) -> None:
        if self.path.split('?', 1)[0] != HEALTH_ENDPOINT:
            self.send_json(build_bad_request_payload('Not Found'), HTTPStatus.NOT_FOUND)
            return

        payload, status = build_health_payload()
        self.send_json(payload, status)

    def do_POST(self) -> None:
        if self.path.split('?', 1)[0] != QUERY_ENDPOINT:
            self.send_json(build_bad_request_payload('Not Found'), HTTPStatus.NOT_FOUND)
            return

        if not self.require_auth():
            return

        try:
            payload = self.read_json_body()
            sql = payload.get('sql', '')
            if not isinstance(sql, str):
                raise ValueError('sql must be a string')

            raw_max_rows = payload.get('max_rows', DEFAULT_MAX_ROWS)
            max_rows = int(raw_max_rows)
            if max_rows > MAX_ROWS_LIMIT:
                raise ValueError(f'max_rows exceeds limit {MAX_ROWS_LIMIT}')

            request_id = payload.get('request_id')
            if request_id is not None:
                request_id = str(request_id)

            login_id = self.headers.get('X-Login-Id', '').strip() or None
            resp = execute_sql(sql=sql, max_rows=max_rows, request_id=request_id, login_id=login_id)
            self.send_json(resp, response_status(resp))
        except ValueError as exc:
            self.send_json(build_bad_request_payload(str(exc)), HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self.send_json(build_bad_request_payload(f'Unhandled server error: {exc}'), HTTPStatus.INTERNAL_SERVER_ERROR)


def enrich_mcp_payload(payload: Dict[str, Any], *, tool_name: str) -> Dict[str, Any]:
    enriched = dict(payload)
    meta = enriched.get('meta')
    if not isinstance(meta, dict):
        meta = {}
    else:
        meta = dict(meta)

    meta['transport'] = 'mcp'
    meta['mcp'] = {
        'tool': tool_name,
        'host': CURRENT_MCP_HOST,
        'port': CURRENT_MCP_PORT,
        'path': CURRENT_MCP_PATH,
    }
    enriched['meta'] = meta
    return enriched


def build_mcp_server(host: str, port: int, path: str):
    if FastMCP is None or JSONResponse is None:
        raise RuntimeError(f'MCP dependencies unavailable: {MCP_IMPORT_ERROR}')

    mcp_server = FastMCP(
        name=SERVICE_NAME,
        instructions='Read-only SQL MCP service backed by the local Docker SQL runtime.',
        host=host,
        port=port,
        streamable_http_path=path,
        log_level='INFO',
    )

    @mcp_server.tool(description='Check Docker SQL service health and database connectivity.')
    def sql_service_health() -> Dict[str, Any]:
        payload, _ = build_health_payload()
        return enrich_mcp_payload(payload, tool_name='sql_service_health')

    @mcp_server.tool(description='Execute a read-only SQL query. Only SELECT and WITH queries are allowed.')
    def sql_query_readonly(
        sql: str, max_rows: int = DEFAULT_MAX_ROWS, request_id: str = None, ctx: Context = None,
    ) -> Dict[str, Any]:
        request = ctx.request_context.request if ctx is not None else None
        login_id = (request.headers.get('X-Login-Id', '').strip() or None) if request is not None else None
        payload = execute_sql(sql=sql, max_rows=max_rows, request_id=request_id, login_id=login_id)
        return enrich_mcp_payload(payload, tool_name='sql_query_readonly')

    @mcp_server.custom_route('/health', methods=['GET'])
    async def mcp_health(_: Request) -> Response:
        payload, status = build_health_payload()
        return JSONResponse(payload, status_code=int(status))

    return mcp_server


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Serve a Docker-friendly HTTP SQL query service.')
    parser.add_argument('--host', default=DEFAULT_HTTP_HOST, help='HTTP listen host')
    parser.add_argument('--port', type=int, default=DEFAULT_HTTP_PORT, help='HTTP listen port')
    parser.add_argument('--mcp-host', default=DEFAULT_MCP_HOST, help='MCP listen host')
    parser.add_argument('--mcp-port', type=int, default=DEFAULT_MCP_PORT, help='MCP listen port')
    parser.add_argument('--mcp-path', default=DEFAULT_MCP_PATH, help='MCP streamable HTTP path')
    parser.add_argument('--disable-mcp', action='store_true', help='Disable MCP streamable HTTP server')
    return parser.parse_args()


def main() -> None:
    global CURRENT_HTTP_HOST, CURRENT_HTTP_PORT
    global CURRENT_MCP_ENABLED, CURRENT_MCP_HOST, CURRENT_MCP_PORT, CURRENT_MCP_PATH

    args = parse_args()
    CURRENT_HTTP_HOST = args.host
    CURRENT_HTTP_PORT = args.port
    CURRENT_MCP_ENABLED = DEFAULT_MCP_ENABLED and not args.disable_mcp
    CURRENT_MCP_HOST = args.mcp_host
    CURRENT_MCP_PORT = args.mcp_port
    CURRENT_MCP_PATH = normalize_url_path(args.mcp_path, '/mcp')

    if CURRENT_MCP_ENABLED and CURRENT_MCP_HOST == CURRENT_HTTP_HOST and CURRENT_MCP_PORT == CURRENT_HTTP_PORT:
        raise RuntimeError('MCP host/port must differ from HTTP host/port for this service layout')

    init_pool()

    http_server = SqlHttpServer((args.host, args.port), SqlHttpHandler)
    http_thread = threading.Thread(target=http_server.serve_forever, name='sql-http-server', daemon=True)
    http_thread.start()

    print(json.dumps(build_startup_payload(), ensure_ascii=False), flush=True)

    try:
        if CURRENT_MCP_ENABLED:
            build_mcp_server(CURRENT_MCP_HOST, CURRENT_MCP_PORT, CURRENT_MCP_PATH).run(transport='streamable-http')
        else:
            http_thread.join()
    except KeyboardInterrupt:
        print(json.dumps({'ok': True, 'service': SERVICE_NAME, 'stopped': True}, ensure_ascii=False), flush=True)
    finally:
        http_server.shutdown()
        http_server.server_close()
        http_thread.join(timeout=5)


if __name__ == '__main__':
    main()