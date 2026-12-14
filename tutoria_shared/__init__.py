"""Code shared by tutoria-api and tutoria-worker.

Canonical copy: tutoria-api/tutoria_shared. Edit it THERE, then run
`python scripts/sync_shared.py` in tutoria-api: it rewrites MANIFEST.json and copies the
package into tutoria-worker, whose tests check the copy against that manifest.
The services import these modules through their old paths (app.models.user, ...), which are
alias shims for the modules here.
"""
