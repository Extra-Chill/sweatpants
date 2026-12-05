import sys
from pathlib import Path

# The module is loaded as loose files by the daemon, not as a package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
