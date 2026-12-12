from pathlib import Path


def test_connectivity_page_has_no_key_editor_or_apply_flow():
    source = (Path(__file__).resolve().parents[2] / "dashboard/web/src/pages/ConfigPage.tsx").read_text(encoding="utf-8")
    assert "/api/config/providers" in source
    assert "/test" in source
    assert "group/artetabot" in source
    assert "测试连通性" in source
    for removed in ("<input", "/apply", "/validate", "ConfirmDialog", "receipt", "restart-bot"):
        assert removed not in source
