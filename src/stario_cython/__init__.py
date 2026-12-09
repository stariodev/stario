"""Compiled HTTP core for Stario: llhttp and nghttp2 behind one asyncio protocol.

Import the public types from ``stario`` (``stario.http.*``). This package is
the implementation; ``stario.serve()`` is the only server entry point.
"""

# The extensions import stario's modules at init. `import stario` itself is
# cheap (every name in it loads on first use) and keeps that order fixed.
import stario  # noqa: F401
