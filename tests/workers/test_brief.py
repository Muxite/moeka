from nanobot.workers.brief import compose_brief


def test_owner_words_travel_verbatim_even_when_the_summary_drops_a_constraint():
    owner = "Add --dry-run. Do not touch the config loader."
    brief = compose_brief("Add a --dry-run flag.", owner_text=owner)
    assert owner in brief and "outrank" in brief


def test_no_duplicate_when_request_already_has_the_owner_text():
    owner = "Fix the typo in README."
    assert compose_brief(f"Task: {owner}", owner_text=owner).count(owner) == 1
