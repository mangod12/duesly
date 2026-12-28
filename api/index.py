"""Vercel entry point: the same WSGI app, exposed as `app`."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from duesly.wsgi import application as app  # noqa: E402
