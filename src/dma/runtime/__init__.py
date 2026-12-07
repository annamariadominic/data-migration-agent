"""Spark runtime shared by the app and every generated package.

Vendored into generated packages as `dma_runtime`, so it imports only pyspark, delta-spark's
Python helper and the standard library, and uses relative imports between its own modules.
"""

VERSION = "0.1.0"
