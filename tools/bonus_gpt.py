"""Compatibility entry point. The packaged client is shared by web and CLI."""
import sys
from bonus_agent.mcp import session_host

if __name__ == "__main__":
    session_host.main()
else:
    sys.modules[__name__] = session_host
