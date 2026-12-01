"""deployc -- a deployment configuration compiler.

Layered inputs: a base template, an optional previous template snapshot, and
per-environment overlays.  Renders are compiled into content-addressed
artifacts; releases deploy artifacts to a target that recomputes and returns
its own configuration hash on readback.
"""

__version__ = "1.0.0"
