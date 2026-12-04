from cred_app import intake


def _ord(**kw):
    return intake.section_order(kw)


def test_payer_step_is_third_when_credentialing_sold():
    for it in ({"sold_credentialing": 1}, {"sold_credentialing": 1, "sold_rcm": 1}, {"sold_credentialing": 1, "sold_consulting": 1}):
        o = intake.section_order(it)
        assert o[2] == 7 and o.count(7) == 1
        assert o[:2] == [10, 16]
        assert all(s in o for s in (1, 2, 3, 4, 5, 6))


def test_no_payer_step_without_credentialing():
    assert 7 not in _ord(sold_rcm=1)


def test_ids_stable_for_resume():
    assert intake.SECTIONS[7][1] == "Insurance plans (payers)" and 7 in intake.VALID_STEPS


def test_payer_step_handles_specialty_and_state_dependency():
    js = open("cred_app/static/wizard.js").read()
    assert "in Identity basics to see plans" in js
    assert 'IM && mode === "analyze" ? text("business.specialty"' in js
