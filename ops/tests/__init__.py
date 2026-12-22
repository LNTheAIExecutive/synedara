import sys
from pathlib import Path

# The CLI package lives in ops/ and is imported as `synedara_cli`, as ops/synedara does.
_OPS = str(Path(__file__).resolve().parents[1])
if _OPS not in sys.path:
    sys.path.insert(0, _OPS)
