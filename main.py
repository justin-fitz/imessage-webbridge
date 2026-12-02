import argparse
import os
import sys
import time

import uvicorn

from app_core import AppCore
from config import load_config
from web_server import create_app


LOG_ROTATE_BYTES = 20 * 1024 * 1024
LOG_KEEP = 3


def _rotate_log(path: str, fd: int) -> None:
    """Start a new log file once this one is big, keeping LOG_KEEP old ones.

    launchd opened the log and handed it to us as `fd`; renaming the file
    alone would leave us writing into the renamed one, so point `fd` at a
    fresh file afterwards. Only done when `fd` really is that file."""
    try:
        st = os.stat(path)
        if st.st_size < LOG_ROTATE_BYTES or os.fstat(fd).st_ino != st.st_ino:
            return
        for i in range(LOG_KEEP - 1, 0, -1):
            if os.path.exists(f"{path}.{i}"):
                os.replace(f"{path}.{i}", f"{path}.{i + 1}")
        os.replace(path, f"{path}.1")
        new = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.dup2(new, fd)
        os.close(new)
    except OSError:
        pass


class _Stamped:
    """Prefixes every line written to a stream with the local date and time,
    so "when did that happen" can be read off the log."""

    def __init__(self, stream):
        self._stream = stream
        self._at_line_start = True

    def write(self, text: str) -> int:
        if not text:
            return 0
        out = []
        for piece in text.splitlines(keepends=True):
            if self._at_line_start:
                out.append(time.strftime("%Y-%m-%d %H:%M:%S "))
            out.append(piece)
            self._at_line_start = piece.endswith("\n")
        self._stream.write("".join(out))
        return len(text)

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _uvicorn_log_config() -> dict:
    import copy
    cfg = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    cfg["formatters"]["default"]["fmt"] = "%(asctime)s %(levelprefix)s %(message)s"
    cfg["formatters"]["access"]["fmt"] = '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'
    for name in ("default", "access"):
        cfg["formatters"][name]["datefmt"] = "%Y-%m-%d %H:%M:%S"
    return cfg


def main():
    parser = argparse.ArgumentParser(description="iMessage Web Gateway")
    parser.add_argument("--config", default="config.yaml", help="Path to config file")
    args = parser.parse_args()

    # Everything the bridge writes (logins, logs, uploads, converted photos) is
    # private: create it readable by this account only, and close up what an
    # earlier version left world-readable.
    os.umask(0o077)
    config = load_config(args.config)
    here = os.path.dirname(os.path.abspath(__file__))
    for d in ("db", "logs"):
        d = os.path.join(here, d)
        try:
            os.chmod(d, 0o700)
            for name in os.listdir(d):
                if os.path.isfile(os.path.join(d, name)):
                    os.chmod(os.path.join(d, name), 0o600)
        except OSError:
            pass
    _rotate_log(os.path.join(here, "logs", "stdout.log"), 1)
    _rotate_log(os.path.join(here, "logs", "stderr.log"), 2)
    sys.stdout = _Stamped(sys.stdout)
    core = AppCore(config)
    app = create_app(core)
    uvicorn.run(app, host=config.web.host, port=config.web.port, log_level="info", log_config=_uvicorn_log_config())


if __name__ == "__main__":
    main()
