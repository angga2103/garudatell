from flask import request
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_caching import Cache
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address


def get_real_client_ip():
    """Ambil IP asli klien dari header Cloudflare jika request datang lewat cloudflared lokal."""
    try:
        remote = request.remote_addr or ''
        if remote in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
            cf_ip = (request.headers.get('CF-Connecting-IP') or '').strip()
            if cf_ip:
                return cf_ip
            xff = (request.headers.get('X-Forwarded-For') or '').strip()
            if xff:
                return xff.split(',')[0].strip()
    except RuntimeError:
        pass
    return get_remote_address()


db = SQLAlchemy()
migrate = Migrate()
cache = Cache()
csrf = CSRFProtect()
limiter = Limiter(key_func=get_real_client_ip, default_limits=["1000 per day", "200 per hour"])
