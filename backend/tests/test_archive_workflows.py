"""归档编号、期间申报和变更日志的关键业务回归。"""
import io
import json
import tempfile
import zipfile
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.config import settings
from app import models, oplog
from app.routers import data_io
from app.routers.ledgers import (ArchiveRequest, archive_export, archive_records,
                                 archive_record_download, archive_record_file_preview)
from app.routers.tax import FilingFromReport, create_filing_from_report
from app.routers.vouchers import reverse_voucher
from app.routers.expense_apply import _apply_items
from app.tenant import install_tenant_isolation, set_current_tenant


def test_archive_record_and_tax_report():
    install_tenant_isolation()
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    set_current_tenant(1)
    previous = settings.upload_dir
    try:
        with tempfile.TemporaryDirectory() as directory:
            settings.upload_dir = directory
            db.add(models.CompanyInfo(name="归档测试企业"))
            expense = models.Account(code="6602", name="管理费用", category="profit", direction="debit")
            bank = models.Account(code="1002", name="银行存款", category="asset", direction="debit")
            db.add_all([expense, bank]); db.flush()
            voucher = models.Voucher(voucher_no="记-202607-001", voucher_date=date(2026, 7, 2),
                note="测试费用", status="posted", total_debit=Decimal("50"), total_credit=Decimal("50"),
                entries=[models.VoucherEntry(line_no=1, account=expense, debit=50, credit=0),
                         models.VoucherEntry(line_no=2, account=bank, debit=0, credit=50)])
            db.add(voucher); db.commit()
            application = models.ExpenseApplication()
            _apply_items(application, [SimpleNamespace(category="退款", account_id=expense.id,
                sub_account="", amount=Decimal("-50"), note="合同终止退款")])
            assert application.estimated_amount == Decimal("-50")
            reversal = reverse_voucher(voucher.id, db=db)
            assert reversal.voucher_date == datetime.now(ZoneInfo("Asia/Shanghai")).date()
            assert reversal.total_debit == Decimal("-50")
            reverse_voucher(voucher.id, reverse_date=date(2026, 8, 1), db=db)
            result = archive_export(ArchiveRequest(report_type="month", year=2026, month=7), db, None)
            archive_no = result.headers["X-Archive-No"]
            record = archive_records(archive_no, db, None)[0]
            assert (record["fonds_no"], record["catalog_no"], record["case_no"]) == (
                "CW-1", "2026-KM", archive_no.split("-")[-1])
            with zipfile.ZipFile(io.BytesIO(result.body)) as zf:
                names = zf.namelist()
                assert names.count("凭证封面.pdf") == 1
                assert len([name for name in names if name.endswith("子封面.pdf")]) == 1
                assert any("/费用科目/" in name and name.endswith(".pdf") for name in names)
            assert archive_record_download(archive_no, db, None).body == result.body
            assert archive_record_file_preview(archive_no, "凭证封面.pdf", db, None).body.startswith(b"%PDF")
            with zipfile.ZipFile(io.BytesIO(data_io.build_backup_zip(db))) as backup:
                payload = json.loads(backup.read("data.json"))
                assert payload["archive_exports"][0]["archive_no"] == archive_no
                assert backup.read(f"archives/{archive_no}.zip") == result.body

            date_result = archive_export(ArchiveRequest(report_type="year", year=2026, mode="date"), db, None)
            with zipfile.ZipFile(io.BytesIO(date_result.body)) as zf:
                assert len([name for name in zf.namelist() if name.endswith("子封面.pdf")]) >= 2

            filing = create_filing_from_report(FilingFromReport(report_type="quarterly", year=2026, quarter=3), db)
            assert filing.status == "pending" and filing.period == "2026Q3"
            assert filing.period_start == date(2026, 7, 1) and filing.period_end == date(2026, 9, 30)
    finally:
        settings.upload_dir = previous
        set_current_tenant(None)
        db.close()


def test_log_diff_only_keeps_changes():
    assert oplog._build_detail("PUT", {"note": "原备注", "reason": "同一事项"},
                              {"note": "新备注", "reason": "同一事项"}) == json.dumps(
                                  {"变更": {"note": {"改前": "原备注", "改后": "新备注"}}}, ensure_ascii=False)
    assert oplog._build_detail("PUT", None, {"note": "未知旧值"}) == ""
    assert oplog._build_detail("POST", None, {"comment": ""}) == ""
