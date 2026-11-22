"""Small, in-memory loopback board for Codex hook events."""
from pathlib import Path
import sys
from service_runtime import capture_runtime
RUNTIME = capture_runtime(Path(__file__).resolve().parents[1])
if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(1, str(Path(__file__).resolve().parents[1]))  # tatai/ sits beside scripts/ in a checkout and in a release
from tatai import paths
from tatai.web.app import serve
import tatai.web.routes
RUNTIME['data_dir'] = str(paths.DATA_DIR.resolve())
tatai.web.routes.RUNTIME = RUNTIME


def main():
    serve()


if __name__ == '__main__':
    main()
