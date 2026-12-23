import pytest

from app.modules.intelligence.ats_score import compute_ats_score


def score(resume, jd, skills=None):
    return compute_ats_score(resume, jd, 90, 90, None, 90, required_skills=skills)


@pytest.mark.parametrize("language", ["C", "C++", "C#"])
def test_languages_are_separate_requirements(language):
    skills = ["C", "C++", "C#"]
    result = score(language, "Systems developer", skills)
    assert result.required_skills == 33
    assert result.keyword_coverage == 33
    for other in skills:
        expected = 100 if language == other else 0
        assert score(language, "Systems developer", [other]).required_skills == expected


def test_dotnet_in_pasted_description_requires_technical_evidence():
    jd = "Developer with .NET experience"
    strong = score("Built services with .NET.", jd)
    weak = score("Reported net income.", jd)
    assert strong.required_skills == 100
    assert weak.required_skills == 0
    assert strong.overall > weak.overall
