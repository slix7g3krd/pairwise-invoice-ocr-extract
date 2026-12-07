import pytest
import ai.invoiceocr as mod

CASES = [
    ("ivo_amount_semantic", (1,)),
    ("ivo_code_checksum", (1,)),
    ("ivo_unique_dedup", (1,)),
    ("ivo_line_split", (1,)),
    ("ivo_pdf_textlayer", (1,)),
    ("ivo_confidence_tag", (1,)),
    ("load_invoiceocr", (1,)),
    ("build_invoiceocr", (1,)),
    ("render_invoiceocr", (1,)),
    ("validate_invoiceocr", (1,)),
    ("metrics_invoiceocr", (1,)),
    ("audit_invoiceocr", (1,)),
    ("fallback_invoiceocr", (1,)),
    ("determinism_invoiceocr", (1,)),
    ("replay_invoiceocr", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
