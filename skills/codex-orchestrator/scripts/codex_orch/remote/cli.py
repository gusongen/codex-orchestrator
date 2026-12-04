"""CLI arguments for lightweight remote submission."""

from pathlib import Path


def add_submit_arguments(parser):
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--cmd")
    source.add_argument("--cmd-file", type=Path)
    for flag in ("from-job", "image"):
        parser.add_argument(f"--{flag}")
    parser.add_argument("--cwd", help="Use an existing absolute directory on the remote host.")
    for flag in ("priority", "max-minutes"):
        parser.add_argument(f"--{flag}", type=int)
    for flag in ("env", "depends-on", "done-marker"):
        parser.add_argument(f"--{flag}", action="append", default=[])
    parser.add_argument("--tags", action="extend", type=lambda value: value.split(","), default=[],
                        help="Require all comma-separated tags. Repeat to add more tags.")
    parser.add_argument("--item", dest="items", action="append", default=[],
                        help="Create one task for this value. Repeat to add more items.")
    parser.add_argument("--items", action="extend", type=lambda value: value.split(","),
                        help="Create one task per comma-separated value.")
    parser.add_argument("--allow-off-limits", action="store_true",
                        help="Permit placement on hosts marked off_limits for these tasks.")
    for flag in ("server-dry-run", "with-all-mounts", "sync", "caffeinate"):
        parser.add_argument(f"--{flag}", action="store_true")


def main(argv=None):
    from .controller import main as dispatch_main

    return dispatch_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
