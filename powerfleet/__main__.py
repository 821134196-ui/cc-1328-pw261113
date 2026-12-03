"""支持 ``python3 -m powerfleet`` 调用 CLI。"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
