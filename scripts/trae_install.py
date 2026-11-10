"""Install only this independent board's TRAE Hooks and optional native extension."""
import argparse
import json
from pathlib import Path
import sys
sys.dont_write_bytecode=True
import trae_integration


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace',type=Path,required=True)
    parser.add_argument('--scope',choices=['user','project','both'],default='user')
    parser.add_argument('--native-channel',action='store_true')
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args(argv)
    try:
        value=trae_integration.hook_plan(args.workspace,Path.home()/'.codex/session-board-ui',
            scope=args.scope,native_channel=args.native_channel)
        print(json.dumps(trae_integration.install_hooks(value) if args.apply else value,ensure_ascii=False,indent=2))
        return 0
    except Exception as exc:
        print(str(exc),file=sys.stderr);return 1


if __name__=='__main__':sys.exit(main())
