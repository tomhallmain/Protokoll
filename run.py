import sys

from src.Protokoll.utils.liboqs_prereqs import require_liboqs_or_build_tools

if __name__ == "__main__":
    require_liboqs_or_build_tools()

if "--smoke-test" in sys.argv[1:]:
    # Before any other app import: modules resolve their paths as they load.
    from src.Protokoll.utils.smoke_test import isolate_environment
    isolate_environment()

if __name__ == "__main__" and "--mcp" in sys.argv[1:]:
    # Without the GUI: src.Protokoll.main imports PyQt6.
    from src.Protokoll.mcp_server.launch import main as serve_mcp
    sys.exit(serve_mcp())

from src.Protokoll.main import main

if __name__ == "__main__":
    main()
