"""GMB-AUTOFIX P3.3: the services content validator (`app.services.fix.service_validation`).

Pure: no database, no network, never Google. Every rule is tested at its boundary, with owner-supplied versus
invented facts, Unicode, malformed input and immutability.
"""

from __future__ import annotations

import ast
import copy
import unicodedata
from dataclasses import replace
from pathlib import Path

import pytest

from app.services.fix.description import DescriptionFacts
from app.services.fix.service_merge import DescriptionFill, NewCatalogueService, NewCustomService, ServicesChange
from app.services.fix.service_validation import (
    CUSTOM_DESCRIPTION_MAX,
    FREE_FORM,
    MESSAGES,
    NAME_MAX,
    STRUCTURED,
    STRUCTURED_DESCRIPTION_MAX,
    ExistingService,
    ServicesFacts,
    catalogue_from_categories,
    existing_services,
    known_places_from,
    validate_services_change,
)

PLUMBER, HEATING, BAKERY = "categories/gcid:plumber", "categories/gcid:heating_contractor", "categories/gcid:bakery"

FACTS = ServicesFacts(
    location_categories=(PLUMBER, HEATING),
    eligible_service_types={
        PLUMBER: frozenset({"job_type_id:drain_cleaning", "job_type_id:water_heater_install", "job_type_id:leak_repair"}),
        HEATING: frozenset({"job_type_id:radiator_repair"}),
    },
    service_type_names={"job_type_id:drain_cleaning": "Drain cleaning",
                        "job_type_id:water_heater_install": "Water heater installation",
                        "job_type_id:leak_repair": "Leak repair", "job_type_id:radiator_repair": "Radiator repair"},
    owner_entered_names=("Emergency call-outs", "Tap fitting", "Boiler checks", "Underfloor heating",
                         "Café & décor touch-ups", "Children’s tap guards", "नल मरम्मत"),
    existing=(ExistingService(STRUCTURED, "Drain cleaning"), ExistingService(FREE_FORM, "Boiler checks"),
              ExistingService(None, None), ExistingService(STRUCTURED, "Leak repair")),
    known_places=("Pune", "Kothrud", "Baner", "Maharashtra"),
    grounding=DescriptionFacts(
        business_name="Sharma Plumbing", categories=("Plumber", "Heating contractor"), locality="Pune",
        service_area=("Kothrud", "Baner"), language="en", owner_services=("Emergency call-outs", "Tap fitting"),
        context_description="Family plumbing business since 2010. Licensed and insured plumbers."),
)


def _v(change: ServicesChange, facts: ServicesFacts = FACTS):
    return validate_services_change(change, facts)


def _codes_of_name(name: str, facts: ServicesFacts = FACTS) -> set[str]:
    return set(_v(ServicesChange(additions=(NewCustomService(PLUMBER, name),)), facts).codes)


def _codes_of_description(text: str, *, custom: bool = False, facts: ServicesFacts = FACTS) -> set[str]:
    addition = (NewCustomService(PLUMBER, "Tap fitting", text) if custom
                else NewCatalogueService("job_type_id:drain_cleaning", text))
    return set(_v(ServicesChange(additions=(addition,)), facts).codes)


GOOD = ServicesChange(
    additions=(NewCatalogueService("job_type_id:water_heater_install", "Installs and replaces water heaters."),
               NewCatalogueService("job_type_id:radiator_repair"),
               NewCustomService(HEATING, "Underfloor heating", "Installs underfloor heating in homes across Pune.")),
    fills=(DescriptionFill(3, "Finds and repairs leaking pipes and taps."),),
)


def test_a_well_formed_change_has_no_issues():
    result = _v(GOOD)
    assert result.ok and result.issues == () and result.errors() == []


# ======================================================================================= boundaries
@pytest.mark.parametrize("length, ok", [(NAME_MAX, True), (NAME_MAX + 1, False)])
def test_custom_name_length_boundary(length, ok):
    name = ("Tap fitting " * 20)[:length - 1].rstrip() + "s"
    name = name + "s" * (length - len(name))
    assert len(name) == length
    facts = replace(FACTS, owner_entered_names=(name,))
    assert ("too_long" in _codes_of_name(name, facts)) is (not ok)


@pytest.mark.parametrize("custom, limit", [(False, STRUCTURED_DESCRIPTION_MAX), (True, CUSTOM_DESCRIPTION_MAX)])
@pytest.mark.parametrize("delta, ok", [(0, True), (1, False)])
def test_description_length_boundaries(custom, limit, delta, ok):
    text = ("Cleans blocked drains and pipes. " * 20)[:limit + delta]
    text = text.rstrip() + "x" * (limit + delta - len(text.rstrip()))
    assert len(text) == limit + delta and text == text.strip()
    assert ("too_long" in _codes_of_description(text, custom=custom)) is (not ok)


def test_limits_are_the_approved_values():
    assert (NAME_MAX, STRUCTURED_DESCRIPTION_MAX, CUSTOM_DESCRIPTION_MAX) == (140, 300, 250)


@pytest.mark.parametrize("index, limit", [(3, STRUCTURED_DESCRIPTION_MAX), (1, CUSTOM_DESCRIPTION_MAX)])
def test_a_fill_uses_the_limit_of_the_existing_services_kind(index, limit):
    over = "a" * (limit + 1)
    assert "too_long" in _v(ServicesChange(fills=(DescriptionFill(index, over),))).codes
    assert "too_long" not in _v(ServicesChange(fills=(DescriptionFill(index, "a" * limit),))).codes


def test_catalogue_and_custom_descriptions_differ_only_where_google_does():
    text = "Clears blocked drains. " * 11 + "Done."  # 258 characters: inside 300, outside 250
    assert CUSTOM_DESCRIPTION_MAX < len(text) <= STRUCTURED_DESCRIPTION_MAX
    assert "too_long" not in _codes_of_description(text, custom=False)
    assert "too_long" in _codes_of_description(text, custom=True)


def test_unicode_lengths_count_code_points_of_nfc_text():
    name = "é" * NAME_MAX  # NFC: one code point each
    assert "too_long" not in _codes_of_name(name, replace(FACTS, owner_entered_names=(name,)))
    decomposed = unicodedata.normalize("NFD", "Café & décor touch-ups")
    assert "not_normalized" in _codes_of_name(decomposed, replace(FACTS, owner_entered_names=(decomposed,)))


# ======================================================================================= empty / whitespace
@pytest.mark.parametrize("name", ["", " ", "\t\n "])
def test_an_empty_or_whitespace_name_is_rejected(name):
    assert _codes_of_name(name) == {"empty"}


@pytest.mark.parametrize("text", ["", "   ", "\n\t"])
def test_an_empty_or_whitespace_description_is_rejected(text):
    assert _codes_of_description(text) == {"empty"}
    assert _v(ServicesChange(fills=(DescriptionFill(3, text),))).codes == ("empty",)


def test_a_description_is_optional_on_an_addition_but_required_on_a_fill():
    assert _v(ServicesChange(additions=(NewCatalogueService("job_type_id:leak_repair"),))).ok
    assert _v(ServicesChange(fills=(DescriptionFill(3, None),))).codes == ("invalid",)


@pytest.mark.parametrize("value", [" Tap fitting", "Tap fitting ", "\tTap fitting"])
def test_surrounding_whitespace_is_reported_never_trimmed(value):
    assert "untrimmed" in _codes_of_name(value, replace(FACTS, owner_entered_names=(value.strip(),)))


# ======================================================================================= links, phones, markup
@pytest.mark.parametrize("text, code", [
    ("See www.sharmaplumbing.com", "contains_url"),
    ("Visit https://sharma.in/drains", "contains_url"),
    ("Book at sharmaplumbing.in", "contains_url"),
    ("SEE WWW.SHARMA.COM", "contains_url"),
    ("Call 98765 43210", "contains_phone"),
    ("Call +91-98765-43210", "contains_phone"),
    ("Call (020) 2567 8901", "contains_phone"),
    ("Mail info@sharma.com", "contains_email"),
    ("Drains <b>fast</b>", "contains_html"),
])
def test_links_phone_numbers_emails_and_markup_are_rejected(text, code):
    assert code in _codes_of_description(text)
    assert code in _codes_of_name(text, replace(FACTS, owner_entered_names=(text,)))


# ======================================================================================= promotional wording
@pytest.mark.parametrize("text, code", [
    ("Best drain cleaning", "promotional_language"),
    ("Cheapest repairs", "promotional_language"),
    ("#1 plumber", "promotional_language"),
    ("Number one for leaks", "ranking_claim"),
    ("Top rated service", "promotional_language"),
    ("Summer sale on taps", "promotional_language"),
    ("Guaranteed fix", "ranking_claim"),
    ("We guarantee results", "ranking_claim"),
    ("Award-winning plumbers", "unsupported_claim"),
    ("Most trusted plumbers", "unsupported_claim"),
    ("Fast repairs!!", "excessive_punctuation"),
    ("Really??", "excessive_punctuation"),
])
def test_promotional_wording_is_rejected(text, code):
    assert code in _codes_of_description(text)
    assert code in _codes_of_name(text, replace(FACTS, owner_entered_names=(text,)))


@pytest.mark.parametrize("text, code", [
    ("Pune's finest plumbers", "promotional_language"),
    ("Top quality work", "promotional_language"),
    ("Unbeatable service", "promotional_language"),
    ("Lowest rates around", "promotional_language"),
    ("Best-in-class drains", "promotional_language"),
    ("Reach us on WhatsApp", "contact_solicitation"),
    ("Call us for a visit", "contact_solicitation"),
    ("Book now for Monday", "contact_solicitation"),
    ("See sharma[dot]com", "contains_url"),
    ("See sharma dot in", "contains_url"),
    ("bеst drain cleaning", "mixed_script"),  # Cyrillic "е" inside a Latin word
    ("Drаin cleaning", "mixed_script"),  # Cyrillic "а"
])
def test_adversarial_variants_found_by_probing_are_rejected(text, code):
    assert code in _codes_of_description(text)
    assert code in _codes_of_name(text, replace(FACTS, owner_entered_names=(text,)))


@pytest.mark.parametrize("text", ["Leak-free joints on every repair.", "Hassle-free tap replacement.",
                                  "Emergency call-outs at night.", "Explains the work in plain terms.",
                                  "Чистка труб", "Καθαρισμός σωλήνων"])
def test_ordinary_text_near_those_rules_is_accepted(text):
    facts = replace(FACTS, grounding=replace(FACTS.grounding, language=None))  # no language rule for this check
    assert _codes_of_description(text, facts=facts) == set()


def test_capitals_for_emphasis_only_matter_in_longer_descriptions():
    assert "excessive_capitals" in _codes_of_description("WE CLEAN EVERY BLOCKED DRAIN QUICKLY")
    assert "excessive_capitals" not in _codes_of_description("AC and RO servicing")  # short: acronyms are normal
    assert _codes_of_name("AC & RO repair", replace(FACTS, owner_entered_names=("AC & RO repair",))) == set()


# ======================================================================================= places
@pytest.mark.parametrize("name", ["Drain cleaning Pune", "Kothrud tap fitting", "Plumbing in Mumbai",
                                  "Repairs near Shivaji Nagar"])
def test_service_names_never_carry_place_names(name):
    assert "contains_place" in _codes_of_name(name, replace(FACTS, owner_entered_names=(name,)))


@pytest.mark.parametrize("text, ok", [
    ("Serving homes in Kothrud and Baner.", True),  # places on the Google profile
    ("Available across Pune.", True),
    ("Same-day visits in Mumbai.", False),  # not on the profile, not in the owner's details
    ("Serving New Delhi offices.", False),
    ("Explained in English or Hindi.", True),  # languages are not places
    ("Visits in March and April.", True),  # months are not places
])
def test_descriptions_may_only_name_places_the_facts_support(text, ok):
    assert ("unsupported_place" in _codes_of_description(text)) is (not ok)


def test_an_owner_fact_can_support_a_place():
    facts = replace(FACTS, grounding=replace(FACTS.grounding, context_description="We also cover Hinjewadi."))
    assert "unsupported_place" not in _codes_of_description("Visits in Hinjewadi.", facts=facts)
    assert "unsupported_place" in _codes_of_description("Visits in Hinjewadi.")


# ======================================================================================= owner vs invented facts
@pytest.mark.parametrize("text, code, supported", [
    ("Trusted since 2010.", "unsupported_number", True),  # the owner's details say 2010
    ("Trusted since 1995.", "unsupported_number", False),
    ("Licensed plumbers on every visit.", "unsupported_claim_term", True),  # the owner says licensed
    ("Fully insured work.", "unsupported_claim_term", True),
    ("Certified technicians.", "unsupported_claim_term", False),
    ("Comes with a warranty.", "unsupported_claim_term", False),
    ("Our experts fix it.", "unsupported_claim_term", False),
    ("Fixed for 500 rupees.", "unsupported_number", False),
])
def test_only_owner_or_google_facts_may_be_stated(text, code, supported):
    assert (code in _codes_of_description(text)) is (not supported)


def test_an_owner_fact_makes_a_credential_statable():
    facts = replace(FACTS, grounding=replace(FACTS.grounding, context_description="Every job has a 1 year warranty."))
    assert "unsupported_claim_term" not in _codes_of_description("Comes with a warranty.", facts=facts)
    assert "unsupported_number" not in _codes_of_description("A 1 year warranty on every job.", facts=facts)


@pytest.mark.parametrize("text", ["Visits from ₹500.", "Rs. 300 per tap", "INR 1500", "Only $20", "500/- per hour",
                                  "Fees vary by job.", "Ask about our pricing.", "Seasonal discounts."])
def test_prices_never_go_into_a_description(text):
    assert "contains_price" in _codes_of_description(text)


def test_we_offer_is_ordinary_prose():
    assert _codes_of_description("We offer drain cleaning for homes.") == set()


def test_forbidden_topics_and_language_follow_the_owner_details():
    facts = replace(FACTS, grounding=replace(FACTS.grounding, forbidden_topics=("gas lines",)))
    assert "forbidden_topic" in _codes_of_description("We also handle gas lines.", facts=facts)
    assert "language_mismatch" in _codes_of_description("नालियों की सफाई और मरम्मत")
    hindi = replace(FACTS, grounding=replace(FACTS.grounding, language="hi"))
    assert "language_mismatch" not in _codes_of_description("नालियों की सफाई और मरम्मत", facts=hindi)


def test_keyword_stuffing_is_rejected():
    assert "keyword_stuffing" in _codes_of_description("Drain cleaning Pune, drain cleaning Pune, drain cleaning Pune.")


# ======================================================================================= custom names
def test_a_custom_name_must_be_one_the_owner_entered():
    assert "name_not_owner_entered" in _codes_of_name("Pipe relining")  # e.g. an AI-suggested name
    assert _codes_of_name("Pipe relining", replace(FACTS, owner_entered_names=("Pipe relining",))) == set()
    assert _codes_of_name("tap   FITTING") == set()  # spacing and case are not a different name


@pytest.mark.parametrize("name, code", [
    ("Tap fitting 🔧", "contains_emoji"),
    ("Tap fitting ★", "contains_emoji"),
    ("Tap\nfitting", "control_characters"),
    ("Tap​fitting", "control_characters"),  # zero-width space
    ("Tap fitting‮", "control_characters"),  # right-to-left override
])
def test_names_reject_symbols_and_hidden_characters(name, code):
    assert code in _codes_of_name(name, replace(FACTS, owner_entered_names=(name,)))


@pytest.mark.parametrize("name", ["Café & décor touch-ups", "Children’s tap guards", "नल मरम्मत"])
def test_ordinary_unicode_and_punctuation_are_accepted_in_owner_names(name):
    assert _codes_of_name(name) == set()


def test_a_description_may_contain_a_line_break_but_no_other_control_character():
    assert "control_characters" not in _codes_of_description("Blocked drains.\nLeaking taps.")
    assert "control_characters" in _codes_of_description("Blocked drains.\u0007")


# ======================================================================================= categories
@pytest.mark.parametrize("service_type, facts_over, code", [
    ("job_type_id:bread_baking", {}, "service_type_not_eligible"),  # catalogue fully known, not listed
    ("job_type_id:leak_repair", {"eligible_service_types": None}, "category_eligibility_unknown"),
    ("job_type_id:bread_baking", {"eligible_service_types": {PLUMBER: frozenset({"job_type_id:leak_repair"})}},
     "category_eligibility_unknown"),  # the heating catalogue couldn't be read: it might list it
    ("job_type_id:leak_repair", {"location_categories": ()}, "category_eligibility_unknown"),
])
def test_catalogue_services_must_belong_to_the_locations_categories(service_type, facts_over, code):
    facts = replace(FACTS, **facts_over)
    assert _v(ServicesChange(additions=(NewCatalogueService(service_type),)), facts).codes == (code,)


def test_a_service_found_in_one_known_category_is_eligible_even_if_another_is_unknown():
    facts = replace(FACTS, eligible_service_types={PLUMBER: frozenset({"job_type_id:leak_repair"})})
    assert _v(ServicesChange(additions=(NewCatalogueService("job_type_id:leak_repair"),)), facts).ok


def test_a_service_from_an_additional_category_is_eligible():
    assert _v(ServicesChange(additions=(NewCatalogueService("job_type_id:radiator_repair"),))).ok


@pytest.mark.parametrize("category, code", [(BAKERY, "category_not_on_location"), ("", "category_invalid"),
                                            (None, "category_invalid")])
def test_custom_services_must_use_a_category_of_the_location(category, code):
    assert code in _v(ServicesChange(additions=(NewCustomService(category, "Tap fitting"),))).codes


def test_the_catalogue_is_built_only_from_the_locations_own_categories():
    response = [
        {"name": PLUMBER, "serviceTypes": [{"serviceTypeId": "job_type_id:leak_repair", "displayName": "Leak repair"}]},
        {"name": BAKERY, "serviceTypes": [{"serviceTypeId": "job_type_id:bread", "displayName": "Bread"}]},
        {"name": HEATING},  # no serviceTypes key: Google lists none
    ]
    eligible, names = catalogue_from_categories(response, (PLUMBER, HEATING))
    assert eligible == {PLUMBER: frozenset({"job_type_id:leak_repair"}), HEATING: frozenset()}
    assert names == {"job_type_id:leak_repair": "Leak repair"}  # nothing taken from the unrelated category


@pytest.mark.parametrize("response, expected", [
    (None, None), ("x", None), ({"categories": []}, None),
    ([{"name": PLUMBER, "serviceTypes": "x"}], {}),  # malformed -> unknown, not "lists none"
    ([{"name": PLUMBER, "serviceTypes": ["x"]}], {}),
    ([], {}),  # no location category came back -> all unknown
])
def test_an_unreadable_catalogue_leaves_eligibility_unknown(response, expected):
    eligible, _ = catalogue_from_categories(response, (PLUMBER,))
    assert eligible == expected


# ======================================================================================= cap and malformed input
def test_at_most_ten_additions():
    ten = tuple(NewCatalogueService("job_type_id:leak_repair") for _ in range(10))
    assert "too_many_additions" not in _v(ServicesChange(additions=ten)).codes
    eleven = ten + (NewCatalogueService("job_type_id:leak_repair"),)
    result = _v(ServicesChange(additions=eleven))
    assert result.codes.count("too_many_additions") == 1
    assert result.issues[0].target == "change" and result.issues[0].field == "additions"


@pytest.mark.parametrize("change, facts, code", [
    ("not a change", FACTS, "change_invalid"),
    (ServicesChange(), "not facts", "change_invalid"),
    (ServicesChange(), FACTS, "change_empty"),
    (ServicesChange(additions=({"structuredServiceItem": {}},)), FACTS, "addition_invalid"),
    (ServicesChange(additions=(NewCatalogueService(""),)), FACTS, "service_type_invalid"),
    (ServicesChange(additions=(NewCatalogueService(" job_type_id:leak_repair"),)), FACTS, "service_type_invalid"),
    (ServicesChange(additions=(NewCatalogueService(None),)), FACTS, "service_type_invalid"),
    (ServicesChange(additions=(NewCustomService(PLUMBER, 123),)), FACTS, "invalid"),
    (ServicesChange(fills=(DescriptionFill(True, "x"),)), FACTS, "fill_invalid"),
    (ServicesChange(fills=(DescriptionFill(9, "x"),)), FACTS, "fill_index_invalid"),
    (ServicesChange(fills=(DescriptionFill(-1, "x"),)), FACTS, "fill_index_invalid"),
    (ServicesChange(fills=(DescriptionFill(2, "x"),)), FACTS, "fill_target_unrecognised"),
    (ServicesChange(fills=("x",)), FACTS, "fill_invalid"),
])
def test_malformed_input_is_reported_not_skipped(change, facts, code):
    assert code in validate_services_change(change, facts).codes


def test_issues_are_machine_readable_and_every_code_has_a_message():
    bad = ServicesChange(additions=(NewCustomService(BAKERY, "Best plumbing in Mumbai 🔧", "Call 98765 43210!!"),
                                    NewCatalogueService("job_type_id:bread")),
                         fills=(DescriptionFill(9, "x"),))
    result = _v(bad)
    assert not result.ok
    for err in result.errors():
        assert set(err) == {"code", "target", "field", "message"} and err["message"] == MESSAGES[err["code"]]
    targets = {(i.target, i.field) for i in result.issues}
    assert ("addition[0]", "category") in targets and ("addition[0]", "display_name") in targets
    assert ("addition[0]", "description") in targets and ("addition[1]", "service_type_id") in targets
    assert ("fill[0]", "index") in targets


def _emitted_codes() -> set[str]:
    """Every code the module can emit: `codes.append("x")`, `add(["x"], ...)`, and the string literals returned
    by the rule functions (`return ["x"]`, `return "x"`)."""
    source = Path(__file__).resolve().parents[1] / "app" / "services" / "fix" / "service_validation.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    out: set[str] = set()

    def strings(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.add(node.value)
        elif isinstance(node, ast.List):
            for e in node.elts:
                strings(e)

    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "append" \
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "codes" and n.args:
            strings(n.args[0])
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "add" and n.args:
            strings(n.args[0])
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "ValidationIssue" and n.args:
            strings(n.args[0])
        elif isinstance(n, ast.Return) and n.value is not None:
            strings(n.value)
    return out


def test_every_code_the_module_can_emit_has_a_message():
    emitted = _emitted_codes()
    assert len(emitted) >= 30  # the collector really found the codes
    assert emitted - set(MESSAGES) == set()


# ======================================================================================= immutability, separation
def test_validation_never_mutates_its_inputs_or_truncates():
    change = ServicesChange(additions=(NewCustomService(PLUMBER, "Tap fitting", "x" * 400),),
                            fills=(DescriptionFill(3, "Finds leaks."),))
    facts = copy.deepcopy(FACTS)
    before_change, before_facts = copy.deepcopy(change), copy.deepcopy(facts)
    result = validate_services_change(change, facts)
    assert "too_long" in result.codes
    assert change == before_change and facts == before_facts
    assert change.additions[0].description == "x" * 400  # nothing truncated


def test_the_validator_is_separate_from_the_merge_and_the_google_client():
    source = (Path(__file__).resolve().parents[1] / "app" / "services" / "fix" / "service_validation.py")
    tree = ast.parse(source.read_text(encoding="utf-8"))
    imported = {(n.module, a.name) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    modules = {m for m, _ in imported}
    assert "app.services.google_client" not in modules
    from_merge = {name for m, name in imported if m == "app.services.fix.service_merge"}
    assert from_merge <= {"MAX_NEW_SERVICES", "DescriptionFill", "NewCatalogueService", "NewCustomService",
                          "ServicesChange"}  # the change types only — never merge() or the pre-write check


# ======================================================================================= helpers
def test_existing_services_are_described_by_kind_and_name():
    items = [{"structuredServiceItem": {"serviceTypeId": "job_type_id:leak_repair"}},
             {"freeFormServiceItem": {"category": PLUMBER, "label": {"displayName": "Boiler checks"}}},
             {"freeFormServiceItem": {"category": PLUMBER}}, {"other": 1}]
    assert existing_services(items, FACTS.service_type_names) == (
        ExistingService(STRUCTURED, "Leak repair"), ExistingService(FREE_FORM, "Boiler checks"),
        ExistingService(None, None), ExistingService(None, None))


def test_known_places_come_from_googles_address_and_service_area():
    profile = {"storefrontAddress": {"locality": "Pune", "administrativeArea": "Maharashtra", "postalCode": "411038"},
               "serviceArea": {"places": {"placeInfos": [{"placeName": "Kothrud"}, {"placeName": "Pune"}, {}]}}}
    assert known_places_from(profile) == ("Pune", "Maharashtra", "Kothrud")
    assert known_places_from(None) == () and known_places_from({}) == ()
