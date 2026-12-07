"""``python -m blendhouse.pgserver [--config blendhouse.json] [--host 127.0.0.1] [--port 5433]``"""

import argparse
import logging
import sys


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blendhouse.pgserver",
                                     description="blendhouse's tables over the PostgreSQL protocol, for any SQL client.")
    parser.add_argument("--config", help="blendhouse.json (default: BLENDHOUSE_CONFIG, else ./blendhouse.json)")
    parser.add_argument("--host", help="address to listen on (default 127.0.0.1; pg_server.host)")
    parser.add_argument("--port", type=int, help="port (default 5433; pg_server.port)")
    parser.add_argument("--database", help="the database name clients connect to (default blendhouse)")
    parser.add_argument("--allow-saved-tables", action="store_true", default=None,
                        help="CREATE / DROP / ALTER / COMMENT ON VIEW from SQL clients save tables into blendhouse.json "
                             "(pg_server.allow_saved_tables)")
    parser.add_argument("-v", "--verbose", nargs="?", const="info", help="log what each query does (info / debug)")
    args = parser.parse_args(argv)

    from blendhouse import DuckAPI
    from blendhouse.pgserver import PGServer

    duck = DuckAPI(verbose=args.verbose)
    if args.verbose is None:
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        logging.getLogger("blendhouse").setLevel(logging.WARNING)
        logging.getLogger("blendhouse.pgserver").setLevel(logging.INFO)
    duck.auto_register(config_path=args.config, on_error="warn")
    try:
        server = PGServer.from_config(duck, args.config or getattr(duck, "_config_path", None),
                                      host=args.host, port=args.port, database=args.database,
                                      allow_saved_tables=args.allow_saved_tables)
    except ValueError as exc:
        print(f"blendhouse: {exc}", file=sys.stderr)
        return 2
    print(f"blendhouse: PostgreSQL clients connect to {server.host}:{server.port}, database {server.database}"
          f"{' (password required)' if server.password_check else ' (no password: this machine only)'}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
