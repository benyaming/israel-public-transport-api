"""API key management CLI: ``python -m israel_transport_api.keys {create,list,revoke,stats}``."""
import argparse
import sys

import psycopg

from israel_transport_api.auth import sql
from israel_transport_api.auth.store import ANONYMOUS_KEY_ID, generate_key, hash_key, key_display_prefix

ANONYMOUS_NAME = '(anonymous)'
RESERVED_NAMES = ('anonymous', ANONYMOUS_NAME)


def is_anonymous_name(name: str) -> bool:
    return name in RESERVED_NAMES


def format_table(headers: list[str], rows: list[list]) -> str:
    cells = [[('' if c is None else str(c)) for c in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in cells)) if cells else len(h) for i, h in enumerate(headers)]
    lines = ['  '.join(h.ljust(w) for h, w in zip(headers, widths)).rstrip()]
    lines.append('  '.join('-' * w for w in widths))
    lines += ['  '.join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in cells]
    return '\n'.join(lines)


def _ts(value) -> str:
    return value.strftime('%Y-%m-%d %H:%M') if value else '-'


def cmd_create(conn, name: str) -> int:
    if is_anonymous_name(name):
        print(f'{name!r} is reserved for unauthenticated traffic', file=sys.stderr)
        return 1
    key = generate_key()
    try:
        conn.execute(sql.INSERT_KEY, (name, hash_key(key), key_display_prefix(key)))
    except psycopg.errors.UniqueViolation:
        print(f'An active key named {name!r} already exists', file=sys.stderr)
        return 1
    print(f'Created key {name!r} (prefix {key_display_prefix(key)})')
    print('Store it now, it is shown only once:')
    print(key)
    return 0


def cmd_list(conn) -> int:
    rows = []
    for name, prefix, created, last_used, revoked in conn.execute(sql.LIST_KEYS).fetchall():
        status = f'revoked {_ts(revoked)}' if revoked else 'active'
        rows.append([name, prefix, _ts(created), _ts(last_used), status])
    print(format_table(['name', 'prefix', 'created', 'last used', 'status'], rows))
    return 0


def cmd_revoke(conn, name: str) -> int:
    if conn.execute(sql.REVOKE_KEY, (name,)).fetchone() is None:
        print(f'No active key named {name!r}', file=sys.stderr)
        return 1
    print(f'Revoked key {name!r}')
    return 0


def stats_overview(conn, days: int) -> str:
    keys = {k[0]: k for k in conn.execute(sql.KEYS_FOR_STATS).fetchall()}
    usage = {r[0]: r for r in conn.execute(sql.STATS, {'n': days}).fetchall()}
    rows = []
    for key_id in sorted(set(keys) | set(usage)):
        _, name, prefix, revoked, last_used = keys.get(key_id, (ANONYMOUS_KEY_ID, ANONYMOUS_NAME, '', None, None))
        _, today, d7, dn, errors, last_at, clients = usage.get(key_id, (key_id, 0, 0, 0, 0, None, []))
        if key_id == ANONYMOUS_KEY_ID:
            status, last_used = '-', last_at
        else:
            status = 'revoked' if revoked else 'active'
            # last_used_at moves with every counted call; usage last_at is a cross-check.
            last_used = max((x for x in (last_used, last_at) if x), default=None)
        rows.append([
            name, prefix, status, today or 0, d7 or 0, dn or 0, errors or 0,
            _ts(last_used), ','.join(clients or []),
        ])
    return format_table(
        ['name', 'prefix', 'status', 'today', '7d', f'{days}d', f'errors {days}d', 'last used', 'clients'], rows)


def _key_ids_for_name(conn, name: str) -> list[int]:
    if is_anonymous_name(name):
        return [ANONYMOUS_KEY_ID]
    return [r[0] for r in conn.execute(sql.KEYS_FOR_STATS).fetchall() if r[1] == name]


def stats_breakdown(conn, name: str, days: int) -> str:
    ids = _key_ids_for_name(conn, name)
    rows = [
        [channel, endpoint, client, auth_via, today, d7, dn, errors, _ts(last_at)]
        for channel, endpoint, client, auth_via, today, d7, dn, errors, last_at
        in conn.execute(sql.STATS_BY_NAME, {'ids': ids, 'n': days}).fetchall()
    ]
    return format_table(
        ['channel', 'endpoint', 'client', 'auth', 'today', '7d', f'{days}d', 'errors', 'last at'], rows)


def stats_daily(conn, name: str, days: int) -> str:
    ids = _key_ids_for_name(conn, name)
    rows = [
        [day.isoformat(), calls, errors, top]
        for day, calls, errors, top in conn.execute(sql.STATS_DAILY, (ids, days)).fetchall()
    ]
    return format_table(['day', 'calls', 'errors', 'top endpoint'], rows)


def cmd_stats(conn, name: str | None, days: int | None, daily: bool) -> int:
    if daily and not name:
        print('--daily needs a key NAME', file=sys.stderr)
        return 2
    if daily:
        print(stats_daily(conn, name, 14 if days is None else days))
    elif name:
        print(stats_breakdown(conn, name, 30 if days is None else days))
    else:
        print(stats_overview(conn, 30 if days is None else days))
    return 0


def positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f'{value!r} is not an integer')
    if n <= 0:
        raise argparse.ArgumentTypeError('must be a positive number of days')
    return n


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m israel_transport_api.keys', description='Manage API keys')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('create', help='create a key (printed once)')
    p.add_argument('name')
    sub.add_parser('list', help='list keys')
    p = sub.add_parser('revoke', help='revoke the active key with this name')
    p.add_argument('name')
    p = sub.add_parser('stats', help='usage per key, or per endpoint/client for NAME')
    p.add_argument('name', nargs='?', help="key name ('anonymous' for unauthenticated traffic)")
    p.add_argument('--days', type=positive_int, default=None, help='window in Israel-local days (default 30; 14 with --daily)')
    p.add_argument('--daily', action='store_true', help='one row per day (needs NAME)')
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Imported late so --help works without the service environment configured.
    from israel_transport_api.config import env
    with psycopg.connect(env.DB_DSN, autocommit=True) as conn:
        # Timestamps print in the same zone the usage days are counted in.
        conn.execute("SET TIME ZONE 'Asia/Jerusalem'")
        conn.execute(sql.DDL)
        if args.command == 'create':
            return cmd_create(conn, args.name)
        if args.command == 'list':
            return cmd_list(conn)
        if args.command == 'revoke':
            return cmd_revoke(conn, args.name)
        return cmd_stats(conn, args.name, args.days, args.daily)


if __name__ == '__main__':
    sys.exit(main())
