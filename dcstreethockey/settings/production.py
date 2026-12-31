from .base import *
from .aws_settings import *
import dj_database_url

DEBUG = False

DATABASES = {"default": dj_database_url.config()}
# Reuse a small pool of database connections instead of opening a new one for
# every request. Under ASGI every request runs in its own thread, so Django's
# persistent connections (CONN_MAX_AGE) would never be reused; without a pool
# each request (and Render's health check every few seconds) paid for a new
# TLS connection and login on a database with a tenth of a CPU. On 31 Dec 2026
# a burst of requests opened dozens of connections at once, the database ran
# out of CPU and refused connections, and the site was down for about five
# minutes. The pool caps how many queries run at once: requests beyond that
# wait up to POOL_TIMEOUT seconds for a free connection. CONN_MAX_AGE must stay
# 0 with a pool. CONN_HEALTH_CHECKS makes the pool test a connection before
# handing it out, so connections the database dropped are replaced.
DATABASES["default"]["CONN_MAX_AGE"] = 0
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True
DATABASES["default"].setdefault("OPTIONS", {})["pool"] = {
    "min_size": 2,
    "max_size": 6,
    "timeout": 15,
}
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_SSL_REDIRECT = True

# Static files: WhiteNoise's compressed manifest storage content-hashes
# filenames for long-term browser caching AND precompresses assets to gzip +
# brotli at collectstatic time, so CSS/JS are served compressed. This cuts
# outbound bandwidth (now metered in 1GB increments on Render's Hobby plan).
# Media (user-uploaded) files continue to use the S3 backend from aws_settings.
STORAGES = {
    "default": {"BACKEND": "storages.backends.s3boto3.S3Boto3Storage"},
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"
    },
}
