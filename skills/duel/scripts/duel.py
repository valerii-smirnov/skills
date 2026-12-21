"""File-based coordinator entry point. Emit exactly one JSON receipt."""

import argparse
import json
import sys
from pathlib import Path

from duel_core.flow import advance, read_object
from duel_core.orca import Orca, OrcaError
from duel_core.store import Conflict, Store
from duel_core.superpowers import ReleaseUnavailable


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("Expected ACTION --state-dir DIR [--id ID] [--input FILE]")


def main(argv):
    if argv in (["--help"], ["-h"]):
        print(json.dumps(dict(status="help", next_action="release",
                              usage="duel.py ACTION --state-dir DIR [--id ID] [--input FILE]")))
        return 0
    parser = Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("action")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--id")
    parser.add_argument("--input", type=Path)
    try:
        args = parser.parse_args(argv)
        data = read_object(args.input) if args.input else {}
        if "action" in data or "id" in data:
            raise ValueError("Specify action and local ID only on the command line")
        result = advance(Store(args.state_dir), args.id, dict(data, action=args.action), {"orca": Orca()})
        code = 0
    except (ReleaseUnavailable, OrcaError) as error:
        result = dict(status="unavailable", error=str(error), next_action="inspect")
        code = 1
    except (Conflict, ValueError) as error:
        result = dict(status="invalid", error=str(error), next_action="review_input")
        code = 2
    except (KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        result = dict(status="invalid", error="Check required fields and types", next_action="review_input")
        code = 2
    except OSError:
        result = dict(status="unavailable", error="Check local files and permissions", next_action="inspect")
        code = 1
    print(json.dumps(result, allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
