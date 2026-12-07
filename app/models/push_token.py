from datetime import datetime, timedelta
from app.extensions import db


class DevicePushToken(db.Model):
    """Menyimpan Firebase Cloud Messaging (FCM) Token perangkat Android/Web pengguna."""
    __tablename__ = 'device_push_tokens'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True, index=True)
    token = db.Column(db.String(255), unique=True, nullable=False, index=True)
    platform = db.Column(db.String(20), default='android', nullable=False)  # 'android', 'ios', 'web'
    app_version = db.Column(db.String(30), nullable=True)
    device_info = db.Column(db.String(150), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    last_seen_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref=db.backref('push_tokens', lazy='dynamic'))

    @property
    def last_seen_wib(self):
        dt = self.last_seen_at or self.updated_at or self.created_at
        if not dt:
            return '-'
        return (dt + timedelta(hours=7)).strftime('%d %b %Y, %H:%M WIB')

    def __repr__(self):
        return f"<DevicePushToken #{self.id} user={self.user_id} {self.platform} active={self.is_active}>"
