#!/usr/bin/env python
"""
Xuat toan bo database FDSS_DB (SQL Server) ra file SQL.

Cach dung (chay trong thu muc FDSS_Project, activate venv truoc):
  python export_sql.py                      -> FDSS_DB_export.sql (DDL + du lieu)
  python export_sql.py --out file.sql       -> ten file tuy chon
  python export_sql.py --data-only          -> chi du lieu
  python export_sql.py --schema-only        -> chi cau truc

Tu chon tham so ket noi (neu khac mac dinh):
  --server localhost,1433 --database FDSS_DB --user sa --password 123
"""
import argparse
import os
import sys
from datetime import datetime, date, time, timedelta

import pyodbc

SERVER = os.environ.get('FDSS_SQL_SERVER', 'localhost,1433')
DATABASE = os.environ.get('FDSS_SQL_DATABASE', 'FDSS_DB')
USER = os.environ.get('FDSS_SQL_USER', 'sa')
PASSWORD = os.environ.get('FDSS_SQL_PASSWORD', '123')
DRIVER = 'ODBC Driver 17 for SQL Server'

# pyodbc khong doc duoc kieu datetimeoffset (ODBC type -155) -> phai ep ve chuoi.
DATEOFFSET_TYPES = {'datetimeoffset'}


def get_connection():
    conn_str = (
        f'DRIVER={{{DRIVER}}};'
        f'SERVER={SERVER};'
        f'DATABASE={DATABASE};'
        f'UID={USER};'
        f'PWD={PASSWORD};'
        'TrustServerCertificate=yes;'
    )
    return pyodbc.connect(conn_str)


def esc(value):
    """Escape gia tri de chen vao cau lenh INSERT."""
    if value is None:
        return 'NULL'
    if isinstance(value, bool):
        return '1' if value else '0'
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, bytes):
        return '0x' + value.hex()
    if isinstance(value, datetime):
        return "N'" + value.isoformat() + "'"
    if isinstance(value, date):
        return "N'" + value.isoformat() + "'"
    if isinstance(value, timedelta):
        return f"'{value.total_seconds()}'"
    return "N'" + str(value).replace("'", "''") + "'"


def _q(text):
    """Escape dau nhay don cho dynamic SQL (EXECUTEC)."""
    return str(text).replace("'", "''")


def get_tables(cur):
    cur.execute("""
        SELECT TABLE_SCHEMA, TABLE_NAME
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_TYPE = 'BASE TABLE'
          AND TABLE_NAME NOT LIKE 'sysdiagrams%'
        ORDER BY TABLE_SCHEMA, TABLE_NAME
    """)
    return cur.fetchall()


def get_columns(cur, schema, table):
    cur.execute("""
        SELECT c.COLUMN_NAME, c.DATA_TYPE, c.CHARACTER_MAXIMUM_LENGTH,
               c.NUMERIC_PRECISION, c.NUMERIC_SCALE, c.IS_NULLABLE,
               c.COLUMN_DEFAULT
        FROM INFORMATION_SCHEMA.COLUMNS c
        WHERE c.TABLE_SCHEMA = ? AND c.TABLE_NAME = ?
        ORDER BY c.ORDINAL_POSITION
    """, schema, table)
    return cur.fetchall()


def get_identity_columns(cur, schema, table):
    cur.execute("""
        SELECT c.name
        FROM sys.columns c
        JOIN sys.tables t ON t.object_id = c.object_id
        JOIN sys.schemas s ON s.schema_id = t.schema_id
        WHERE s.name = ? AND t.name = ? AND c.is_identity = 1
    """, schema, table)
    return {r[0] for r in cur.fetchall()}


def get_constraints(cur, schema, table):
    """
    Primary key / UNIQUE constraint va CHECK constraint.
    Luu y: OBJECT_DEFINITION cua check constraint CHI tra ve bieu thuc
    (vd: "(isjson([x])=(1))"), nen can them tu khoa "CHECK" vao truoc.
    FK duoc tach rieng va them sau khi da co du lieu.
    """
    out = []
    cur.execute("""
        SELECT kc.name,
               CAST(OBJECT_DEFINITION(kc.object_id) AS nvarchar(max))
        FROM sys.key_constraints kc
        JOIN sys.tables t ON t.object_id = kc.parent_object_id
        JOIN sys.schemas s ON s.schema_id = t.schema_id
        WHERE s.name = ? AND t.name = ?
    """, schema, table)
    for name, definition in cur.fetchall():
        out.append((name, definition))
    cur.execute("""
        SELECT cc.name,
               CAST(OBJECT_DEFINITION(cc.object_id) AS nvarchar(max))
        FROM sys.check_constraints cc
        JOIN sys.tables t ON t.object_id = cc.parent_object_id
        JOIN sys.schemas s ON s.schema_id = t.schema_id
        WHERE s.name = ? AND t.name = ?
    """, schema, table)
    for name, definition in cur.fetchall():
        definition = (definition or '').strip()
        if definition and not definition.upper().startswith('CHECK'):
            definition = f'CHECK {definition}'
        out.append((name, definition))
    return out


def get_indexes(cur, schema, table):
    """
    Chi lay index thuong (NONCLUSTERED).
    Bo qua:
      - index phu sinh tu PK/UNIQUE constraint (da tao o phan constraint)
      - CLUSTERED index (SQL Server chi cho phep 1 clustered index/bang,
        va bang da co clustered index tu PK)
    """
    out = []
    cur.execute("""
        SELECT i.name, i.is_unique, i.type_desc, i.is_unique_constraint,
               c.name, ic.key_ordinal
        FROM sys.indexes i
        JOIN sys.tables t ON t.object_id = i.object_id
        JOIN sys.schemas s ON s.schema_id = t.schema_id
        JOIN sys.index_columns ic
          ON ic.object_id = i.object_id AND ic.index_id = i.index_id
        JOIN sys.columns c
          ON c.object_id = ic.object_id AND c.column_id = ic.column_id
        WHERE s.name = ? AND t.name = ?
          AND i.is_primary_key = 0
          AND i.is_unique_constraint = 0
          AND i.is_hypothetical = 0
          AND i.type <> 0
          AND i.type <> 1
        ORDER BY i.name, ic.key_ordinal
    """, schema, table)
    grouped = {}
    for name, uniq, tdesc, uniq_con, colname, _ordinal in cur.fetchall():
        g = grouped.setdefault(name, {'unique': uniq, 'type': tdesc, 'cols': []})
        g['cols'].append(colname)
    for name, g in grouped.items():
        cols = ', '.join(f'[{c}]' for c in g['cols'])
        # Thu tu dung: CREATE [UNIQUE] [NONCLUSTERED] INDEX
        parts = ['CREATE']
        if g['unique']:
            parts.append('UNIQUE')
        parts.append('NONCLUSTERED')
        parts.append(f'INDEX [{name}] ON [{schema}].[{table}] ({cols})')
        out.append((name, ' '.join(parts)))
    return out


def get_foreign_keys(cur, schema, table):
    cur.execute("""
        SELECT fk.name,
               CAST(OBJECT_DEFINITION(fk.object_id) AS nvarchar(max))
        FROM sys.foreign_keys fk
        JOIN sys.tables t ON t.object_id = fk.parent_object_id
        JOIN sys.schemas s ON s.schema_id = t.schema_id
        WHERE s.name = ? AND t.name = ?
    """, schema, table)
    return cur.fetchall()


def build_select(cur, schema, table, cols):
    """
    Tao cau lenh SELECT an toan cho pyodbc:
    - cot datetimeoffset -> CONVERT(nvarchar(50), col, 127)
    - cot ntext/image/text -> CONVERT(nvarchar(max), col)
    """
    parts = []
    for c in cols:
        name, dtype = c[0], c[1]
        if dtype in DATEOFFSET_TYPES:
            parts.append(f"CONVERT(nvarchar(50), [{name}], 127) AS [{name}]")
        elif dtype in ('text', 'ntext', 'image'):
            parts.append(f"CONVERT(nvarchar(max), [{name}]) AS [{name}]")
        else:
            parts.append(f"[{name}]")
    return f"SELECT {', '.join(parts)} FROM [{schema}].[{table}]"


def export(out_path, data_only=False, schema_only=False):
    conn = get_connection()
    cur = conn.cursor()
    lines = []
    w = lines.append

    w('-- ============================================================')
    w(f'-- {DATABASE} - Script xuat du lieu (schema + du lieu)')
    w(f'-- Thoi gian xuat: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}')
    w(f'-- Server: {SERVER}')
    w('-- ============================================================')
    w('SET NOCOUNT ON;')
    w('GO')
    w('')

    if not schema_only:
        w("-- Tao database neu chua co")
        w("IF DB_ID(N'FDSS_DB') IS NULL")
        w('BEGIN')
        w('    CREATE DATABASE [FDSS_DB];')
        w('END')
        w('GO')
        w('USE [FDSS_DB]')
        w('GO')
        w('')

    tables = get_tables(cur)

    # =============== PHAN DDL ===============
    if not data_only:
        w('-- ============================================================')
        w('-- CAU TRUC (DDL)')
        w('-- ============================================================')
        w('')
        w("IF OBJECT_ID(N'[dbo].[django_migrations]', N'U') IS NOT NULL")
        w('    DROP TABLE [dbo].[django_migrations]')
        w('GO')
        w('')

    for schema, table in tables:
        full = f'[{schema}].[{table}]'
        cols = get_columns(cur, schema, table)
        if not cols:
            continue
        identity_cols = get_identity_columns(cur, schema, table)

        if not data_only:
            w(f'-- ===== {schema}.{table} =====')
            col_defs = []
            for name, dtype, maxlen, prec, scale, nullable, default in cols:
                if dtype in ('nvarchar', 'nchar') and maxlen == -1:
                    typ = f'{dtype}(max)'
                elif dtype in ('nvarchar', 'nchar') and maxlen:
                    typ = f'{dtype}({maxlen})'
                elif dtype in ('varchar', 'char', 'varbinary', 'binary') and maxlen == -1:
                    typ = f'{dtype}(max)'
                elif dtype in ('varchar', 'char', 'varbinary', 'binary') and maxlen:
                    typ = f'{dtype}({maxlen})'
                elif dtype in ('decimal', 'numeric') and prec:
                    typ = f'{dtype}({prec},{scale})'
                else:
                    typ = dtype
                if name in identity_cols:
                    typ += ' IDENTITY(1,1)'
                col_defs.append(
                    f'    [{name}] {typ} '
                    f'{"NULL" if nullable == "YES" else "NOT NULL"}'
                    + (f' DEFAULT {default}' if default else '')
                )
            w(f"IF OBJECT_ID(N'{full}', N'U') IS NULL")
            w('BEGIN')
            w(f'CREATE TABLE {full} (')
            w(',\n'.join(col_defs))
            w(');')
            w('END')
            w('GO')

            for cname, cdef in get_constraints(cur, schema, table):
                if not cdef:
                    continue
                w(f"IF OBJECT_ID(N'[{schema}].[{cname}]', N'C') IS NULL")
                w('BEGIN')
                w(f'ALTER TABLE {full} ADD CONSTRAINT [{cname}] {cdef}')
                w('END')
                w('GO')

            for iname, idef in get_indexes(cur, schema, table):
                # CREATE INDEX phai la lenh duy nhat trong mot batch,
                # nen dung dynamic SQL de boc trong IF NOT EXISTS.
                w(f"IF NOT EXISTS (SELECT 1 FROM sys.indexes "
                  f"WHERE name = N'{iname}' AND object_id = OBJECT_ID(N'{full}'))")
                w(f"    EXEC(N'{_q(idef)}');")
                w('GO')
            w('')

        # =============== DU LIEU ===============
        cur.execute(f'SELECT COUNT(*) FROM {full}')
        count = cur.fetchone()[0]
        if count == 0:
            continue

        w(f'-- Du lieu {schema}.{table}: {count} dong')
        cur.execute(build_select(cur, schema, table, cols))
        col_names = [d[0] for d in cur.description]
        col_list = ', '.join(f'[{c}]' for c in col_names)
        if identity_cols:
            w(f'SET IDENTITY_INSERT {full} ON')
        for row in cur.fetchall():
            values = ', '.join(esc(v) for v in row)
            w(f'INSERT INTO {full} ({col_list}) VALUES ({values});')
        if identity_cols:
            w(f'SET IDENTITY_INSERT {full} OFF')
        w('GO')
        w('')

    # =============== KHOA NGOAI ===============
    if not data_only:
        w('-- ============================================================')
        w('-- KHOA NGOAI (FOREIGN KEY) - them sau khi da co du lieu')
        w('-- ============================================================')
        w('')
        for schema, table in tables:
            full = f'[{schema}].[{table}]'
            for cname, cdef in get_foreign_keys(cur, schema, table):
                if not cdef:
                    continue
                w(f"IF OBJECT_ID(N'[{schema}].[{cname}]', N'C') IS NULL")
                w('BEGIN')
                w(f'ALTER TABLE {full} ADD CONSTRAINT [{cname}] {cdef}')
                w('END')
                w('GO')
        w('')

    conn.close()

    with open(out_path, 'w', encoding='utf-8-sig', newline='\n') as f:
        f.write('\n'.join(lines))

    return out_path, len(lines), len(tables)


def main():
    global SERVER, DATABASE, USER, PASSWORD

    parser = argparse.ArgumentParser(
        description='Xuat SQL Server database FDSS_DB ra file SQL')
    parser.add_argument('--out', default='FDSS_DB_export.sql', help='Ten file output')
    parser.add_argument('--data-only', action='store_true', help='Chi xuat du lieu')
    parser.add_argument('--schema-only', action='store_true', help='Chi xuat cau truc')
    parser.add_argument('--server', default=SERVER)
    parser.add_argument('--database', default=DATABASE)
    parser.add_argument('--user', default=USER)
    parser.add_argument('--password', default=PASSWORD)
    args = parser.parse_args()

    SERVER, DATABASE, USER, PASSWORD = (
        args.server, args.database, args.user, args.password)

    if args.data_only and args.schema_only:
        print('Khong the dung ca --data-only va --schema-only cung luc.',
              file=sys.stderr)
        sys.exit(1)

    print(f'Dang ket noi toi {SERVER} / {DATABASE} ...')
    try:
        out, nlines, ntables = export(
            args.out, args.data_only, args.schema_only)
    except Exception as exc:
        print(f'LOI: {exc}', file=sys.stderr)
        sys.exit(1)

    size = os.path.getsize(out)
    print(f'Da xuat thanh cong: {out}')
    print(f'  {ntables} bang | {nlines} dong | {size / 1024:.1f} KB')


if __name__ == '__main__':
    main()
