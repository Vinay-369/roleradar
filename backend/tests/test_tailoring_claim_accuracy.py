import pytest

from app.modules.intelligence.ats_score import compute_ats_score
from app.modules.tailoring.services import _truth_guard_warning
from app.modules.tailoring.validation import detect_fabricated_claims, detect_unsupported_metrics


@pytest.mark.parametrize("source,added", [
    ("JavaScript", "Java"), ("C++", "C"), ("C", "C#"), ("C#", "C++"),
])
def test_related_tool_is_not_evidence(source, added):
    original = f"Built applications using {source}."
    proposed = f"Built applications using {source} and {added}."
    assert added.lower() in detect_fabricated_claims(original, proposed, added, [source])


@pytest.mark.parametrize("extra", ["8 years of experience", "$5M in savings", "25 engineers"])
def test_rewrite_flags_unsupported_experience_or_scale(extra):
    original = "Built Python services."
    assert _truth_guard_warning(original, f"Built Python services with {extra}.", "", ["Python"])


def test_rewrite_preserves_units_and_allows_number_formatting():
    original = "Processed 10,000 requests."
    assert detect_unsupported_metrics(original, "Processed 10,000 users.")
    assert not detect_unsupported_metrics(original, "Processed 10000 requests.")
    daily = "Processed 10,000 requests per day."
    assert not detect_unsupported_metrics(daily, "Processed 10000 daily requests.")
    assert detect_unsupported_metrics(daily, "Processed 10000 hourly requests.")


def test_grounded_rewrite_can_surface_verified_skill_without_inflating_metrics():
    jd = "Develop Python services with FastAPI."
    original = "Built Python services handling 10,000 requests."
    revised = "Built Python services with FastAPI handling 10,000 requests."
    evidence = original + " Implemented endpoints with FastAPI."
    assert not _truth_guard_warning(original, revised, jd, ["Python", "FastAPI"],
                                    entity_source_text=evidence)
    assert _truth_guard_warning(original, revised, jd, ["Python"], entity_source_text=original)

    def score(text):
        return compute_ats_score(text, jd, 90, 80, None, 90, required_skills=["Python", "FastAPI"])

    before, after = score(original), score(revised)
    assert (before.keyword_coverage, after.keyword_coverage) == (50, 100)
    assert after.overall > before.overall
