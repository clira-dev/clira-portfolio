"""Application settings — intentionally weak for security-audit demo."""

DEBUG = True
HOST = "0.0.0.0"
PORT = 8080

CORS_ORIGINS = ["*"]
SESSION_COOKIE_SECURE = False
SESSION_COOKIE_HTTPONLY = False

ssl_verify = False
use_ssl = False

JWT_SECRET = "changeme"
API_KEY = "hardcoded-demo-key-abcdef12"
