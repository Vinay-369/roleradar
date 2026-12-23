"""Controlled comparisons using synthetic resumes and structured job requirements."""
import pytest

from app.core.embeddings.tfidf_provider import TfidfEmbeddingProvider
from app.modules.intelligence.ats_score import compute_ats_score
from app.modules.jobs.skill_vocabulary import extract_skills_from_text
from app.modules.matching.engine import compute_match
from app.modules.resume.parsing.parseability import analyze_parseability
from app.modules.resume.parsing.recruiter_impact import analyze_recruiter_impact


BACKEND = ("Backend Developer", ["Python", "FastAPI", "PostgreSQL"],
           "Build web services in Python. Maintain FastAPI endpoints and PostgreSQL databases.")
DATA = ("Data Analyst", ["Python", "Excel", "Tableau"],
        "Prepare sales reports with Excel and Tableau. Automate data cleaning in Python.")
DESIGN = ("Graphic Designer", ["Photoshop", "Illustrator"],
          "Create print artwork and brand assets with Illustrator and Photoshop.")


def evaluate(profile, job, minimum=2, extra=""):
    role, skills, bullet = profile
    title, required, description = job
    text = f"""Sam Lee
sam@example.com | 555-010-0123
SUMMARY
{role} with three years of experience delivering projects for retail clients.
SKILLS
{', '.join(skills)} {extra}
EXPERIENCE
{role} | Example Studio | January 2022 - December 2024
- {bullet}
- Led a team of four to deliver 12 client projects ahead of schedule.
EDUCATION
Bachelor of Science | Example University | 2021"""
    match = compute_match(
        {"skills": extract_skills_from_text(text), "target_roles": [role], "experience_years": 3},
        {"title": title, "skills_required": required, "experience_min": minimum},
        TfidfEmbeddingProvider(),
    )
    ats = compute_ats_score(
        text, description, analyze_parseability(text, [], "docx", False).score,
        analyze_recruiter_impact([s[2:] for s in text.splitlines() if s.startswith("- ")]).score,
        match.skill_score, match.role_score, required_skills=required,
    )
    return match.overall_score, ats.overall, ats.over_optimization_warning, match.skill_score


DEV = (*BACKEND[:2], "Built payment services that reduced latency by 30%.")
ANALYST = (*DATA[:2], "Automated weekly sales reporting and saved 12 hours per month.")
ARTIST = (*DESIGN[:2], "Designed retail campaigns that increased store visits by 20%.")


@pytest.mark.parametrize("job,profiles", [
    (BACKEND, [DEV, ANALYST, ARTIST]),
    (DATA, [ANALYST, DEV, ARTIST]),
    (DESIGN, [ARTIST, DEV]),
])
def test_direct_then_transferable_then_unrelated(job, profiles):
    results = [evaluate(profile, job) for profile in profiles]
    print(job[0], results)
    assert results[0][3] == 100
    for stronger, weaker in zip(results, results[1:]):
        assert stronger[0] > weaker[0]
        assert stronger[1] > weaker[1]
        assert not stronger[2]


def test_experience_shortfall_reduces_job_match():
    assert evaluate(DEV, BACKEND, minimum=8)[0] < evaluate(DEV, BACKEND)[0]


def test_excel_as_a_verb_is_not_a_spreadsheet_skill():
    assert "Excel" not in extract_skills_from_text("I excel at teamwork.")
    assert "Excel" in extract_skills_from_text("Used Microsoft Excel in monthly reporting.")


@pytest.mark.parametrize("description", [BACKEND[2], "Build reliable web services."])
def test_repetition_lowers_ats_without_improving_match(description):
    job = (*BACKEND[:2], description)
    clean = evaluate(DEV, job)
    stuffed = evaluate(DEV, job, extra="Python. " * 20)
    assert stuffed[2] and not clean[2]
    assert stuffed[1] < clean[1]
    assert stuffed[0] == clean[0]
