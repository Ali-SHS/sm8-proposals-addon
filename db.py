"""Database layer — psycopg2 connection + small helpers (dict rows)."""
import os
import contextlib
import psycopg2
import psycopg2.extras

import config


@contextlib.contextmanager
def get_conn():
    conn = psycopg2.connect(
        host=config.DB['host'], port=config.DB['port'],
        dbname=config.DB['dbname'], user=config.DB['user'],
        password=config.DB['password'],
    )
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextlib.contextmanager
def cursor(conn=None):
    if conn is not None:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
        return
    with get_conn() as c:
        with c.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur


def init_schema():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'schema.sql')) as f:
        sql = f.read()
    with get_conn() as c, c.cursor() as cur:
        cur.execute(sql)
