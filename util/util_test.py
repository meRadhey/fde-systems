from decimal import Decimal
from util.currency import clean_currency_to_decimal, verify_line_item
from util.ast_visitor import (
    find_cross_service_imports,
    find_illegal_imports,
    scan_services_visibility,
)
from util.text_sanitizer import sanitize_whitespace

def test_currency_cleaning():
    assert clean_currency_to_decimal("₹ 1,500.50") == Decimal("1500.50")
    assert verify_line_item(qty=2, rate=500.0, claimed_amount=1000.0) is True
    assert verify_line_item(qty=2, rate=500.0, claimed_amount=999.0) is False

def test_ast_visitor():
    code = "import banned_db\nimport os"
    violations = find_illegal_imports(code, ["banned_db"])
    assert len(violations) == 1
    assert "banned_db" in violations[0]

def test_cross_service_visibility_negative(tmp_path):
    code = (
        "import services.botmart\n"
        "from services.idfc_dispute import statutory_engine\n"
        "from services import portfolio\n"
    )
    violations = find_cross_service_imports(
        code,
        owner_service="vqlake",
        package_parts=("services", "vqlake"),
    )
    assert len(violations) == 3

    vqlake_dir = tmp_path / "services" / "vqlake"
    vqlake_dir.mkdir(parents=True)
    (vqlake_dir / "bad_imports.py").write_text(
        "import services.botmart\nfrom services.idfc_dispute import dispute_fsm\n",
        encoding="utf-8",
    )
    errors = scan_services_visibility(tmp_path)
    assert len(errors) == 2
    assert all("VISIBILITY_BOUNDARY_VIOLATION" in err for err in errors)

def test_cross_service_visibility_positive(tmp_path):
    code = (
        "import base.memory\n"
        "from net.http import fetch\n"
        "from util.currency import verify_line_item\n"
        "from production.slack_notifier import send_slack_alert\n"
        "from services.vqlake.models import LedgerEntry\n"
        "from .ssot_store import SSOTStore\n"
    )
    violations = find_cross_service_imports(
        code,
        owner_service="vqlake",
        package_parts=("services", "vqlake"),
    )
    assert violations == []

    vqlake_dir = tmp_path / "services" / "vqlake"
    vqlake_dir.mkdir(parents=True)
    (vqlake_dir / "good_imports.py").write_text(code, encoding="utf-8")
    assert scan_services_visibility(tmp_path) == []

def test_text_sanitizer():
    assert sanitize_whitespace("  hello   world  \n\t") == "hello world"
