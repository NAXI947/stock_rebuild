"""Packaged entry point for HermesQmtConsole.exe.

  HermesQmtConsole.exe                      -> console window (positions sync + trading link)
  HermesQmtConsole.exe --worker pos-sync .. -> tools/qmt_pos_sftp_sync.py
  HermesQmtConsole.exe --worker relay ..    -> qmt_bridge/pending_relay.py
  HermesQmtConsole.exe --check              -> environment self-check (window)
  HermesQmtConsole.exe --version
"""
import sys

from .version import VERSION


def _redirect(argv):
    """Windowed builds have no stdout: send prints to --log <file> when given."""
    if "--log" in argv:
        i = argv.index("--log")
        path = argv[i + 1]
        del argv[i:i + 2]
        if sys.stdout is None or sys.stderr is None or getattr(sys, "frozen", False):
            fp = open(path, "a", encoding="utf-8", buffering=1)
            sys.stdout = sys.stderr = fp
    elif sys.stdout is None:
        import os
        sys.stdout = sys.stderr = open(os.devnull, "w")
    return argv


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--version"]:
        print(VERSION)
        return 0
    if argv[:1] == ["--worker"]:
        kind, rest = argv[1], _redirect(argv[2:])
        if kind == "relay":
            from . import pending_relay
            sys.argv = ["pending_relay"] + rest
            return pending_relay.main() or 0
        if kind == "pos-sync":
            from tools import qmt_pos_sftp_sync
            sys.argv = ["qmt_pos_sftp_sync"] + rest
            return qmt_pos_sftp_sync.main() or 0
        raise SystemExit("unknown worker: " + kind)
    if argv[:1] == ["--check"]:
        from .self_check import show
        return show()
    from . import sync_panel
    sys.argv = ["HermesQmtConsole"] + argv
    return sync_panel.main() or 0


if __name__ == "__main__":
    raise SystemExit(main())
