"""Flask 应用工厂。"""
import os

from flask import Flask

from . import db, routes


def create_app(database: str | None = None,
               photos_dir: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DATABASE"] = database or os.environ.get(
        "DATABASE_PATH", "/data/gallery.db"
    )
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret")
    # 照片目录：默认放在数据库旁（Docker 中即 /data/photos，随卷持久化，
    # 重启后签出内容与原片仍可查）。上传限长由服务层在流式落盘时执行，
    # 不设 MAX_CONTENT_LENGTH：multipart 封装本身有开销，且要支持
    # chunked 上传，限长必须在读流过程中按照片实际字节数判定。
    app.config["PHOTOS_DIR"] = (
        photos_dir
        or os.environ.get("PHOTOS_DIR")
        or os.path.join(
            os.path.dirname(os.path.abspath(app.config["DATABASE"])), "photos"
        )
    )
    os.makedirs(app.config["PHOTOS_DIR"], exist_ok=True)
    db.init_app(app)
    app.register_blueprint(routes.bp)
    return app
