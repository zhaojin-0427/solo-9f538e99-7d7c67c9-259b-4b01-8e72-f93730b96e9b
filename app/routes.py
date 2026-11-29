"""Flask 路由：展灯管理页 + 借展交接状况单。"""
import os
from urllib.parse import quote

from flask import (Blueprint, Response, current_app, flash, redirect,
                   render_template, request, stream_with_context, url_for)

from . import services
from .db import get_db

bp = Blueprint("main", __name__)

_DOWNLOAD_CHUNK = 1024 * 1024  # 下载分块 1 MiB，不整张读入内存


def _int(form, field, label):
    raw = form.get(field, "").strip()
    if raw == "":
        raise services.ServiceError(f"请填写{label}")
    try:
        return int(raw)
    except ValueError:
        raise services.ServiceError(f"{label}必须是整数")


def _optional_int(form, field):
    raw = form.get(field, "").strip()
    if raw == "":
        return None
    return int(raw)


@bp.route("/")
def index():
    conn = get_db()
    data = services.dashboard(conn)
    detail_id = request.args.get("session", type=int)
    detail = None
    if detail_id is not None:
        detail = {
            "session": conn.execute(
                "SELECT s.*, c.name AS case_name FROM light_session s "
                "JOIN display_case c ON c.id = s.case_id WHERE s.id = ?",
                (detail_id,),
            ).fetchone(),
            "usages": services.session_usages(conn, detail_id),
            "corrections": conn.execute(
                "SELECT * FROM correction WHERE session_id = ? ORDER BY id",
                (detail_id,),
            ).fetchall(),
        }
    return render_template("index.html", **data, detail=detail)


@bp.route("/cases", methods=["POST"])
def create_case():
    try:
        services.create_case(get_db(), request.form.get("name", ""))
        flash("展柜已创建", "ok")
    except services.ServiceError as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/exhibits", methods=["POST"])
def create_exhibit():
    try:
        limit = _int(request.form, "limit_lux_min", "累计曝光上限")
        case_id = _optional_int(request.form, "case_id")
        services.create_exhibit(
            get_db(), request.form.get("name", ""), limit, case_id
        )
        flash("展品已登记", "ok")
    except (services.ServiceError, ValueError) as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/exhibits/<int:exhibit_id>/move", methods=["POST"])
def move(exhibit_id):
    try:
        target = _optional_int(request.form, "case_id")
        services.move_exhibit(get_db(), exhibit_id, target)
        flash("移柜完成，历史灯账不变", "ok")
    except (services.ServiceError, ValueError) as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/cases/<int:case_id>/on", methods=["POST"])
def turn_on(case_id):
    try:
        lux = _int(request.form, "lux", "照度")
        services.turn_on(get_db(), case_id, lux)
        flash("已开灯", "ok")
    except (services.ServiceError, ValueError) as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/cases/<int:case_id>/off", methods=["POST"])
def turn_off(case_id):
    try:
        services.turn_off(get_db(), case_id)
        flash("已手动关灯", "ok")
    except services.ServiceError as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/clock/advance", methods=["POST"])
def advance():
    try:
        minutes = _int(request.form, "minutes", "快进分钟数")
        settled = services.advance_clock(get_db(), minutes)
        flash(f"时钟快进 {minutes} 分钟，到期熄灯 {settled} 个柜", "ok")
    except (services.ServiceError, ValueError) as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/sessions/<int:session_id>/correct", methods=["POST"])
def correct(session_id):
    try:
        new_lux = _int(request.form, "new_lux", "更正照度")
        services.correct_session(get_db(), session_id, new_lux)
        flash("已按原在柜时间补记照度差，并重算现柜熄灯时刻", "ok")
    except (services.ServiceError, ValueError) as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index", session=session_id))


# ------------------------------------------------------------- 借展交接单

def _photos_dir() -> str:
    return current_app.config["PHOTOS_DIR"]


def _safe_mime(mime: str | None) -> str:
    """只放行 image/* 供预览页内联显示，其余一律按二进制流处理。"""
    if mime and mime.startswith("image/"):
        return mime
    return "application/octet-stream"


def _uploaded_file(field: str = "photo"):
    """取上传文件的流；不读入内存，由服务层分块落盘并限长。"""
    file = request.files.get(field)
    if file is None or file.filename == "":
        return None, "", "application/octet-stream"
    return file.stream, file.filename, _safe_mime(file.mimetype)


def _stream_file(path: str, download_name: str, mime: str,
                 as_attachment: bool) -> Response:
    """分块流式发送文件（生成器逐块读盘，不整张读入内存）。"""
    size = os.path.getsize(path)

    def generate():
        with open(path, "rb") as f:
            while True:
                chunk = f.read(_DOWNLOAD_CHUNK)
                if not chunk:
                    break
                yield chunk

    headers = {"Content-Length": str(size)}
    if as_attachment:
        headers["Content-Disposition"] = (
            f"attachment; filename*=UTF-8''{quote(download_name)}"
        )
    return Response(
        stream_with_context(generate()), mimetype=mime, headers=headers
    )


@bp.route("/loans")
def loans():
    conn = get_db()
    data = services.loan_board(conn)
    return render_template("loans.html", **data, now=services.now(conn))


@bp.route("/loans", methods=["POST"])
def create_loan():
    try:
        exhibit_id = _int(request.form, "exhibit_id", "展品")
        stream, name, mime = _uploaded_file()
        slip_id = services.create_slip(
            get_db(), _photos_dir(), exhibit_id,
            request.form.get("receiver", ""),
            request.form.get("condition", ""),
            stream, name, mime,
        )
        flash(f"交接单 #{slip_id} 已开立（草稿），请预览后签出", "ok")
        return redirect(url_for("main.loan_detail", slip_id=slip_id))
    except (services.ServiceError, ValueError) as exc:
        flash(str(exc), "err")
    except Exception:
        current_app.logger.exception("上传照片失败")
        flash("照片上传失败，未开单", "err")
    return redirect(url_for("main.loans"))


@bp.route("/loans/<int:slip_id>")
def loan_detail(slip_id):
    try:
        data = services.get_slip_detail(get_db(), slip_id)
    except services.ServiceError as exc:
        flash(str(exc), "err")
        return redirect(url_for("main.loans"))
    return render_template("loan_detail.html", **data)


@bp.route("/loans/<int:slip_id>/edit", methods=["POST"])
def edit_loan(slip_id):
    try:
        services.update_slip(
            get_db(), slip_id,
            request.form.get("receiver", ""),
            request.form.get("condition", ""),
        )
        flash("单据内容已更新", "ok")
    except services.ServiceError as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.loan_detail", slip_id=slip_id))


@bp.route("/loans/<int:slip_id>/photo", methods=["POST"])
def replace_photo(slip_id):
    try:
        stream, name, mime = _uploaded_file()
        services.replace_photo(
            get_db(), _photos_dir(), slip_id, stream, name, mime
        )
        flash("照片已更换；如已预览过，请重新预览后再签出", "ok")
    except services.ServiceError as exc:
        flash(str(exc), "err")
    except Exception:
        current_app.logger.exception("换照失败")
        flash("照片上传失败，已保留上一张完整照片", "err")
    return redirect(url_for("main.loan_detail", slip_id=slip_id))


@bp.route("/loans/<int:slip_id>/preview", methods=["POST"])
def preview_loan(slip_id):
    try:
        services.preview_slip(get_db(), slip_id)
        flash("已确认预览完整单据，可以签出", "ok")
    except services.ServiceError as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.loan_detail", slip_id=slip_id))


@bp.route("/loans/<int:slip_id>/sign", methods=["POST"])
def sign_loan(slip_id):
    try:
        services.sign_slip(get_db(), _photos_dir(), slip_id)
        flash(f"交接单 #{slip_id} 已签出，展品借出中", "ok")
    except services.ServiceError as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.loan_detail", slip_id=slip_id))


@bp.route("/loans/<int:slip_id>/return", methods=["POST"])
def return_loan(slip_id):
    try:
        services.return_slip(get_db(), slip_id)
        flash(f"交接单 #{slip_id} 已登记归还，展品可重新入柜", "ok")
    except services.ServiceError as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.loan_detail", slip_id=slip_id))


@bp.route("/loans/<int:slip_id>/photo")
def loan_photo(slip_id):
    """当前照片（预览页内联显示，流式发送）。"""
    try:
        data = services.get_slip_detail(get_db(), slip_id)
        slip = data["slip"]
        if not slip["photo_path"]:
            raise services.ServiceError("该单还没有照片")
        path = os.path.join(_photos_dir(), os.path.basename(slip["photo_path"]))
        if not os.path.exists(path):
            raise services.ServiceError("照片文件缺失")
        return _stream_file(
            path, slip["photo_name"] or f"loan-{slip_id}.bin",
            slip["photo_mime"] or "application/octet-stream",
            as_attachment=False,
        )
    except services.ServiceError as exc:
        flash(str(exc), "err")
        return redirect(url_for("main.loan_detail", slip_id=slip_id))


@bp.route("/loans/<int:slip_id>/signed-photo")
def loan_signed_photo(slip_id):
    """签出时冻结的原片下载（凭单号随时可取，重启后仍在）。"""
    try:
        data = services.get_slip_detail(get_db(), slip_id)
        slip = data["slip"]
        if not slip["signed_photo_path"]:
            raise services.ServiceError("单据尚未签出，没有签出原片")
        path = os.path.join(
            _photos_dir(), os.path.basename(slip["signed_photo_path"])
        )
        if not os.path.exists(path):
            raise services.ServiceError("签出原片文件缺失")
        return _stream_file(
            path, slip["signed_photo_name"] or f"loan-{slip_id}-signed.bin",
            "application/octet-stream", as_attachment=True,
        )
    except services.ServiceError as exc:
        flash(str(exc), "err")
        return redirect(url_for("main.loan_detail", slip_id=slip_id))
