from flask import Flask, request
from app.extensions import db, migrate, cache, csrf, limiter
from dotenv import load_dotenv
from sqlalchemy import event, inspect
from sqlalchemy.engine import Engine
import os
import secrets
import logging
from logging.handlers import RotatingFileHandler

@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    """Mengaktifkan SQLite WAL (Write-Ahead Logging) mode & busy_timeout untuk mencegah database locked."""
    if hasattr(dbapi_connection, "cursor"):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA busy_timeout=10000;")
        except Exception:
            pass
        finally:
            cursor.close()

def create_app(test_config=None):
    app = Flask(__name__)
    basedir = os.path.abspath(os.path.dirname(__file__))
    root_dir = os.path.dirname(basedir)
    load_dotenv(os.path.join(root_dir, '.env'))

    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(basedir, 'garudatel.db')
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'pool_size': 10,
        'max_overflow': 20,
        'pool_timeout': 30,
        'pool_recycle': 1800
    }
    app.config['SECRET_KEY'] = os.getenv('SECRET_KEY') or secrets.token_hex(32)
    app.config['RATELIMIT_STORAGE_URI'] = os.getenv('RATELIMIT_STORAGE_URI', 'memory://')
    app.config['TEMPLATES_AUTO_RELOAD'] = True
    
    # Flask-Caching Configuration
    app.config['CACHE_TYPE'] = 'SimpleCache'
    app.config['CACHE_DEFAULT_TIMEOUT'] = 300
    app.config['CACHE_THRESHOLD'] = 1000

    if test_config:
        app.config.update(test_config)
    
    # In-memory SQLite uses StaticPool which does not accept pool_size/max_overflow/pool_timeout
    db_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
    if ':memory:' in db_uri or db_uri == 'sqlite://':
        app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {}
    
    cache.init_app(app)
    db.init_app(app)
    csrf.init_app(app)
    limiter.init_app(app)

    # Setup Structured Rotating File Logger
    log_dir = os.path.join(root_dir, 'storage', 'logs')
    os.makedirs(log_dir, exist_ok=True)
    if not app.debug or os.getenv('WERKZEUG_RUN_MAIN') == 'true':
        file_handler = RotatingFileHandler(
            os.path.join(log_dir, 'garudatel.log'),
            maxBytes=10 * 1024 * 1024,  # 10MB
            backupCount=5,
            encoding='utf-8'
        )
        file_handler.setFormatter(logging.Formatter(
            '[%(asctime)s] %(levelname)s in %(module)s: %(message)s'
        ))
        file_handler.setLevel(logging.INFO)
        app.logger.addHandler(file_handler)
        app.logger.setLevel(logging.INFO)

    # Setup Flask-Login
    from flask_login import LoginManager
    login_manager = LoginManager()
    login_manager.login_view = 'auth.login'
    login_manager.login_message = 'Silakan login terlebih dahulu.'
    login_manager.init_app(app)

    @login_manager.user_loader
    def load_user(user_id):
        from app.models.user import User
        try:
            return User.query.get(int(user_id))
        except (ValueError, TypeError):
            return None
    migrate.init_app(app, db)
    app.jinja_env.globals['hasattr'] = hasattr

    # Auto-migration ringan untuk kolom cs_reply pada support_tickets
    with app.app_context():
        try:
            from sqlalchemy import inspect, text
            inspector = inspect(db.engine)
            if 'support_tickets' in inspector.get_table_names():
                existing_cols = [c['name'] for c in inspector.get_columns('support_tickets')]
                if 'cs_reply' not in existing_cols:
                    db.session.execute(text('ALTER TABLE support_tickets ADD COLUMN cs_reply TEXT'))
                if 'cs_replied_at' not in existing_cols:
                    db.session.execute(text('ALTER TABLE support_tickets ADD COLUMN cs_replied_at DATETIME'))
                if 'admin_reply' not in existing_cols:
                    db.session.execute(text('ALTER TABLE support_tickets ADD COLUMN admin_reply TEXT'))
                if 'admin_replied_at' not in existing_cols:
                    db.session.execute(text('ALTER TABLE support_tickets ADD COLUMN admin_replied_at DATETIME'))
                if 'admin_name' not in existing_cols:
                    db.session.execute(text('ALTER TABLE support_tickets ADD COLUMN admin_name VARCHAR(100)'))
                db.session.commit()

            # Auto-create tabel device_push_tokens (FCM Push Notification Android) jika belum ada
            if 'device_push_tokens' not in inspector.get_table_names():
                from app.models.push_token import DevicePushToken
                DevicePushToken.__table__.create(db.engine, checkfirst=True)

            # Auto-migration kolom image_url pada notifications (Notifikasi Bergambar)
            if 'notifications' in inspector.get_table_names():
                notif_cols = [c['name'] for c in inspector.get_columns('notifications')]
                if 'image_url' not in notif_cols:
                    db.session.execute(text('ALTER TABLE notifications ADD COLUMN image_url VARCHAR(350)'))
                    db.session.commit()
        except Exception:
            pass

    # Impor Blueprint
    from app.routes.user import user_bp
    from app.routes.admin import admin_bp
    from app.routes.auth import auth_bp
    from app.routes.transaction import trx_bp
    from app.routes.kasir import kasir_bp
    from app.routes.admin_provider import admin_provider_bp
    from app.routes.merchant_api import merchant_api_bp
    
    # Daftarkan Blueprint
    app.register_blueprint(user_bp) 
    app.register_blueprint(admin_bp, url_prefix='/admin')
    app.register_blueprint(admin_provider_bp, url_prefix='/admin')
    app.register_blueprint(auth_bp, url_prefix='/auth')
    app.register_blueprint(trx_bp, url_prefix='/trx')
    app.register_blueprint(kasir_bp, url_prefix='/kasir')
    app.register_blueprint(merchant_api_bp, url_prefix='/api/v1')

    # Daftarkan Alias Route Webhook Callback (/api/callback/... & /callback/...)
    from app.routes.transaction import (
        callback_digiflazz, callback_pakasir, 
        callback_vipreseller, callback_dana_mutasi, callback_dana_ping,
        callback_bot_dana_mutasi, callback_bot_dana_ping
    )
    webhook_routes = [
        ('/api/callback/vipreseller', callback_vipreseller),
        ('/callback/vipreseller', callback_vipreseller),
        ('/api/callback/digiflazz', callback_digiflazz),
        ('/callback/digiflazz', callback_digiflazz),
        ('/api/callback/pakasir', callback_pakasir),
        ('/callback/pakasir', callback_pakasir),
        ('/api/callback/dana-mutasi', callback_dana_mutasi),
        ('/callback/dana-mutasi', callback_dana_mutasi),
        ('/api/callback/dana', callback_dana_mutasi),
        ('/callback/dana', callback_dana_mutasi),
        ('/api/callback/dana-ping', callback_dana_ping),
        ('/callback/dana-ping', callback_dana_ping),
        ('/api/callback/bot-dana-mutasi', callback_bot_dana_mutasi),
        ('/callback/bot-dana-mutasi', callback_bot_dana_mutasi),
        ('/api/callback/bot-dana-ping', callback_bot_dana_ping),
        ('/callback/bot-dana-ping', callback_bot_dana_ping),
    ]
    for path, handler in webhook_routes:
        endpoint_name = 'alias_' + path.replace('/', '_').strip('_')
        app.add_url_rule(path, endpoint=endpoint_name, view_func=handler, methods=['POST', 'GET'])

    # Daftarkan Alias Route Cron Job Otomatis (/api/cron/sync-products & /api/cron/check-low-balance)
    from app.routes.admin import cron_sync_products, cron_check_low_balance
    app.add_url_rule('/api/cron/sync-products', endpoint='alias_api_cron_sync_products', view_func=cron_sync_products, methods=['GET', 'POST'])
    app.add_url_rule('/api/cron/check-low-balance', endpoint='alias_api_cron_check_low_balance', view_func=cron_check_low_balance, methods=['GET', 'POST'])

    # Daftarkan Alias Route AJAX Auth (/api/auth_ajax & /api/check_wa_status)
    from app.routes.auth import auth_ajax, check_wa_status
    app.add_url_rule('/api/auth_ajax', endpoint='alias_api_auth_ajax', view_func=auth_ajax, methods=['POST'])
    app.add_url_rule('/api/check_wa_status', endpoint='alias_api_check_wa_status', view_func=check_wa_status, methods=['GET'])

    @app.cli.command("sync-digiflazz")
    def cli_sync_digiflazz():
        """Sinkronisasi katalog Digiflazz via terminal CLI VPS."""
        from app.services.digiflazz import sync_products
        ok, msg = sync_products(force=True)
        print(f"[{'SUCCESS' if ok else 'FAILED'}] {msg}")

    with app.app_context():
        from app.models import CommissionLog, TrustedDevice, PostpaidInquiry, DeviceSessionLog, MerchantApiKey  # Pastikan seluruh model terdaftar di metadata SQLAlchemy
        db.create_all()
        try:
            inspector = inspect(db.engine)

            # Auto-migrate kolom baru tabel user jika belum ada (Self-Healing)
            if 'user' in inspector.get_table_names():
                user_cols = [c['name'] for c in inspector.get_columns('user')]
                new_user_cols = [
                    ('role_expires_at', 'DATETIME'),
                    ('upline_id', 'INTEGER REFERENCES user(id)'),
                    ('commission_balance', 'REAL DEFAULT 0.0'),
                    ('last_reminded_at', 'DATETIME'),
                    ('referral_code', 'VARCHAR(20)'),
                    ('is_device_lock_enabled', 'BOOLEAN DEFAULT 0'),
                    ('last_low_balance_notified_at', 'DATETIME'),
                    ('current_session_token', 'VARCHAR(64)'),
                    ('last_active_at', 'DATETIME'),
                    ('active_device_name', 'VARCHAR(150)'),
                    ('active_device_ip', 'VARCHAR(50)'),
                    ('active_device_uuid', 'VARCHAR(64)')
                ]
                with db.engine.connect() as conn:
                    for c_name, c_type in new_user_cols:
                        if c_name not in user_cols:
                            try:
                                conn.execute(db.text(f'ALTER TABLE user ADD COLUMN {c_name} {c_type}'))
                                app.logger.info(f"[AUTO-MIGRATE] Kolom user.{c_name} berhasil ditambahkan ke database.")
                            except Exception as ex_col:
                                app.logger.warning(f"Gagal tambah kolom user.{c_name}: {ex_col}")
                    conn.commit()

            # Auto-migrate kolom baru tabel product jika belum ada
            if 'product' in inspector.get_table_names():
                prod_cols = [c['name'] for c in inspector.get_columns('product')]
                new_prod_cols = [
                    ('seller_name', 'VARCHAR(100)'),
                    ('is_admin_disabled', 'BOOLEAN DEFAULT 0'),
                    ('last_sync_status', 'VARCHAR(20) DEFAULT "NORMAL"'),
                    ('last_sync_at', 'DATETIME'),
                    ('status_reason', 'VARCHAR(255)'),
                    ('updated_at', 'DATETIME')
                ]
                with db.engine.connect() as conn:
                    for c_name, c_type in new_prod_cols:
                        if c_name not in prod_cols:
                            try:
                                conn.execute(db.text(f'ALTER TABLE product ADD COLUMN {c_name} {c_type}'))
                                app.logger.info(f"[AUTO-MIGRATE] Kolom product.{c_name} berhasil ditambahkan ke database.")
                            except Exception as ex_col:
                                app.logger.warning(f"Gagal tambah kolom product.{c_name}: {ex_col}")
                    conn.commit()

            # Pastikan tabel audit trail product_status_logs terdaftar
            if 'product_status_logs' not in inspector.get_table_names():
                try:
                    from app.models.product import ProductStatusLog
                    ProductStatusLog.__table__.create(db.engine, checkfirst=True)
                    app.logger.info("[AUTO-MIGRATE] Tabel product_status_logs berhasil dibuat.")
                except Exception as ex_psl:
                    app.logger.warning(f"Gagal buat tabel product_status_logs: {ex_psl}")

            # Auto-migrate kolom baru tabel transaction jika belum ada
            if 'transaction' in inspector.get_table_names():
                trx_cols = [c['name'] for c in inspector.get_columns('transaction')]
                new_trx_cols = [
                    ('device_id', 'INTEGER REFERENCES trusted_device(id)'),
                    ('device_name', 'VARCHAR(100)'),
                    ('seller_name', 'VARCHAR(100)'),
                    ('seller_tele', 'VARCHAR(100)'),
                    ('seller_wa', 'VARCHAR(50)'),
                    ('base_price', 'REAL DEFAULT 0.0')
                ]
                with db.engine.connect() as conn:
                    for c_name, c_type in new_trx_cols:
                        if c_name not in trx_cols:
                            try:
                                conn.execute(db.text(f'ALTER TABLE `transaction` ADD COLUMN {c_name} {c_type}'))
                                app.logger.info(f"[AUTO-MIGRATE] Kolom transaction.{c_name} berhasil ditambahkan ke database.")
                            except Exception as ex_col:
                                app.logger.warning(f"Gagal tambah kolom transaction.{c_name}: {ex_col}")
                    conn.commit()

            # Auto-migrate kolom baru tabel trusted_device jika belum ada
            if 'trusted_device' in inspector.get_table_names():
                dev_cols = [c['name'] for c in inspector.get_columns('trusted_device')]
                new_dev_cols = [
                    ('pin_hash', 'VARCHAR(200)'),
                    ('daily_limit', 'REAL DEFAULT 0.0'),
                    ('operating_hours_start', 'VARCHAR(5)'),
                    ('operating_hours_end', 'VARCHAR(5)'),
                    ('activation_token', 'VARCHAR(64)'),
                    ('activation_expires_at', 'DATETIME'),
                    ('session_version', 'INTEGER DEFAULT 1'),
                    ('active_session_token', 'VARCHAR(64)'),
                    ('device_fingerprint', 'VARCHAR(128)'),
                    ('branch_balance', 'REAL DEFAULT 0.0'),
                    ('low_balance_alert', 'REAL DEFAULT 100000.0')
                ]
                with db.engine.connect() as conn:
                    for c_name, c_type in new_dev_cols:
                        if c_name not in dev_cols:
                            try:
                                conn.execute(db.text(f'ALTER TABLE trusted_device ADD COLUMN {c_name} {c_type}'))
                                app.logger.info(f"[AUTO-MIGRATE] Kolom trusted_device.{c_name} berhasil ditambahkan ke database.")
                            except Exception as ex_col:
                                app.logger.warning(f"Gagal tambah kolom trusted_device.{c_name}: {ex_col}")
                    conn.commit()

            # Pastikan tabel branch_mutation terbuat jika belum ada
            if 'branch_mutation' not in inspector.get_table_names():
                try:
                    from app.models.branch_mutation import BranchMutation
                    BranchMutation.__table__.create(db.engine)
                    app.logger.info("[AUTO-MIGRATE] Tabel branch_mutation berhasil dibuat.")
                except Exception as ex_tbl:
                    app.logger.warning(f"Gagal buat tabel branch_mutation: {ex_tbl}")

            # Pastikan tabel merchant_api_keys terbuat jika belum ada (Self-Healing)
            if 'merchant_api_keys' not in inspector.get_table_names():
                try:
                    from app.models.merchant import MerchantApiKey
                    MerchantApiKey.__table__.create(db.engine, checkfirst=True)
                    app.logger.info("[AUTO-MIGRATE] Tabel merchant_api_keys berhasil dibuat.")
                except Exception as ex_tbl:
                    app.logger.warning(f"Gagal buat tabel merchant_api_keys: {ex_tbl}")

            # Auto-migrate kolom baru tabel product jika belum ada (description & is_manual_desc)
            if 'product' in inspector.get_table_names():
                prod_cols = [c['name'] for c in inspector.get_columns('product')]
                new_prod_cols = [
                    ('description', 'TEXT'),
                    ('is_manual_desc', 'BOOLEAN DEFAULT 0')
                ]
                with db.engine.connect() as conn:
                    for c_name, c_type in new_prod_cols:
                        if c_name not in prod_cols:
                            try:
                                conn.execute(db.text(f'ALTER TABLE product ADD COLUMN {c_name} {c_type}'))
                                app.logger.info(f"[AUTO-MIGRATE] Kolom product.{c_name} berhasil ditambahkan ke database.")
                            except Exception as ex_col:
                                app.logger.warning(f"Gagal tambah kolom product.{c_name}: {ex_col}")
                    conn.commit()

            if 'otp_codes' in inspector.get_table_names():
                cols = [c['name'] for c in inspector.get_columns('otp_codes')]
                if 'attempts' not in cols:
                    with db.engine.connect() as conn:
                        conn.execute(db.text('ALTER TABLE otp_codes ADD COLUMN attempts INTEGER DEFAULT 0'))
                        conn.commit()

            # Perbaiki catatan transaksi lama di database yang terlanjur menyimpan pesan saldo provider habis
            if 'transaction' in inspector.get_table_names():
                from app.models.transaction import Transaction
                from app.services.provider_helper import USER_FRIENDLY_SN_MSG, PROVIDER_BALANCE_KEYWORDS
                from sqlalchemy import or_
                filters = [Transaction.sn.ilike(f'%{kw}%') for kw in PROVIDER_BALANCE_KEYWORDS]
                old_trxs = Transaction.query.filter(
                    Transaction.status.in_(['FAILED', 'GAGAL', 'CANCELLED']),
                    or_(*filters)
                ).all()
                if old_trxs:
                    for ot in old_trxs:
                        ot.sn = USER_FRIENDLY_SN_MSG
                    db.session.commit()
                    app.logger.info(f"[AUTO-CLEAN] Berhasil membersihkan {len(old_trxs)} data transaksi lama.")

            # Bersihkan produk Bebas Nominal yang telah dihapus di Digiflazz
            if 'product' in inspector.get_table_names():
                from app.models.product import Product
                bebas_deleted_skus = ['post685480', 'post685481', 'post685482', 'post685483', 'post685485', 'post706873']
                deleted_bebas = Product.query.filter(Product.sku_code.in_(bebas_deleted_skus)).delete(synchronize_session=False)
                if deleted_bebas:
                    db.session.commit()
                    app.logger.info(f"[AUTO-CLEAN] Berhasil membersihkan {deleted_bebas} produk Bebas Nominal yang telah dihapus di Digiflazz.")
        except Exception as e:
            app.logger.warning(f"Auto-migration / cleanup failed: {e}")

    # Pastikan direktori uploads untuk logo toko tersedia
    uploads_dir = os.path.join(basedir, 'static', 'uploads')
    os.makedirs(uploads_dir, exist_ok=True)

    # Middleware: Mode Maintenance Website (Pemeliharaan Sistem)
    @app.before_request
    def handle_maintenance_mode():
        # 1. Bypass aset statis, favicon, health check, webhook callback, cron job
        if not request.endpoint or request.endpoint == 'static' or request.path.startswith('/static') or request.path in ['/health', '/api/health', '/favicon.ico'] or request.path.startswith('/callback') or request.path.startswith('/api/callback') or request.path.startswith('/api/cron'):
            return

        from flask import session, render_template, make_response, jsonify
        from app.services.setting_service import is_maintenance_mode, get_maintenance_info, get_store_settings

        # 2. Rute Admin selalu diizinkan agar admin bisa login dan mengelola sistem
        if request.path.startswith('/admin'):
            return

        # 3. Fitur Pratinjau Khusus Admin (?preview_maintenance=1)
        is_preview = request.args.get('preview_maintenance') == '1'
        if is_preview and session.get('admin_logged_in'):
            maintenance = get_maintenance_info()
            store = get_store_settings()
            return render_template('maintenance.html', maintenance=maintenance, store=store, is_admin_preview=True)

        # 4. Jika Admin sedang login, izinkan akses normal untuk pengecekan web publik
        if session.get('admin_logged_in'):
            return

        # 5. Cek apakah Mode Maintenance sedang aktif
        if is_maintenance_mode():
            maintenance = get_maintenance_info()
            
            # Jika request berupa API / AJAX JSON
            if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.path.startswith('/api/'):
                return jsonify({
                    'status': 'maintenance',
                    'error': 'maintenance_mode',
                    'title': maintenance.get('title'),
                    'message': maintenance.get('message'),
                    'estimated_end': maintenance.get('estimated_end')
                }), 503

            # Render Halaman HTML Pemeliharaan dengan Header 503 & Retry-After
            store = get_store_settings()
            response = make_response(render_template('maintenance.html', maintenance=maintenance, store=store), 503)
            response.headers['Retry-After'] = '300'
            return response

    @app.route('/maintenance')
    def maintenance_preview_route():
        from flask import session, render_template
        from app.services.setting_service import get_maintenance_info, get_store_settings
        is_admin = bool(session.get('admin_logged_in'))
        return render_template('maintenance.html', maintenance=get_maintenance_info(), store=get_store_settings(), is_admin_preview=is_admin)

    # Middleware: Validasi 1 Akun 1 Login Aktif & Inaktivitas 23 Jam
    @app.before_request
    def validate_single_session():
        # Jangan proses jika request asset statis, health check, webhook callback
        if not request.endpoint or request.endpoint == 'static' or request.path.startswith('/static') or request.path in ['/health', '/api/health'] or request.path.startswith('/callback') or request.path.startswith('/api/callback'):
            return

        from flask_login import current_user, logout_user
        from flask import session, jsonify, redirect, flash
        from datetime import datetime
        from app.services.session_service import adopt_session_gracefully, is_session_expired_inactivity, log_session_event

        # Hanya proses untuk akun pengguna (bukan Admin panel)
        if current_user and current_user.is_authenticated and hasattr(current_user, 'current_session_token'):
            # 1. ADOPSI SESI MULUS (Zero Disruption untuk akun yang sedang login di produksi)
            if not current_user.current_session_token:
                adopt_session_gracefully(current_user, request, session)
                return

            client_token = session.get('session_token')
            
            # Jika cookie session belum memiliki token (misal login aktif sebelum update), sinkronkan
            if not client_token and current_user.current_session_token:
                session['session_token'] = current_user.current_session_token
                client_token = current_user.current_session_token

            # 2. CEK KECOCOKAN TOKEN SESI (Apakah sesi telah diputus oleh Admin atau Perangkat Baru)
            if client_token and client_token != current_user.current_session_token:
                logout_user()
                session.pop('session_token', None)
                if request.is_json or request.path.startswith('/api/') or request.path.startswith('/trx/'):
                    return jsonify({
                        'status': 'session_expired',
                        'message': 'Sesi Anda telah berakhir karena akun telah dipindahkan ke perangkat lain.'
                    }), 401
                flash('Sesi Anda telah berakhir karena akun Anda aktif di perangkat lain.', 'warning')
                return redirect('/profil')

            # 3. CEK KEDALUWARSA INAKTIVITAS 23 JAM
            if is_session_expired_inactivity(current_user, timeout_hours=23):
                old_dev = current_user.active_device_name
                old_ip = current_user.active_device_ip
                log_session_event(
                    user_id=current_user.id,
                    phone=current_user.phone,
                    event_type='AUTO_EXPIRED',
                    device_name=old_dev,
                    ip_address=old_ip,
                    details='Sesi otomatis kedaluwarsa setelah 23 jam tanpa aktivitas'
                )
                current_user.current_session_token = None
                current_user.last_active_at = None
                current_user.active_device_uuid = None
                db.session.commit()
                logout_user()
                session.pop('session_token', None)
                if request.is_json or request.path.startswith('/api/') or request.path.startswith('/trx/'):
                    return jsonify({
                        'status': 'session_expired',
                        'message': 'Sesi Anda telah berakhir setelah 23 jam tidak aktif.'
                    }), 401
                flash('Sesi Anda telah berakhir setelah 23 jam tidak aktif. Silakan masuk kembali.', 'info')
                return redirect('/profil')

            # 4. THROTTLED TIMESTAMP UPDATE (Update last_active_at maksimal 1x per 300 detik / 5 menit untuk cegah lock contention)
            now = datetime.utcnow()
            if not current_user.last_active_at or (now - current_user.last_active_at).total_seconds() > 300:
                current_user.last_active_at = now
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()

    # Global Context Processor: Injeksi Pengaturan Toko Dinamis ke Seluruh Template Jinja2
    @app.context_processor
    def inject_store():
        try:
            from app.services.setting_service import get_store_settings
            return dict(store=get_store_settings())
        except Exception:
            return dict(store={
                'name': 'GarudaTel',
                'tagline': 'Platform PPOB & Top Up Terpercaya',
                'whatsapp_group': '',
                'receipt_footer': 'Terima kasih atas kepercayaan Anda!',
                'logo': '',
                'logo_url': ''
            })

    # Global Context Processor: Status Mode Maintenance Website
    @app.context_processor
    def inject_maintenance():
        try:
            from app.services.setting_service import is_maintenance_mode, get_maintenance_info
            return dict(
                is_maintenance_active=is_maintenance_mode(),
                maintenance_info=get_maintenance_info()
            )
        except Exception:
            return dict(
                is_maintenance_active=False,
                maintenance_info={'is_active': False}
            )

    # Global Context Processor: Hitung Notifikasi Belum Dibaca untuk App Badging PWA
    @app.context_processor
    def inject_notifications():
        try:
            from flask_login import current_user
            from app.routes.user import get_user_notifications
            user_id = current_user.id if (current_user and current_user.is_authenticated) else None
            _, unread_count, _ = get_user_notifications(user_id)
            return dict(global_unread_notif_count=unread_count)
        except Exception:
            return dict(global_unread_notif_count=0)

    # Global Context Processor: Status & Nama Payment Gateway Aktif (DANA / Pakasir / Off)
    @app.context_processor
    def inject_payment_gateway():
        try:
            from app.services.setting_service import get_active_payment_gateway, is_payment_gateway_enabled
            active_pg = get_active_payment_gateway()
            pg_enabled = is_payment_gateway_enabled()
            return dict(
                active_payment_gateway=active_pg,
                active_pg=active_pg,
                is_payment_gateway_enabled=pg_enabled
            )
        except Exception:
            return dict(
                active_payment_gateway='dana',
                active_pg='dana',
                is_payment_gateway_enabled=True
            )

    # Global Context Processor: Deteksi Lingkungan Klien Native (Flutter Android APK vs Web Browser)
    @app.context_processor
    def inject_native_app_status():
        try:
            from flask import request
            ua = request.headers.get('User-Agent', '')
            is_native = bool(
                'IPAY_NATIVE_APP' in ua or 
                'IPAY_APP_NATIVE' in ua or 
                request.cookies.get('gt_native_client') == 'true' or
                request.cookies.get('is_native_app') == '1' or
                request.headers.get('X-Requested-With') == 'id.my.ipay'
            )
            return dict(is_native_app=is_native)
        except Exception:
            return dict(is_native_app=False)

    # Global Context Processor: Informasi Versi Rilis APK Android Resmi (Dinamis)
    @app.context_processor
    def inject_apk_info():
        try:
            from app.services.apk_sync_service import get_current_cached_version
            apk = get_current_cached_version()
            return dict(apk_info=apk)
        except Exception:
            return dict(apk_info={
                'tag_name': 'v2.2.4',
                'clean_version': '2.2.4',
                'size': 42093402,
                'formatted_size': '42,1 MB',
                'download_url': '/download/apk'
            })

    # Template Filter: Format SN / Keterangan Bersih untuk Pengguna
    @app.template_filter('format_sn')
    def format_sn(sn_val, status=None):
        from app.services.provider_helper import format_display_sn
        return format_display_sn(sn_val, status)

    @app.template_filter('clean_sn_text')
    def clean_sn_text(sn_val, is_failed=False, product_name='', category='', sku=''):
        from app.services.provider_helper import format_clean_sn_text
        return format_clean_sn_text(sn_val, is_failed=is_failed, product_name=product_name, category=category, sku=sku)

    # Endpoint Healthcheck untuk Uptime Monitoring
    @app.route('/health', methods=['GET'])
    @app.route('/api/health', methods=['GET'])
    @csrf.exempt
    def health_check():
        import time
        from flask import jsonify
        db_status = 'connected'
        http_status = 200
        try:
            db.session.execute(db.text('SELECT 1')).scalar()
        except Exception as e:
            db_status = f'error: {str(e)}'
            http_status = 503

        version = '2.0.0'
        version_file = os.path.join(root_dir, 'VERSION')
        if os.path.exists(version_file):
            try:
                with open(version_file, 'r') as vf:
                    version = vf.read().strip()
            except Exception:
                pass

        return jsonify({
            'status': 'healthy' if http_status == 200 else 'unhealthy',
            'database': db_status,
            'version': version,
            'timestamp': int(time.time()),
            'environment': 'production' if not app.debug else 'development'
        }), http_status

    # Endpoint Profil Toko Dinamis untuk Sinkronisasi Kasir POS Native & Cetak Struk
    @app.route('/api/store_info', methods=['GET'])
    @csrf.exempt
    def api_store_info():
        from flask import jsonify
        from app.services.setting_service import get_store_settings
        st = get_store_settings()
        return jsonify({
            'success': True,
            'name': st.get('name', 'IPAY'),
            'tagline': st.get('tagline', 'Platform PPOB Terpercaya'),
            'whatsapp_group': st.get('whatsapp_group', ''),
            'receipt_footer': st.get('receipt_footer', 'Terima kasih !'),
            'receipt_show_logo': st.get('receipt_show_logo', True),
            'logo_url': st.get('logo_url', '')
        })

    # Security Headers & Dynamic Gzip Compression Middleware
    @app.after_request
    def apply_security_and_compression(response):
        # Security Headers Produksi (OWASP Core Security Principles)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'SAMEORIGIN'
        response.headers['X-XSS-Protection'] = '1; mode=block'
        response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'

        # Cache-Control untuk Aset Statis Lokal (Akselerasi Mobile WebView & Browser Caching)
        if request.path.startswith('/static/') and response.status_code == 200:
            response.headers['Cache-Control'] = 'public, max-age=604800, stale-while-revalidate=86400'
            response.headers['Access-Control-Allow-Origin'] = '*'

        # Gzip compression
        import gzip
        accept_encoding = request.headers.get('Accept-Encoding', '')
        if (response.status_code < 300 and 
            'gzip' in accept_encoding.lower() and 
            'Content-Encoding' not in response.headers):
            content_type = response.headers.get('Content-Type', '')
            if any(t in content_type for t in ['text/html', 'application/json', 'text/css', 'javascript']):
                response.direct_passthrough = False
                data = response.get_data()
                if len(data) > 1024:
                    compressed = gzip.compress(data, compresslevel=6)
                    response.set_data(compressed)
                    response.headers['Content-Encoding'] = 'gzip'
                    response.headers['Content-Length'] = len(compressed)
        return response

    return app
