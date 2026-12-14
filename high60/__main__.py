"""High60 CLI. Push checks are read-only and don't receive secrets."""
import sys


def main(mode):
    if mode == "smoke":
        from .smoke import smoke
        smoke()
    elif mode in {"scheduled", "preview", "send"}:
        from .report import run
        run(mode)
    else:
        raise SystemExit("Use preview, send, scheduled or smoke")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "preview")
