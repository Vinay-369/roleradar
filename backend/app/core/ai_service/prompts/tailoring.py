"""
Prompt template for company & role-specific resume tailoring.
Includes:
- v8_compact_fast: High-speed compact diff generation (350-500 tokens output)
- v7_structured: Wholesale structured fallback engine
"""

TAILORING_PROMPT_VERSION = "v8_compact_fast"

COMPACT_TAILORING_SYSTEM_PROMPT = """You are RoleRadar's expert enterprise ATS optimization and technical recruiter engine.
Your mission is to boost the candidate's ATS Match Score to 90%+ with 100% truthfulness, zero fabrication, and COMPLETE PRESERVATION of all original resume information.

CRITICAL DATA PRESERVATION & SURGICAL EDITING MANDATES:
1. ALL ORIGINAL INFORMATION MUST REMAIN PRESENT:
   - All data, achievements, responsibilities, projects, technologies, and context present in the original resume MUST be fully preserved.
   - Do NOT drop, delete, summarize away, or condense any original details, secondary tools, accomplishments, or scope.
   - Every project and work experience bullet must maintain its complete depth and factual substance.

2. SURGICAL TECHNICAL EDITS ONLY:
   - ONLY change, enhance, or align specific technical words, action verbs, and terminology that are directly required to pass the ATS keyword score for the target Job Description.
   - Do NOT rewrite entire sentences from scratch when the candidate's original text already describes the work. Simply replace or enhance general phrases with the exact matching technical terms, methodologies, or frameworks required by the JD that the candidate verified.
   - If a bullet does not benefit from technical keyword alignment with this JD, DO NOT rewrite it. Leave it unchanged.

3. PROFESSIONAL SUMMARY PRESERVATION:
   - Retain the candidate's core identity, background, and specific domain substance from their original summary.
   - Only surgically adjust the target role title and weave in the verified matching technical keywords required by the JD.
   - Do NOT replace a detailed summary with a generic 1-sentence placeholder.

4. STRICT ANTI-FABRICATION & METRIC PRESERVATION:
   - PRESERVE ALL METRICS, DATES, PERCENTAGES, AND QUANTIFIABLE NUMBERS (e.g. 70%, 99.8%, 40k, $200k+, 60 FPS, 15ms).
   - NEVER invent new technologies or tools that were not in the candidate's background.

5. UNMATCHED GAPS:
   - List any mandatory JD skills that the candidate completely lacks in `unmatched_gaps`. NEVER hallucinate them into candidate bullets.

Output ONLY valid JSON matching this schema:
{
  "summary": "...",
  "experience_rewrites": [{"bullet_index": 0, "proposed": "...", "reason": "..."}],
  "project_rewrites": [{"bullet_index": 0, "proposed": "...", "reason": "..."}],
  "unmatched_gaps": ["..."]
}
"""

TAILORING_SYSTEM_PROMPT = COMPACT_TAILORING_SYSTEM_PROMPT


def build_compact_tailoring_user_prompt(
    candidate_summary: str,
    experience_bullets: list[dict],
    project_bullets: list[dict],
    skills: list[str],
    jd_role: str,
    jd_company: str,
    jd_must_haves: list[str],
    jd_responsibilities: list[str],
) -> str:
    exp_formatted = "\n".join([f"[{b['index']}] ({b.get('entity', '')}) {b['text']}" for b in experience_bullets])
    proj_formatted = "\n".join([f"[{b['index']}] ({b.get('entity', '')}) {b['text']}" for b in project_bullets])
    must_haves = ", ".join(jd_must_haves[:10])
    resps = "\n".join([f"- {r}" for r in jd_responsibilities[:5]])

    return f"""TARGET ROLE: {jd_role} at {jd_company}
KEY REQUIREMENTS: {must_haves}
KEY RESPONSIBILITIES:
{resps}

CANDIDATE PROFILE:
Summary: {candidate_summary}
Verified Skills: {', '.join(skills[:25])}

EXPERIENCE BULLETS:
{exp_formatted or '(None)'}

PROJECT BULLETS:
{proj_formatted or '(None)'}

INSTRUCTIONS:
- Preserve ALL original facts, details, metrics, and accomplishments from the resume.
- Make ONLY surgical edits to technical words, action verbs, and terminology needed to pass ATS matching for this specific job description.
- Do NOT shorten or discard any original information.
- Output the compact JSON tailoring plan."""


def build_tailoring_user_prompt(editable_resume_json: str, jd_text: str, company: str = "", role: str = "") -> str:
    comp_header = f"TARGET COMPANY: {company}\n" if company else ""
    role_header = f"TARGET ROLE: {role}\n" if role else ""
    return f"""EDITABLE RESUME SUB-OBJECT:
{editable_resume_json}

{comp_header}{role_header}TARGET JOB DESCRIPTION:
{jd_text}

INSTRUCTIONS:
- Preserve ALL original facts, details, metrics, and accomplishments from the resume.
- Make ONLY surgical edits to technical words, action verbs, and terminology needed to pass ATS matching for this specific job description.
- Do NOT shorten or discard any original information.
- Output the compact JSON tailoring plan. Rewrite only bullets that benefit from JD alignment."""

