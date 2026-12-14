"""Moved to tutoria_shared.models.university_course_type_model (tutoria_shared: canonical in tutoria-api, copied into tutoria-worker
by tutoria-api/scripts/sync_shared.py). This name is an alias of that module."""
import sys

from tutoria_shared.models import university_course_type_model as _shared

sys.modules[__name__] = _shared
