"""借展交接单测试：业务规则、64 MiB 限长、网页流程、换照与签出交错。"""
import hashlib
import io
import os
import shutil
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, services  # noqa: E402
from app.db import connect, init_db  # noqa: E402

MIB = 1024 * 1024


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def photo_bytes(tag: bytes, size: int = 4096) -> bytes:
    """造一段确定性的伪照片字节（内容可按 tag 区分）。"""
    return (tag * (size // len(tag) + 1))[:size]


class IterStream:
    """把字节迭代器包装成 read() 流，模拟分块到达的上传。"""

    def __init__(self, chunks):
        self._it = iter(chunks)

    def read(self, n=-1):
        try:
            return next(self._it)
        except StopIteration:
            return b""


class BoomStream:
    """第二块读取时炸掉，模拟上传中途连接断开。"""

    def __init__(self):
        self._n = 0

    def read(self, n=-1):
        self._n += 1
        if self._n == 1:
            return b"x" * 1024
        raise IOError("上传中断")


class GatedStream:
    """模拟慢传：第一块读出前卡在闸门前，闸门打开后继续给后续块。

    卡住期间不持有任何数据库事务，用于验证慢传不阻塞他人、
    以及“迟到的换照”在签出之后才落库时被拒绝。
    """

    def __init__(self, chunks, started, proceed):
        self._chunks = list(chunks)
        self._started = started
        self._proceed = proceed

    def read(self, n=-1):
        if not self._chunks:
            return b""
        chunk = self._chunks.pop(0)
        self._started.set()
        self._proceed.wait(timeout=15)
        return chunk


class LoanTestBase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.photos = tempfile.mkdtemp(prefix="photos-")
        self.conn = init_db(self.db_path)

    def tearDown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.db_path + suffix)
            except FileNotFoundError:
                pass
        shutil.rmtree(self.photos, ignore_errors=True)

    # -- 小工具 --
    def exhibit_out(self, name="卷轴"):
        return services.create_exhibit(self.conn, name, 100000, None)

    def make_slip(self, exhibit_id, receiver="借展方甲",
                  photo=None, name="a.png"):
        return services.create_slip(
            self.conn, self.photos, exhibit_id, receiver, "完好",
            io.BytesIO(photo if photo is not None else photo_bytes(b"A")),
            name, "image/png",
        )

    def slip(self, slip_id):
        return services.get_slip_detail(self.conn, slip_id)["slip"]

    def photo_files(self):
        return sorted(os.listdir(self.photos))


class TestCreateAndSign(LoanTestBase):
    def test_create_requires_out_of_case_exhibit(self):
        case = services.create_case(self.conn, "柜")
        in_case = services.create_exhibit(self.conn, "在柜件", 100000, case)
        with self.assertRaisesRegex(services.ServiceError, "柜外"):
            self.make_slip(in_case)
        with self.assertRaisesRegex(services.ServiceError, "接收方"):
            services.create_slip(self.conn, self.photos, self.exhibit_out(),
                                 "", "完好", io.BytesIO(b"x"), "a.png", "image/png")
        with self.assertRaisesRegex(services.ServiceError, "状况"):
            services.create_slip(self.conn, self.photos, self.exhibit_out("乙"),
                                 "甲", "", io.BytesIO(b"x"), "a.png", "image/png")
        with self.assertRaisesRegex(services.ServiceError, "照片"):
            services.create_slip(self.conn, self.photos, self.exhibit_out("丙"),
                                 "甲", "完好", None, "", "image/png")

    def test_full_flow_sign_then_return_releases_case_move(self):
        case = services.create_case(self.conn, "柜")
        e = self.exhibit_out()
        photo = photo_bytes(b"P1")
        slip = self.make_slip(e, photo=photo)
        # 未预览不能签出
        with self.assertRaisesRegex(services.ServiceError, "预览"):
            services.sign_slip(self.conn, self.photos, slip)
        services.preview_slip(self.conn, slip)
        services.sign_slip(self.conn, self.photos, slip)
        row = self.slip(slip)
        self.assertEqual(row["status"], "signed")
        # 签出内容与原片已冻结
        self.assertEqual(row["signed_receiver"], "借展方甲")
        self.assertEqual(row["signed_photo_sha256"], sha256(photo))
        with open(os.path.join(self.photos, row["signed_photo_path"]), "rb") as f:
            self.assertEqual(f.read(), photo)
        # 签出后：入柜被拒、不能再换照、不能再改内容
        with self.assertRaisesRegex(services.ServiceError, "借出中"):
            services.move_exhibit(self.conn, e, case)
        with self.assertRaisesRegex(services.ServiceError, "已签出"):
            services.replace_photo(self.conn, self.photos, slip,
                                   io.BytesIO(photo_bytes(b"P2")), "b.png", "image/png")
        with self.assertRaisesRegex(services.ServiceError, "已签出"):
            services.update_slip(self.conn, slip, "别的接收方", "完好")
        # 凭该单登记归还后放行
        services.return_slip(self.conn, slip)
        services.move_exhibit(self.conn, e, case)
        self.assertEqual(services._get_exhibit(self.conn, e)["case_id"], case)

    def test_sign_rejects_photo_changed_after_preview(self):
        e = self.exhibit_out()
        slip = self.make_slip(e, photo=photo_bytes(b"V1"))
        services.preview_slip(self.conn, slip)
        # 预览后换照 → 签出被拒；重新预览后放行
        services.replace_photo(self.conn, self.photos, slip,
                               io.BytesIO(photo_bytes(b"V2")), "b.png", "image/png")
        with self.assertRaisesRegex(services.ServiceError, "照片已换"):
            services.sign_slip(self.conn, self.photos, slip)
        services.preview_slip(self.conn, slip)
        services.sign_slip(self.conn, self.photos, slip)
        row = self.slip(slip)
        self.assertEqual(row["status"], "signed")
        self.assertEqual(row["signed_photo_sha256"], sha256(photo_bytes(b"V2")))
        self.assertEqual(row["photo_version"], 2)

    def test_sign_rejects_when_exhibit_back_in_case(self):
        case = services.create_case(self.conn, "柜")
        e = self.exhibit_out()
        slip = self.make_slip(e)
        services.preview_slip(self.conn, slip)
        # 草稿不锁移柜：入柜后签出被拒，移出后恢复可签
        services.move_exhibit(self.conn, e, case)
        with self.assertRaisesRegex(services.ServiceError, "已入柜"):
            services.sign_slip(self.conn, self.photos, slip)
        services.move_exhibit(self.conn, e, None)
        services.sign_slip(self.conn, self.photos, slip)
        self.assertEqual(self.slip(slip)["status"], "signed")

    def test_sign_rejects_while_still_on_loan(self):
        e = self.exhibit_out()
        slip1 = self.make_slip(e, receiver="甲方")
        services.preview_slip(self.conn, slip1)
        services.sign_slip(self.conn, self.photos, slip1)
        # 借出中可以再开草稿，但签出被拒；归还后可签
        slip2 = self.make_slip(e, receiver="乙方")
        services.preview_slip(self.conn, slip2)
        with self.assertRaisesRegex(services.ServiceError, "仍在借出"):
            services.sign_slip(self.conn, self.photos, slip2)
        services.return_slip(self.conn, slip1)
        services.sign_slip(self.conn, self.photos, slip2)
        self.assertEqual(self.slip(slip2)["status"], "signed")

    def test_return_old_slip_does_not_release_later_loan(self):
        case = services.create_case(self.conn, "柜")
        e = self.exhibit_out()
        slip1 = self.make_slip(e, receiver="甲方")
        services.preview_slip(self.conn, slip1)
        services.sign_slip(self.conn, self.photos, slip1)
        services.return_slip(self.conn, slip1)
        # 后来的借出
        slip2 = self.make_slip(e, receiver="乙方")
        services.preview_slip(self.conn, slip2)
        services.sign_slip(self.conn, self.photos, slip2)
        # 重报旧单：拒绝，且不能解除后来的借出
        with self.assertRaisesRegex(services.ServiceError, "重报旧单"):
            services.return_slip(self.conn, slip1)
        self.assertEqual(self.slip(slip2)["status"], "signed")
        with self.assertRaisesRegex(services.ServiceError, "借出中"):
            services.move_exhibit(self.conn, e, case)
        # 草稿单也不能登记归还
        slip3 = self.make_slip(e, receiver="丙方")
        with self.assertRaisesRegex(services.ServiceError, "尚未签出"):
            services.return_slip(self.conn, slip3)


class TestPhotoLimits(LoanTestBase):
    def test_exactly_64mib_accepted(self):
        e = self.exhibit_out()
        total = services.MAX_PHOTO_BYTES
        slip = services.create_slip(
            self.conn, self.photos, e, "甲", "完好",
            IterStream(b"\x5a" * MIB for _ in range(total // MIB)),
            "big.png", "image/png",
        )
        row = self.slip(slip)
        self.assertEqual(row["photo_bytes"], total)
        self.assertEqual(row["photo_sha256"], sha256(b"\x5a" * total))

    def test_over_64mib_rejected(self):
        e = self.exhibit_out()
        with self.assertRaisesRegex(services.ServiceError, "64 MiB"):
            services.create_slip(
                self.conn, self.photos, e, "甲", "完好",
                IterStream(b"\x5a" * MIB
                           for _ in range(services.MAX_PHOTO_BYTES // MIB + 1)),
                "big.png", "image/png",
            )
        # 未开单、无残留文件
        self.assertEqual(services.loan_board(self.conn)["slips"], [])
        self.assertEqual(self.photo_files(), [])

    def test_failed_replace_keeps_previous_photo(self):
        e = self.exhibit_out()
        old = photo_bytes(b"OLD")
        slip = self.make_slip(e, photo=old)
        old_name = self.slip(slip)["photo_path"]
        # 超限：拒绝且旧照完好
        with self.assertRaisesRegex(services.ServiceError, "64 MiB"):
            services.replace_photo(
                self.conn, self.photos, slip,
                IterStream(b"\x5a" * MIB
                           for _ in range(services.MAX_PHOTO_BYTES // MIB + 1)),
                "big.png", "image/png",
            )
        # 空照片：拒绝
        with self.assertRaisesRegex(services.ServiceError, "不能为空"):
            services.replace_photo(self.conn, self.photos, slip,
                                   io.BytesIO(b""), "e.png", "image/png")
        # 上传中途断开：拒绝
        with self.assertRaises(IOError):
            services.replace_photo(self.conn, self.photos, slip,
                                   BoomStream(), "boom.png", "image/png")
        row = self.slip(slip)
        self.assertEqual(row["photo_path"], old_name)
        self.assertEqual(row["photo_sha256"], sha256(old))
        self.assertEqual(row["photo_version"], 1)
        # 旧文件仍在，且无残件
        self.assertEqual(self.photo_files(), [old_name])
        with open(os.path.join(self.photos, old_name), "rb") as f:
            self.assertEqual(f.read(), old)


class TestInterleavedReplaceAndSign(LoanTestBase):
    def test_late_replace_cannot_touch_signed_slip(self):
        """换照慢传与签出交错：签出先完成，迟到的换照落库时被拒。"""
        e = self.exhibit_out()
        photo1 = photo_bytes(b"FIRST")
        photo2 = photo_bytes(b"SECOND")
        slip = self.make_slip(e, photo=photo1)
        services.preview_slip(self.conn, slip)

        started, proceed = threading.Event(), threading.Event()
        stream = GatedStream([photo2[:1000], photo2[1000:]], started, proceed)
        errors = []

        def uploader():
            conn2 = connect(self.db_path)
            try:
                services.replace_photo(conn2, self.photos, slip,
                                       stream, "new.png", "image/png")
            except Exception as exc:  # noqa: BLE001 - 收集到主线程断言
                errors.append(exc)
            finally:
                conn2.close()

        t = threading.Thread(target=uploader)
        t.start()
        self.assertTrue(started.wait(timeout=5), "换照应已开始慢传")
        # 换照还在慢传：签出照常完成，冻结的是当时的照片
        services.sign_slip(self.conn, self.photos, slip)
        proceed.set()
        t.join(timeout=15)
        self.assertFalse(t.is_alive())

        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], services.ServiceError)
        self.assertIn("迟到的换照", str(errors[0]))
        row = self.slip(slip)
        self.assertEqual(row["status"], "signed")
        self.assertEqual(row["photo_version"], 1)          # 未被迟到换照改动
        self.assertEqual(row["signed_photo_sha256"], sha256(photo1))
        with open(os.path.join(self.photos, row["signed_photo_path"]), "rb") as f:
            self.assertEqual(f.read(), photo1)             # 当时的原片
        # 迟到换照的新文件已清理，目录只剩草稿指针与签出冻结片
        self.assertEqual(self.photo_files(),
                         sorted([row["photo_path"], row["signed_photo_path"]]))

    def test_slow_upload_does_not_block_move_and_other_sign(self):
        """一张照片慢传时，其他馆员仍可移柜并签出已备好的其他单。"""
        case = services.create_case(self.conn, "柜")
        e_move = services.create_exhibit(self.conn, "在柜件", 100000, case)
        e_sign = services.create_exhibit(self.conn, "待签件", 100000, None)
        e_draft = services.create_exhibit(self.conn, "换照件", 100000, None)
        slip_sign = self.make_slip(e_sign, receiver="乙方")
        services.preview_slip(self.conn, slip_sign)
        slip_draft = self.make_slip(e_draft, receiver="丙方")

        started, proceed = threading.Event(), threading.Event()
        new_photo = photo_bytes(b"NEW")
        stream = GatedStream([new_photo[:1000], new_photo[1000:]],
                             started, proceed)
        outcome = []

        def uploader():
            conn2 = connect(self.db_path)
            try:
                services.replace_photo(conn2, self.photos, slip_draft,
                                       stream, "n.png", "image/png")
                outcome.append("replaced")
            except Exception as exc:  # noqa: BLE001
                outcome.append(exc)
            finally:
                conn2.close()

        t = threading.Thread(target=uploader)
        t.start()
        self.assertTrue(started.wait(timeout=5), "换照应已开始慢传")
        # 慢传进行中：移柜与签出其他单都照常完成
        services.move_exhibit(self.conn, e_move, None)
        services.sign_slip(self.conn, self.photos, slip_sign)
        proceed.set()
        t.join(timeout=15)
        self.assertFalse(t.is_alive())

        self.assertEqual(outcome, ["replaced"])            # 草稿未被签出，换照成功
        self.assertIsNone(services._get_exhibit(self.conn, e_move)["case_id"])
        self.assertEqual(self.slip(slip_sign)["status"], "signed")
        row = self.slip(slip_draft)
        self.assertEqual(row["status"], "draft")
        self.assertEqual(row["photo_version"], 2)
        self.assertEqual(row["photo_sha256"], sha256(new_photo))


class WebLoanTest(unittest.TestCase):
    """网页全流程：开单→预览→签出→入柜被拒→归还→放行；凭单号查与下载。"""

    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.photos = tempfile.mkdtemp(prefix="photos-")
        init_db(self.db_path).close()
        self.app = create_app(self.db_path, self.photos)
        self.client = self.app.test_client()

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.db_path + suffix)
            except FileNotFoundError:
                pass
        shutil.rmtree(self.photos, ignore_errors=True)

    def _open_slip(self, exhibit_id="1", receiver="省博物馆", photo=None):
        photo = photo if photo is not None else photo_bytes(b"WEB")
        return self.client.post(
            "/loans",
            data={"exhibit_id": exhibit_id, "receiver": receiver,
                  "condition": "纸面完好，无折痕",
                  "photo": (io.BytesIO(photo), "condition.png", "image/png")},
            content_type="multipart/form-data",
        ), photo

    def test_loan_flow_over_http(self):
        self.client.post("/cases", data={"name": "一号柜"})
        self.client.post("/exhibits", data={"name": "古卷", "limit_lux_min": "1000",
                                            "case_id": ""})
        photo = photo_bytes(b"WEB")
        r, _ = self._open_slip(photo=photo)
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/loans/1"))

        # 预览页展示完整单据
        r = self.client.get("/loans/1")
        html = r.get_data(as_text=True)
        for text in ("省博物馆", "纸面完好，无折痕", "古卷", "草稿"):
            self.assertIn(text, html)

        # 预览 → 签出
        self.client.post("/loans/1/preview", follow_redirects=True)
        r = self.client.post("/loans/1/sign", follow_redirects=True)
        self.assertIn("已签出", r.get_data(as_text=True))
        # 签出后原移柜入口拒绝入柜
        r = self.client.post("/exhibits/1/move", data={"case_id": "1"},
                             follow_redirects=True)
        self.assertIn("借出中", r.get_data(as_text=True))
        # 凭单号查签出内容 + 下载当时的原片（流式）
        r = self.client.get("/loans/1")
        html = r.get_data(as_text=True)
        self.assertIn("签出内容（已冻结）", html)
        self.assertIn(sha256(photo), html)
        r = self.client.get("/loans/1/signed-photo")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.is_streamed, "下载应为流式响应")
        self.assertEqual(r.headers["Content-Length"], str(len(photo)))
        self.assertIn("attachment", r.headers["Content-Disposition"])
        self.assertEqual(r.data, photo)
        # 归还后放行
        r = self.client.post("/loans/1/return", follow_redirects=True)
        self.assertIn("已登记归还", r.get_data(as_text=True))
        r = self.client.post("/exhibits/1/move", data={"case_id": "1"},
                             follow_redirects=True)
        self.assertIn("移柜完成", r.get_data(as_text=True))

    def test_photo_changed_between_preview_and_sign_rejected_over_http(self):
        self.client.post("/exhibits", data={"name": "册页", "limit_lux_min": "1000",
                                            "case_id": ""})
        self._open_slip()
        self.client.post("/loans/1/preview", follow_redirects=True)
        # 预览后换照
        r = self.client.post(
            "/loans/1/photo",
            data={"photo": (io.BytesIO(photo_bytes(b"NEW")), "new.png", "image/png")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("照片已更换", r.get_data(as_text=True))
        r = self.client.post("/loans/1/sign", follow_redirects=True)
        self.assertIn("照片已换", r.get_data(as_text=True))
        # 重新预览后可签出
        self.client.post("/loans/1/preview", follow_redirects=True)
        r = self.client.post("/loans/1/sign", follow_redirects=True)
        self.assertIn("已签出", r.get_data(as_text=True))

    def test_old_slip_return_rejected_over_http(self):
        self.client.post("/cases", data={"name": "柜"})
        self.client.post("/exhibits", data={"name": "扇面", "limit_lux_min": "1000",
                                            "case_id": ""})
        self._open_slip(receiver="甲方")
        self.client.post("/loans/1/preview")
        self.client.post("/loans/1/sign")
        self.client.post("/loans/1/return", follow_redirects=True)
        # 后来的借出
        self._open_slip(receiver="乙方")
        self.client.post("/loans/2/preview")
        self.client.post("/loans/2/sign", follow_redirects=True)
        # 重报旧单：拒绝，后来的借出不受影响
        r = self.client.post("/loans/1/return", follow_redirects=True)
        self.assertIn("重报旧单", r.get_data(as_text=True))
        r = self.client.post("/exhibits/1/move", data={"case_id": "1"},
                             follow_redirects=True)
        self.assertIn("借出中", r.get_data(as_text=True))

    def test_signed_content_and_photo_survive_restart(self):
        photo = photo_bytes(b"PERSIST")
        self.client.post("/exhibits", data={"name": "长卷", "limit_lux_min": "1000",
                                            "case_id": ""})
        self._open_slip(photo=photo)
        self.client.post("/loans/1/preview")
        self.client.post("/loans/1/sign", follow_redirects=True)
        # 模拟重启：同一数据库与照片目录新建应用实例
        app2 = create_app(self.db_path, self.photos)
        client2 = app2.test_client()
        r = client2.get("/loans/1")
        html = r.get_data(as_text=True)
        self.assertIn("省博物馆", html)
        self.assertIn("纸面完好，无折痕", html)
        self.assertIn("借出中", html)
        r = client2.get("/loans/1/signed-photo")
        self.assertEqual(r.data, photo)


if __name__ == "__main__":
    unittest.main(verbosity=2)
