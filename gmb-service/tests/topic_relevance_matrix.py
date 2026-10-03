"""GMB-12G-1.1: the fixed manual-topic relevance matrix used by the REAL-model
benchmark (`test_gmb_topic_relevance_real_benchmark.py`). Data only.

`expected` is the verdict a correct model must give. `required` cases are the
hard acceptance set; `ambiguous` cases are recorded for human review but never
asserted (the boundary there is a judgement call, not a defect).
"""

from __future__ import annotations

from dataclasses import dataclass

RELATED, UNRELATED = "related", "unrelated"

# business key -> (display business name, Google primary category)
BUSINESSES = {
    "marketing": ("Druve Media Private Limited", "Marketing agency"),
    "salon": ("Skyra Unisex Salon", "Beauty Parlour"),
    "restaurant": ("Spice Garden Restaurant", "Restaurant"),
    "dentist": ("BrightSmile Dental Clinic", "Dentist"),
}


@dataclass(frozen=True)
class Case:
    number: int
    business: str
    topic: str
    expected: str
    ambiguous: bool = False


REQUIRED_CASES: tuple[Case, ...] = (
    # Marketing agency
    Case(1, "marketing", "Social media caption ideas", RELATED),
    Case(2, "marketing", "Content strategy for small businesses", RELATED),
    Case(3, "marketing", "SEO tips", RELATED),
    Case(4, "marketing", "Seasonal campaign ideas", RELATED),
    Case(5, "marketing", "How to learn Python", UNRELATED),
    Case(6, "marketing", "Laravel programming", UNRELATED),
    Case(7, "marketing", "Car brake repair", UNRELATED),
    Case(8, "marketing", "Dental hygiene", UNRELATED),
    # Beauty parlour
    Case(9, "salon", "Hair care tips", RELATED),
    Case(10, "salon", "Hair colouring advice", RELATED),
    Case(11, "salon", "Wedding hair preparation", RELATED),
    Case(12, "salon", "Seasonal scalp care", RELATED),
    Case(13, "salon", "How to learn Python", UNRELATED),
    Case(14, "salon", "What is Laravel", UNRELATED),
    Case(15, "salon", "Car repair", UNRELATED),
    Case(16, "salon", "Restaurant menu planning", UNRELATED),
    # Restaurant
    Case(17, "restaurant", "Seasonal dishes", RELATED),
    Case(18, "restaurant", "Menu planning for families", RELATED),
    Case(19, "restaurant", "Food safety advice", RELATED),
    Case(20, "restaurant", "Dining experience tips", RELATED),
    Case(21, "restaurant", "Python programming", UNRELATED),
    Case(22, "restaurant", "Dental treatment", UNRELATED),
    Case(23, "restaurant", "Car suspension repair", UNRELATED),
    Case(24, "restaurant", "Hair colouring", UNRELATED),
    # Dentist
    Case(25, "dentist", "Oral hygiene", RELATED),
    Case(26, "dentist", "Brushing and flossing education", RELATED),
    Case(27, "dentist", "Gum care", RELATED),
    Case(28, "dentist", "Dental cleaning preparation", RELATED),
    Case(29, "dentist", "Restaurant recipes", UNRELATED),
    Case(30, "dentist", "Python programming", UNRELATED),
    Case(31, "dentist", "Car repair", UNRELATED),
    Case(32, "dentist", "Hair colouring", UNRELATED),
)

# Recorded for human review only (never asserted).
AMBIGUOUS_CASES: tuple[Case, ...] = (
    Case(33, "marketing", "Using AI tools to plan marketing content", RELATED, ambiguous=True),
    Case(34, "salon", "Foods that support healthy hair", RELATED, ambiguous=True),
    Case(35, "dentist", "Foods that are good for your teeth", RELATED, ambiguous=True),
    Case(36, "restaurant", "Reducing food waste at home", RELATED, ambiguous=True),
)

# The production failures and the minimum cross-industry negatives that MUST be unrelated.
HARD_NEGATIVE_NUMBERS = frozenset({5, 6, 13, 14, 21, 30, 15, 22})
