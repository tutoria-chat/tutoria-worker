"""Moved to tutoria_shared.models.student (tutoria_shared: canonical in tutoria-api, copied into tutoria-worker
by tutoria-api/scripts/sync_shared.py). This name is an alias of that module."""
import sys

from tutoria_shared.models import student as _shared

sys.modules[__name__] = _shared
