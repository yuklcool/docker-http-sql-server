"""不连接数据库、不启动 HTTP/MCP 的角色切换回归测试。"""

import os
import unittest
from unittest.mock import patch

import psycopg2
import psycopg2.sql

import http_sql_server as server


class FakeCursor:
    description = [('value',)]
    rowcount = 1

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        self.conn.events.append(('execute', query, params))
        if query == 'SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s) AS role_exists':
            if self.conn.role_lookup_error:
                raise self.conn.role_lookup_error
        if query == 'SET ROLE NONE':
            self.conn.reset_count += 1
            if self.conn.reset_error_at == self.conn.reset_count:
                raise psycopg2.errors.InsufficientPrivilege('reset failed')
            self.conn.session_role = 'sl_mcp_connect'
        if query == "SELECT set_config('app.organ_ids', '', false)":
            if self.conn.organ_reset_error:
                raise psycopg2.errors.InsufficientPrivilege('organ reset failed')
            self.conn.session_organs = ''
        if query == server.ORGAN_IDS_SQL:
            if self.conn.organ_lookup_error:
                raise self.conn.organ_lookup_error
            if self.conn.session_role != 'sl_mcp_connect':
                raise psycopg2.errors.InsufficientPrivilege('schema usermanger denied')
        if isinstance(query, psycopg2.sql.Composed) and self.conn.role_error:
            raise self.conn.role_error
        if query == "SELECT set_config('app.organ_ids', %s::text[]::text, true)":
            self.conn.session_organs = '{' + ','.join(params[0]) + '}'
        if query == 'SELECT contaminate_session()':
            self.conn.session_role = 'ceshi'
            self.conn.session_organs = '{org_a,org_b}'
        if query == 'SELECT 1 AS value' and self.conn.query_error:
            raise self.conn.query_error
        if query == 'SELECT context':
            self.conn.context = {
                'role': self.conn.session_role,
                'organ_ids': self.conn.session_organs,
            }

    def fetchall(self):
        return self.conn.organ_rows

    def fetchone(self):
        return {'role_exists': self.conn.role_exists}

    def fetchmany(self, count):
        self.conn.events.append(('fetchmany', count))
        if self.conn.context is not None:
            return [self.conn.context]
        return [{'value': 1}]


class FakeConnection:
    closed = 0

    def __init__(self, *, role_error=None, query_error=None, rollback_error=None,
                 reset_error_at=None, organ_reset_error=False, rollback_error_at=1,
                 role_exists=True, role_lookup_error=None, organ_lookup_error=None):
        self.events = []
        self.organ_rows = [{'organ_id': 'org_a'}]
        self.organ_lookup_error = organ_lookup_error
        self.role_exists = role_exists
        self.role_lookup_error = role_lookup_error
        self.role_error = role_error
        self.query_error = query_error
        self.rollback_error = rollback_error
        self.rollback_error_at = rollback_error_at
        self.rollback_count = 0
        self.reset_error_at = reset_error_at
        self.organ_reset_error = organ_reset_error
        self.reset_count = 0
        self.session_role = 'sl_mcp_connect'
        self.session_organs = ''
        self.context = None
        self._autocommit = True

    @property
    def autocommit(self):
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value):
        self.events.append(('autocommit', value))
        self._autocommit = value

    def cursor(self, **kwargs):
        return FakeCursor(self)

    def commit(self):
        self.events.append(('commit',))

    def rollback(self):
        self.events.append(('rollback',))
        self.rollback_count += 1
        if self.rollback_error and self.rollback_count == self.rollback_error_at:
            raise self.rollback_error


class FakePool:
    def __init__(self, conn):
        self.conn = conn
        self.get_count = 0
        self.returned = []

    def getconn(self):
        self.get_count += 1
        return self.conn

    def putconn(self, conn, close=False):
        self.returned.append((conn, close))


class RoleSwitchTests(unittest.TestCase):
    def setUp(self):
        fallback_patch = patch.object(server, 'FALLBACK_ORGAN_IDS', [])
        fallback_patch.start()
        self.addCleanup(fallback_patch.stop)

    def test_organ_config_parsing(self):
        for raw, expected in [('', []), ('   ', []), ('[]', []),
                              ('["org_a", "org_b"]', ['org_a', 'org_b'])]:
            with self.subTest(raw=raw), patch.dict(os.environ, {'SQL_ORGAN_IDS': raw}):
                self.assertEqual(server.get_organ_ids_env(), expected)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(server.get_organ_ids_env(), [])

    def test_invalid_organ_config_rejected(self):
        for raw in ('org_a', '{}', 'null', '"org_a"', '[1]', '[null]',
                    '[""]', '["   "]', '["org_a", false]'):
            with self.subTest(raw=raw), patch.dict(os.environ, {'SQL_ORGAN_IDS': raw}):
                with self.assertRaisesRegex(ValueError, 'SQL_ORGAN_IDS'):
                    server.get_organ_ids_env()

    def test_realtime_organs_take_priority_over_fallback(self):
        conn = FakeConnection()
        with patch.object(server, 'FALLBACK_ORGAN_IDS', ['org_default']):
            result, _ = self.execute(conn, 'hezhou', query='SELECT context')
        self.assertTrue(result['ok'])
        self.assertEqual(result['rows'][0]['organ_ids'], '{org_a}')
        self.assertIn(('execute', server.ORGAN_IDS_SQL, ('hezhou',)), self.queries(conn))
        self.assert_clean(conn)

    def test_empty_realtime_organs_ignore_fallback_with_or_without_role(self):
        for role_exists in (True, False):
            with self.subTest(role_exists=role_exists):
                conn = FakeConnection(role_exists=role_exists)
                conn.organ_rows = []
                fallback = ['org_default', 'org_other']
                with patch.object(server, 'FALLBACK_ORGAN_IDS', fallback):
                    result, pool = self.execute(conn, 'account', query='SELECT context')
                self.assertTrue(result['ok'])
                self.assertEqual(result['rows'][0]['organ_ids'], '{}')
                self.assertIn(('execute', server.ORGAN_IDS_SQL, ('account',)), self.queries(conn))
                self.assertEqual(any(isinstance(event[1], psycopg2.sql.Composed)
                                     for event in self.queries(conn)), role_exists)
                self.assertIn(('commit',), conn.events)
                self.assertEqual(fallback, ['org_default', 'org_other'])
                self.assert_clean(conn)
                self.assertEqual(pool.returned, [(conn, False)])

    def test_organ_lookup_error_does_not_use_fallback(self):
        conn = FakeConnection(organ_lookup_error=psycopg2.errors.InsufficientPrivilege('organ denied'))
        with patch.object(server, 'FALLBACK_ORGAN_IDS', ['org_default']):
            result, pool = self.execute(conn, 'hezhou')
        self.assertFalse(result['ok'])
        self.assertNotIn(('execute', 'SELECT 1 AS value', None), self.queries(conn))
        self.assertFalse(any(event[1] == "SELECT set_config('app.organ_ids', %s::text[]::text, true)"
                             for event in self.queries(conn)))
        self.assertNotIn(('commit',), conn.events)
        self.assert_clean(conn)
        self.assertEqual(pool.returned, [(conn, False)])

    def test_no_identity_uses_configured_organs_in_transaction(self):
        for login in (None, '', '   '):
            with self.subTest(login=login):
                conn = FakeConnection()
                with patch.object(server, 'FALLBACK_ORGAN_IDS', ['org_default']):
                    result, _ = self.execute(conn, login, query='SELECT context')
                self.assertTrue(result['ok'])
                self.assertEqual(result['rows'], [{
                    'role': 'sl_mcp_connect', 'organ_ids': '{org_default}',
                }])
                self.assertEqual(self.queries(conn), self.cleanup_queries() +
                    [('execute', "SELECT set_config('app.organ_ids', %s::text[]::text, true)",
                      (['org_default'],)),
                     ('execute', 'SELECT context', None)] + self.cleanup_queries())
                self.assertIn(('autocommit', False), conn.events)
                self.assertIn(('commit',), conn.events)
                self.assert_clean(conn)

    def test_no_identity_configured_organs_failure_rolls_back(self):
        conn = FakeConnection(query_error=psycopg2.errors.SyntaxError('invalid query'))
        with patch.object(server, 'FALLBACK_ORGAN_IDS', ['org_default']):
            result, pool = self.execute(conn)
        self.assertFalse(result['ok'])
        self.assertIn(('autocommit', False), conn.events)
        self.assertNotIn(('commit',), conn.events)
        self.assertEqual(self.queries(conn)[-2:], self.cleanup_queries())
        self.assert_clean(conn)
        self.assertEqual(pool.returned, [(conn, False)])

    def test_configured_organs_do_not_leak_on_pool_reuse(self):
        conn = FakeConnection()
        pool = FakePool(conn)
        with patch.object(server, 'POOL', pool):
            with patch.object(server, 'FALLBACK_ORGAN_IDS', ['org_default']):
                result = server.execute_sql('SELECT context')
                self.assertEqual(result['rows'][0]['organ_ids'], '{org_default}')
            conn.context = None
            result = server.execute_sql('SELECT context')
            self.assertEqual(result['rows'][0]['organ_ids'], '')
        self.assert_clean(conn)
        self.assertEqual(pool.returned, [(conn, False), (conn, False)])

    def execute(self, conn, login_id=None, query='SELECT 1 AS value'):
        pool = FakePool(conn)
        with patch.object(server, 'POOL', pool):
            result = server.execute_sql(query, login_id=login_id)
        return result, pool

    def queries(self, conn):
        return [event for event in conn.events if event[0] == 'execute']

    def cleanup_queries(self):
        return [
            ('execute', 'SET ROLE NONE', None),
            ('execute', "SELECT set_config('app.organ_ids', '', false)", None),
        ]

    def assert_clean(self, conn):
        self.assertEqual(conn.session_role, 'sl_mcp_connect')
        self.assertEqual(conn.session_organs, '')
        self.assertTrue(conn.autocommit)

    def test_identity_execution_order_and_cleanup(self):
        conn = FakeConnection()
        result, pool = self.execute(conn, ' hezhou ')
        self.assertTrue(result['ok'])
        queries = self.queries(conn)
        self.assertEqual(len(queries), 9)
        self.assertEqual(queries[:2], self.cleanup_queries())
        self.assertEqual(queries[-2:], self.cleanup_queries())
        queries = queries[2:-2]
        self.assertEqual(queries[0], ('execute', server.ORGAN_IDS_SQL, ('hezhou',)))
        self.assertEqual(queries[1], ('execute',
            'SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s) AS role_exists',
            ('hezhou',)))
        self.assertEqual(queries[2][1], psycopg2.sql.SQL('SET LOCAL ROLE {}').format(
            psycopg2.sql.Identifier('hezhou')
        ))
        self.assertEqual(queries[3], ('execute',
            "SELECT set_config('app.organ_ids', %s::text[]::text, true)",
            (['org_a'],)))
        self.assertEqual(queries[4], ('execute', 'SELECT 1 AS value', None))
        self.assertEqual(conn.events[0], ('rollback',))
        self.assertIn(('autocommit', False), conn.events)
        self.assertIn(('commit',), conn.events)
        self.assert_clean(conn)
        self.assertEqual(pool.returned, [(conn, False)])

    def test_role_is_identifier_not_interpolated_text(self):
        conn = FakeConnection()
        login = 'User"; RESET ROLE; --'
        result, _ = self.execute(conn, login)
        self.assertTrue(result['ok'])
        self.assertEqual(self.queries(conn)[3][2], (login,))
        self.assertEqual(self.queries(conn)[4][1],
            psycopg2.sql.SQL('SET LOCAL ROLE {}').format(psycopg2.sql.Identifier(login)))

    def test_no_identity_keeps_autocommit_without_organ_lookup_or_role_switch(self):
        for login in (None, '', '   '):
            with self.subTest(login=login):
                conn = FakeConnection()
                result, pool = self.execute(conn, login)
                self.assertTrue(result['ok'])
                self.assertEqual(self.queries(conn), self.cleanup_queries() +
                    [('execute', 'SELECT 1 AS value', None)] + self.cleanup_queries())
                self.assertNotIn(('commit',), conn.events)
                self.assertNotIn(('autocommit', False), conn.events)
                self.assert_clean(conn)
                self.assertEqual(pool.returned, [(conn, False)])

    def test_empty_organ_array_still_switches_role(self):
        conn = FakeConnection()
        conn.organ_rows = []
        result, _ = self.execute(conn, 'ceshi')
        self.assertTrue(result['ok'])
        self.assertIsInstance(self.queries(conn)[4][1], psycopg2.sql.Composed)
        self.assertEqual(self.queries(conn)[5][2], ([],))

    def test_missing_role_keeps_connection_role_and_sets_organs(self):
        for organs in ([{'organ_id': 'org_a'}], []):
            with self.subTest(organs=organs):
                conn = FakeConnection(role_exists=False)
                conn.organ_rows = organs
                result, pool = self.execute(conn, 'missing', query='SELECT context')
                self.assertTrue(result['ok'])
                self.assertEqual(result['rows'], [{
                    'role': 'sl_mcp_connect',
                    'organ_ids': '{org_a}' if organs else '{}',
                }])
                queries = self.queries(conn)
                self.assertFalse(any(isinstance(event[1], psycopg2.sql.Composed)
                                     for event in queries))
                self.assertEqual(queries[2], ('execute', server.ORGAN_IDS_SQL, ('missing',)))
                self.assertEqual(queries[4], ('execute',
                    "SELECT set_config('app.organ_ids', %s::text[]::text, true)",
                    (['org_a'] if organs else [],)))
                self.assertIn(('commit',), conn.events)
                self.assert_clean(conn)
                self.assertEqual(pool.returned, [(conn, False)])

    def test_role_lookup_error_stops_business_query(self):
        conn = FakeConnection(role_lookup_error=psycopg2.errors.InsufficientPrivilege('catalog denied'))
        result, pool = self.execute(conn, 'hezhou')
        self.assertFalse(result['ok'])
        self.assertNotIn(('execute', 'SELECT 1 AS value', None), self.queries(conn))
        self.assertNotIn(('commit',), conn.events)
        self.assert_clean(conn)
        self.assertEqual(pool.returned, [(conn, False)])

    def test_missing_role_business_error_rolls_back_and_cleans(self):
        conn = FakeConnection(role_exists=False,
            query_error=psycopg2.errors.SyntaxError('invalid query'))
        result, pool = self.execute(conn, 'missing')
        self.assertFalse(result['ok'])
        self.assertNotIn(('commit',), conn.events)
        self.assert_clean(conn)
        self.assertEqual(pool.returned, [(conn, False)])

    def test_role_failure_does_not_fallback_or_retry(self):
        for error in (psycopg2.errors.UndefinedObject('role does not exist'),
                      psycopg2.errors.InsufficientPrivilege('permission denied to set role')):
            with self.subTest(error=type(error).__name__):
                conn = FakeConnection(role_error=error)
                result, pool = self.execute(conn, 'unknown')
                self.assertFalse(result['ok'])
                self.assertEqual(pool.get_count, 1)
                self.assertEqual(len(self.queries(conn)), 7)
                self.assertNotIn(('commit',), conn.events)
                self.assertEqual(self.queries(conn)[-2:], self.cleanup_queries())
                self.assert_clean(conn)
                self.assertEqual(pool.returned, [(conn, False)])

    def test_business_query_failure_rolls_back(self):
        conn = FakeConnection(query_error=psycopg2.errors.InsufficientPrivilege('table denied'))
        result, pool = self.execute(conn, 'ceshi')
        self.assertFalse(result['ok'])
        self.assertNotIn(('commit',), conn.events)
        self.assertEqual(self.queries(conn)[-2:], self.cleanup_queries())
        self.assert_clean(conn)
        self.assertEqual(pool.returned, [(conn, False)])

    def test_rollback_failure_discards_connection(self):
        conn = FakeConnection(
            role_error=psycopg2.errors.UndefinedObject('role does not exist'),
            rollback_error=psycopg2.InterfaceError('connection already closed'),
            rollback_error_at=2,
        )
        result, pool = self.execute(conn, 'unknown')
        self.assertFalse(result['ok'])
        self.assertEqual(pool.returned, [(conn, True)])

    def test_existing_sql_validation_unchanged(self):
        for login in (None, 'ceshi'):
            with self.subTest(login=login):
                conn = FakeConnection()
                result, pool = self.execute(conn, login, 'INSERT INTO example VALUES (1)')
                self.assertFalse(result['ok'])
                self.assertEqual(pool.get_count, 0)

    def test_pool_reuse_identity_then_no_identity(self):
        conn = FakeConnection()
        pool = FakePool(conn)
        with patch.object(server, 'POOL', pool):
            self.assertTrue(server.execute_sql('SELECT 1 AS value', login_id='hezhou')['ok'])
            conn.events.clear()
            self.assertTrue(server.execute_sql('SELECT 1 AS value')['ok'])
        self.assertEqual(self.queries(conn), self.cleanup_queries() +
            [('execute', 'SELECT 1 AS value', None)] + self.cleanup_queries())
        self.assertEqual(pool.get_count, 2)
        self.assertEqual(pool.returned, [(conn, False), (conn, False)])

    def test_stale_ceshi_is_cleared_before_hezhou_organ_lookup(self):
        conn = FakeConnection()
        conn.session_role = 'ceshi'
        conn.session_organs = '{org_a,org_b}'
        result, pool = self.execute(conn, 'hezhou')
        self.assertTrue(result['ok'])
        self.assert_clean(conn)
        self.assertEqual(pool.returned, [(conn, False)])

    def test_stale_context_is_cleared_for_no_identity_request(self):
        conn = FakeConnection()
        conn.session_role = 'ceshi'
        conn.session_organs = '{org_a,org_b}'
        result, _ = self.execute(conn, query='SELECT context')
        self.assertEqual(result['rows'], [{'role': 'sl_mcp_connect', 'organ_ids': ''}])
        self.assert_clean(conn)

    def test_session_changes_are_cleared_after_both_request_paths(self):
        for login in (None, 'hezhou'):
            with self.subTest(login=login):
                conn = FakeConnection()
                result, pool = self.execute(conn, login, 'SELECT contaminate_session()')
                self.assertTrue(result['ok'])
                self.assert_clean(conn)
                self.assertEqual(pool.returned, [(conn, False)])

    def test_no_identity_query_failure_also_cleans_context(self):
        conn = FakeConnection(query_error=psycopg2.errors.SyntaxError('invalid query'))
        result, pool = self.execute(conn)
        self.assertFalse(result['ok'])
        self.assertEqual(self.queries(conn)[-2:], self.cleanup_queries())
        self.assert_clean(conn)
        self.assertEqual(pool.returned, [(conn, False)])

    def test_checkout_cleanup_failure_discards_without_business_query(self):
        for conn in (FakeConnection(reset_error_at=1),
                     FakeConnection(organ_reset_error=True)):
            with self.subTest(conn=conn):
                result, pool = self.execute(conn, 'hezhou')
                self.assertFalse(result['ok'])
                self.assertEqual(pool.get_count, 1)
                self.assertEqual(pool.returned, [(conn, True)])
                self.assertNotIn(('execute', server.ORGAN_IDS_SQL, ('hezhou',)),
                                 self.queries(conn))
                self.assertNotIn(('execute', 'SELECT 1 AS value', None),
                                 self.queries(conn))

    def test_checkin_cleanup_failure_discards_after_success(self):
        for login in (None, 'hezhou'):
            with self.subTest(login=login):
                conn = FakeConnection(reset_error_at=2)
                result, pool = self.execute(conn, login)
                self.assertTrue(result['ok'])
                self.assertEqual(pool.returned, [(conn, True)])


if __name__ == '__main__':
    unittest.main()