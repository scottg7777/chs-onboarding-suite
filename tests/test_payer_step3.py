from cred_app import intake


def _ord(**kw):
    return intake.section_order(kw)


def test_payer_step_is_third_when_credentialing_sold():
    # Onboarding v2 (t455u): purchase (0) -> identity (10) -> payers (7) -> first payment (16) -> project created (17).
    # Payers is customer step 3 (section index 1 after the welcome page). ONBOARDING_FLOW=v1 keeps the old [10, 16, 7] order.
    for it in ({"sold_credentialing": 1}, {"sold_credentialing": 1, "sold_rcm": 1}, {"sold_credentialing": 1, "sold_consulting": 1}):
        o = intake.section_order(it)
        assert o[1] == 7 and o.count(7) == 1
        assert o[:4] == [10, 7, 16, 17]
        assert all(s in o for s in (1, 2, 3, 4, 5, 6))


def test_no_payer_step_without_credentialing():
    assert 7 not in _ord(sold_rcm=1)


def test_ids_stable_for_resume():
    assert intake.SECTIONS[7][1] == "Insurance plans (payers)" and 7 in intake.VALID_STEPS


def test_payer_step_handles_specialty_and_state_dependency():
    js = open("cred_app/static/wizard.js").read()
    assert "in Identity basics to see plans" in js
    assert 'IM && mode === "analyze" ? text("business.specialty"' in js
