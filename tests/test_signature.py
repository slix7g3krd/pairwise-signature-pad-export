import pytest
import web.signature as mod

CASES = [
    ("sig_canvas_map", (1,)),
    ("sig_width_physical", (1,)),
    ("sig_pressure_norm", (1,)),
    ("sig_clear_layer", (1,)),
    ("sig_export_fit", (1,)),
    ("sig_base_layer", (1,)),
    ("load_signature", (1,)),
    ("build_signature", (1,)),
    ("render_signature", (1,)),
    ("validate_signature", (1,)),
    ("metrics_signature", (1,)),
    ("audit_signature", (1,)),
    ("fallback_signature", (1,)),
    ("determinism_signature", (1,)),
    ("replay_signature", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
