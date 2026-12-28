"""Health check page for Render and the post-deploy check.

Render calls this page while it starts a new deploy and keeps the old version
serving until it answers 200, so a deploy that comes up broken never takes
over. It also calls it every few seconds afterwards. The post-deploy check
(scripts/post_deploy_check.py) reads ``commit`` to tell when Render has put a
new commit live.

The page runs one tiny query, so it also fails when the site can't reach its
database. It never shows the error itself; the traceback goes to the log.
"""

import logging
import os

from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

logger = logging.getLogger(__name__)


@never_cache
@require_safe
def healthz(request):
    # Render sets RENDER_GIT_COMMIT to the commit the running deploy was built
    # from. The repository is public, so showing it gives nothing away.
    payload = {"commit": os.environ.get("RENDER_GIT_COMMIT", "")}
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        logger.exception("Health check failed: the database did not answer")
        payload.update(status="error", database="unavailable")
        return JsonResponse(payload, status=503)
    payload.update(status="ok", database="ok")
    return JsonResponse(payload)
