"""Command-line entry for the offline wave-energy exercise."""
import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .audit import audit
from .demo import demo
from .service import failure, show, trim_query, write
from .store import connect, initialize
from .values import dump, parse


COMMANDS = {'joint': ('create', 'step', 'trim-open', 'trim-move', 'trim-close',
                      'trim-query', 'show'),
            'float': ('create', 'step', 'resume', 'show'),
            'hydraulic': ('create', 'step', 'fault', 'repair', 'show'),
            'bus': ('create', 'step', 'rearm', 'show'),
            'trim': ('open', 'move', 'close', 'query', 'show')}


def dispatch(db, command, *, data=None, scene=None, request=None, tick=None):
    if command == 'init':
        return dict(ok=True, schema_version=db.execute('PRAGMA user_version').fetchone()[0])
    if command == 'demo':
        return demo(dispatch, db)
    if command == 'audit':
        return audit(db, scene)
    if command in ('joint trim-query', 'trim query'):
        db.execute('BEGIN')
        try:
            return trim_query(db, data)
        finally:
            db.rollback()
    mode, action = command.split()
    if action == 'show':
        db.execute('BEGIN')
        try:
            return show(db, mode, scene, request, tick)
        finally:
            db.rollback()
    return write(db, command, data)


def parser():
    root = argparse.ArgumentParser(description='潮簧 · 离线波浪能教学演练器')
    root.add_argument('--db', help='SQLite database path')
    groups = root.add_subparsers(dest='group', required=True)
    for key in ('init', 'audit', 'demo'):
        leaf = groups.add_parser(key)
        leaf.add_argument('--db', default=argparse.SUPPRESS)
        if key == 'audit':
            leaf.add_argument('scene', nargs='?')
    for group, actions in COMMANDS.items():
        branch = groups.add_parser(group)
        branch.add_argument('--db', default=argparse.SUPPRESS)
        verbs = branch.add_subparsers(dest='action', required=True)
        for action in actions:
            leaf = verbs.add_parser(action)
            leaf.add_argument('--db', default=argparse.SUPPRESS)
            if action == 'show':
                leaf.add_argument('scene')
                leaf.add_argument('--request')
                leaf.add_argument('--tick', type=int)
            else:
                leaf.add_argument('--input', required=True, type=Path)
    return root


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    if not args.db:
        cli.error('--db is required')
    command = args.group
    if hasattr(args, 'action'):
        command += f' {args.action}'
    try:
        data = parse(args.input.read_text(encoding='utf-8')) if hasattr(args, 'input') else None
    except (OSError, ValueError) as error:
        result = failure('INPUT_ERROR', detail=str(error))
    else:
        try:
            with closing(connect(args.db)) as db:
                initialize(db)
                result = dispatch(db, command, data=data, scene=getattr(args, 'scene', None),
                                  request=getattr(args, 'request', None), tick=getattr(args, 'tick', None))
        except sqlite3.Error as error:
            result = failure('STORAGE_ERROR', detail=str(error))
    print(dump(result))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
