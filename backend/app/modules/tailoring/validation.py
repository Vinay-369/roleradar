"""
Validation Engine for Resume Tailoring (Feature 9 & Truth Guard v6).
Provides deterministic checks for:
1. Programmatic Fabrication Verification (Noun & Tool Tracing)
2. Deterministic Skill & Section Reordering
3. Code-Enforced Protected Section Isolation
4. Deterministic 1-Page PDF Fit Measurement & Trimming
"""
import copy
import io
import re
from typing import Any
import fitz  # PyMuPDF
from pydantic import BaseModel, Field

from app.modules.jobs.skill_vocabulary import extract_skills_from_text
from app.modules.resume.parsing.skills_depth import DOMAIN_DEFINITIONS

# Aliases mapping abbreviations and common synonyms to canonical technical terms
TECH_ALIASES: dict[str, str] = {
    "js": "javascript",
    "ts": "typescript",
    "py": "python",
    "k8s": "kubernetes",
    "postgres": "postgresql",
    "mongo": "mongodb",
    "reactjs": "react",
    "nextjs": "next.js",
    "vuejs": "vue",
    "tf": "terraform",
    "gcp": "google cloud",
    "ml": "machine learning",
    "ai": "artificial intelligence",
    "nlp": "natural language processing",
    "dsa": "data structures",
    "rest": "rest api",
    "restful": "rest api",
    "fast api": "fastapi",
    "elastic": "elasticsearch",
    "kafka": "kafka",
    "redis": "redis",
    "docker": "docker",
}

from app.modules.jobs.skill_vocabulary import KNOWN_SKILLS, ALIAS_MAP, canonicalize_skill_name

# Build comprehensive set of recognized technical tools and competencies
ALL_TECH_TERMS: set[str] = set()
for domain in DOMAIN_DEFINITIONS:
    for kw in domain["keywords"]:
        ALL_TECH_TERMS.add(kw.lower())
for alias, canon in TECH_ALIASES.items():
    ALL_TECH_TERMS.add(alias)
    ALL_TECH_TERMS.add(canon)
for sk in KNOWN_SKILLS:
    ALL_TECH_TERMS.add(sk.lower())
for alias, canon in ALIAS_MAP.items():
    ALL_TECH_TERMS.add(alias.lower())
    ALL_TECH_TERMS.add(canon.lower())

PROTECTED_SECTION_NAMES = {
    "EDUCATION",
    "ACADEMIC BACKGROUND",
    "CERTIFICATIONS",
    "LICENSES",
    "CONTACT INFO",
    "PERSONAL INFO",
    "CONTACT",
}

_METRIC_CLAIM_RE = re.compile(
    r"\b(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\+?\s*"
    r"(?:(?:hourly|daily|weekly|monthly|yearly)\s+)?"
    r"(?:%|(?:percent|x|ms|s|secs?|seconds?|mins?|minutes?|hours?|days?|weeks?|months?|years?|yrs?|mos?|users?|requests?|records?|rows?|transactions?|deployments?|regions?|staff|engineers?|employees?|developers?|team members?)\b)"
    r"(?:\s*(?:per\s+|/\s*)(?:second|hour|day|week|month|year)\b)?"
    r"|[$€£₹]\s*\d+(?:,\d{3})*(?:\.\d+)?(?:[kmbt]\b)?"
    r"|\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\+?",
    re.IGNORECASE,
)


def _canonicalize_skill(skill: str) -> str:
    s = skill.strip()
    canon = canonicalize_skill_name(s)
    if canon:
        return canon.lower()
    return TECH_ALIASES.get(s.lower(), s.lower())


def extract_technical_terms(text: str) -> set[str]:
    """Extracts all recognized technical tools, languages, databases, and frameworks from text."""
    text_lower = text.lower()
    found = set()
    # Check multi-word terms first, then single-word
    sorted_terms = sorted(ALL_TECH_TERMS, key=lambda x: -len(x))
    for term in sorted_terms:
        # Match whole word boundaries
        pattern = r"(?<![a-z0-9+#])" + re.escape(term) + r"(?![a-z0-9+#])"
        if re.search(pattern, text_lower):
            found.add(_canonicalize_skill(term))
    return found


def detect_entity_technology_violations(proposed_text: str, source_entity_text: str) -> list[str]:
    proposed_terms = extract_technical_terms(proposed_text)
    source_terms = extract_technical_terms(source_entity_text)
    return sorted(proposed_terms - source_terms)


_SUMMARY_EXPERIENCE_QUALIFIER_RE = re.compile(
    r"\b(?:solid|extensive|substantial|significant|proven|deep|broad)\s+(?:professional\s+)?experience\b",
    re.IGNORECASE,
)
_SUMMARY_SCOPE_CLAIM_RE = re.compile(
    r"\b(?:tooling|pipelines?|platforms?|infrastructure|architecture|production)\b",
    re.IGNORECASE,
)


def detect_unsupported_summary_claims(
    proposed_summary: str, source_resume_text: str
) -> list[str]:
    """Flag summary scope/experience claims whose wording is absent from source evidence."""
    source_normalized = " ".join(source_resume_text.casefold().split())
    violations: list[str] = []
    for match in _SUMMARY_EXPERIENCE_QUALIFIER_RE.finditer(proposed_summary):
        claim = " ".join(match.group(0).casefold().split())
        if claim not in source_normalized:
            violations.append(f"Experience-strength claim ({match.group(0)}) is not present in source evidence")
    for match in _SUMMARY_SCOPE_CLAIM_RE.finditer(proposed_summary):
        claim = match.group(0).casefold()
        if not re.search(rf"\b{re.escape(claim)}\b", source_normalized):
            violations.append(f"Summary scope claim ({match.group(0)}) is not present in source evidence")
    return sorted(set(violations))


def detect_fabricated_claims(
    original: str, proposed: str, jd_text: str, candidate_skills: list[str]
) -> list[str]:
    """
    Deterministic Anti-Fabrication Check:
    Extracts all technical tools and frameworks from `proposed`.
    Every technical claim in `proposed` MUST trace to:
    (a) The original bullet being replaced (exact or alias), OR
    (b) The candidate's verified master resume skills.
    
    If a technical tool in `proposed` is absent from BOTH the original bullet AND
    the candidate's master resume skills (even if requested in the JD), it represents
    an ungrounded technical addition that MUST be flagged.
    """
    if not proposed:
        return []

    proposed_tech = extract_technical_terms(proposed)
    original_tech = extract_technical_terms(original)
    
    # Candidate verified skills set
    verified_tech = set()
    for s in candidate_skills:
        verified_tech.add(_canonicalize_skill(s))
        verified_tech.update(extract_technical_terms(s))

    ungrounded_terms: list[str] = []
    for tech in proposed_tech:
        # Is it in the original bullet?
        in_original = tech in original_tech
        # Is it in the candidate's master resume skills?
        in_candidate = tech in verified_tech
        
        if not in_original and not in_candidate:
            ungrounded_terms.append(tech)

    return sorted(list(set(ungrounded_terms)))


def _normalize_metric(metric: str) -> str:
    value = metric.lower().replace(",", "").replace("+", "")
    for frequency, period in (("hourly", "hour"), ("daily", "day"), ("weekly", "week"),
                              ("monthly", "month"), ("yearly", "year")):
        if frequency in value:
            value = value.replace(frequency, "") + "/" + period
    value = re.sub(r"\bper\s+", "/", value)
    return re.sub(r"\s+", "", value).replace("percent", "%")


def detect_unsupported_metrics(original: str, proposed: str) -> list[str]:
    """Return measurable claims introduced by a bullet rewrite.

    A rewrite may improve wording but cannot manufacture a percentage, scale,
    duration, or throughput result.  Numeric tokens without a unit are not
    treated as metrics so normal sentence numbering does not create noise.
    """
    original_metrics = {_normalize_metric(metric) for metric in _METRIC_CLAIM_RE.findall(original)}
    proposed_metrics = {_normalize_metric(metric) for metric in _METRIC_CLAIM_RE.findall(proposed)}
    return sorted(proposed_metrics - original_metrics)


def detect_dropped_source_skills(original: str, proposed: str) -> list[str]:
    """Detect technical evidence removed from a rewritten source bullet."""
    original_skills = {skill.lower() for skill in extract_skills_from_text(original)}
    proposed_skills = {skill.lower() for skill in extract_skills_from_text(proposed)}
    return sorted(original_skills - proposed_skills)


LEADERSHIP_VERBS = {
    "led", "leads", "leading", "lead",
    "managed", "manages", "managing",
    "spearheaded", "spearheads", "spearheading",
    "directed", "directs", "directing",
    "mentored", "mentors", "mentoring",
    "supervised", "supervises", "supervising",
    "championed", "champions", "championing",
}
DEPLOYMENT_VERBS = {
    "deployed", "deploying", "provisioned", "provisioning",
    "containerized", "containerizing", "orchestrated", "orchestrating",
}
OPTIMIZATION_VERBS = {
    "optimized", "optimizing", "accelerated", "accelerating",
    "boosted", "boosting", "maximized", "maximizing",
}
ARCHITECTURE_VERBS = {
    "architected", "architecting", "overhauled", "overhauling",
}

SENIOR_ROLES = {
    "senior", "sr", "sr.", "lead", "staff", "principal", "architect",
    "head", "director", "vp", "chief",
}
JUNIOR_ROLES = {
    "intern", "internship", "trainee", "student", "apprentice", "fresher",
}


def detect_seniority_and_title_inflation(original: str, proposed: str) -> list[str]:
    """
    Detects ungrounded title and seniority inflation (e.g. Student/Intern -> Senior Software Engineer).
    """
    if not proposed:
        return []
    orig_lower = (original or "").lower()
    prop_lower = proposed.lower()

    orig_words = set(re.findall(r"\b[a-z.-]+\b", orig_lower))
    prop_words = set(re.findall(r"\b[a-z.-]+\b", prop_lower))

    has_orig_senior = any(r in orig_words for r in SENIOR_ROLES)
    has_orig_junior = any(r in orig_words for r in JUNIOR_ROLES)
    has_prop_senior = any(r in prop_words for r in SENIOR_ROLES)

    violations = []
    if has_prop_senior and (has_orig_junior or not has_orig_senior):
        escalated_terms = [r for r in SENIOR_ROLES if r in prop_words]
        violations.append(f"Seniority / Title inflation ({', '.join(escalated_terms)}) introduced without source evidence")

    return violations


LEADERSHIP_EVIDENCE_RE = re.compile(
    r"\b(?:"
    r"lead|leads|leading|led|leader|leadership|"
    r"manage|manages|managed|managing|manager|management|"
    r"mentor|mentors|mentored|mentoring|mentorship|"
    r"direct|directs|directed|directing|director|"
    r"supervise|supervises|supervised|supervising|supervisor|supervision|"
    r"spearhead|spearheads|spearheaded|spearheading|"
    r"champion|champions|championed|championing|"
    r"oversee|oversees|oversaw|overseeing|"
    r"coordinate|coordinates|coordinated|coordinating"
    r")\b",
    re.IGNORECASE,
)


def detect_unsupported_action_verbs_and_scope(original: str, proposed: str) -> list[str]:
    """
    Detects ungrounded action verb and scope escalations in rewritten bullets:
    - Leadership claims (led, managed, spearheaded) when source has no leadership evidence
    - Deployment claims (deployed, provisioned) when source has no deployment/infrastructure evidence
    - Optimization claims (optimized, accelerated) when source has no optimization/performance evidence
    - Architecture claims (architected) when source has no architecture evidence
    - Production scope modifiers introduced without source backing
    - Seniority and title inflation
    """
    if not original or not proposed:
        return []

    violations = []
    orig_lower = original.lower()
    prop_lower = proposed.lower()

    orig_words = set(re.findall(r"\b[a-z-]+\b", orig_lower))
    prop_words = set(re.findall(r"\b[a-z-]+\b", prop_lower))

    # 1. Leadership escalation
    has_leadership_evidence = bool(LEADERSHIP_EVIDENCE_RE.search(orig_lower))
    for v in LEADERSHIP_VERBS:
        if v in prop_words and not has_leadership_evidence:
            violations.append(f"Leadership claim ({v}) introduced without source evidence")

    # 2. Deployment escalation
    for v in DEPLOYMENT_VERBS:
        if v in prop_words and not any(k in orig_lower for k in ["deploy", "production", "release", "cloud", "server", "host", "aws", "gcp", "azure", "docker", "k8s", "kubernetes", "ci/cd", "infra"]):
            violations.append(f"Deployment claim ({v}) introduced without source evidence")

    # 3. Optimization / Delta escalation
    for v in OPTIMIZATION_VERBS:
        if v in prop_words and not any(k in orig_lower for k in ["optimi", "reduc", "accelerat", "improv", "increas", "decreas", "boost", "fast", "speed", "latency", "throughput", "cost", "scale"]):
            violations.append(f"Optimization claim ({v}) introduced without source evidence")

    # 4. Architecture escalation
    for v in ARCHITECTURE_VERBS:
        if v in prop_words and not any(k in orig_lower for k in [
            "architect", "design", "system architecture", "infrastruct", "framework"
        ]):
            violations.append(f"Architecture claim ({v}) introduced without source evidence")

    # 5. Production scope modifier
    if "production" in prop_words and not any(k in orig_lower for k in ["production", "prod", "live", "clinical", "commercial", "industry"]):
        violations.append("Production scope modifier introduced without source evidence")

    # 6. Seniority / Title Inflation check
    seniority_viols = detect_seniority_and_title_inflation(original, proposed)
    if seniority_viols:
        violations.extend(seniority_viols)

    return sorted(list(set(violations)))


_FRAGMENT_BULLET_PREFIX_RE = re.compile(
    r"^(?:[•\-\*\u2013\u2014\u2022\u2023\u25E6\u2043\u2219\u25AA\u25AB\u27A4\u2714\u2713\u279C\u2192\u25BA\u25B6\u25C6\u25C7\u25CF\u25CB\u2718\u2717\u2705\u27A2\u2794\u2714\ufffd▪▫◦‣⁃■□★☆+>~]|(?:\b[oO]\b\s+)|\d{1,2}[\.\)]|\([a-zA-Z0-9]+\)|[a-zA-Z]\))\s+",
    re.UNICODE,
)
_DANGLING_ENDINGS = {"and", "or", "with", "for", "to", "by", "via", "using", "including", "such as", "as well as", "in"}
_DANGLING_STARTS = {"and", "or", "but", "nor", "so", "yet", "to", "by", "via", "of", "in order to", "as well as", "such as", "including"}


def detect_sentence_fragments_and_truncation(original: str, proposed: str) -> list[str]:
    """
    Structural Content-Integrity Check:
    Rejects:
    - empty fragments
    - sentence fragments / missing leading action verbs
    - bullets beginning with an orphaned continuation (e.g. 'and deployed on AWS')
    - truncated evidence / abruptly cut-off sentences
    """
    if not proposed:
        return ["Empty proposed bullet"]

    clean_orig = _FRAGMENT_BULLET_PREFIX_RE.sub("", original).strip()
    clean_prop = _FRAGMENT_BULLET_PREFIX_RE.sub("", proposed).strip()

    if not clean_prop:
        return ["Empty proposed bullet content"]

    # Structural headings and date lines are exempt
    if clean_orig.endswith(":") or (re.search(r"\b(?:\d{4}|present)\b", clean_orig, re.IGNORECASE) and len(clean_orig.split()) <= 12 and not clean_orig.endswith((".", ";", "!"))):
        return []

    orig_words = clean_orig.split()
    prop_words = clean_prop.split()

    violations = []

    # 1. Minimum length check for full bullets
    if len(orig_words) >= 5 and len(prop_words) < 3:
        violations.append(f"Bullet is an incomplete fragment ({len(prop_words)} words)")

    # 2. Lowercase lead check (lost capital or stripped opening word)
    if clean_prop[0].islower() and not (clean_orig and clean_orig[0].islower()):
        violations.append(f'Bullet begins with lowercase orphaned fragment: "{clean_prop[:30]}..."')

    # 3. Dangling start check (starts with conjunction without main clause)
    first_two = " ".join([w.lower() for w in prop_words[:2]]) if len(prop_words) >= 2 else ""
    first_w = prop_words[0].lower().rstrip(":,") if prop_words else ""
    if (first_w in _DANGLING_STARTS or first_two in _DANGLING_STARTS) and not (clean_orig and clean_orig.lower().startswith(first_w)):
        violations.append(f'Bullet starts with orphaned continuation ("{first_w}")')

    # 4. Missing action verb check (if original had a lead action verb, rewrite must not degrade to a headless noun fragment)
    from app.modules.resume.parsing.action_verbs import STRONG_ACTION_VERBS, WEAK_PASSIVE_VERBS
    all_lead_verbs = STRONG_ACTION_VERBS | WEAK_PASSIVE_VERBS | {"assisted", "helped", "supported", "contributed", "participated", "worked", "maintained"}
    orig_has_action = any(re.sub(r"[^a-zA-Z]", "", w).lower() in all_lead_verbs for w in orig_words[:2]) if orig_words else True
    prop_has_action = any(re.sub(r"[^a-zA-Z]", "", w).lower() in all_lead_verbs for w in prop_words[:2])
    prop_has_intro_action = any(re.sub(r"[^a-zA-Z]", "", w).lower() in all_lead_verbs for w in prop_words[:5]) and prop_words[0].lower() in {"for", "in", "across", "using", "with", "through", "on", "at"}
    if orig_has_action and not (prop_has_action or prop_has_intro_action or clean_prop.endswith(":")):
        violations.append("Bullet has lost its leading action verb and degraded to an incomplete fragment")

    # 5. Abrupt ending check
    if clean_prop.endswith((",", ";", " -", " –", " —", ":")) and not clean_orig.endswith(clean_prop[-1]):
        violations.append(f'Bullet is abruptly truncated with trailing punctuation: "...{clean_prop[-10:]}"')
    last_w = prop_words[-1].lower().rstrip(".,;!") if prop_words else ""
    if last_w in _DANGLING_ENDINGS:
        violations.append(f'Bullet ends abruptly with dangling word: "{last_w}"')

    # 6. Broken predicate / ungrammatical verb sequence check (e.g. "Built a video processing,")
    if re.search(r"^(?:Built|Engineered|Developed|Implemented|Architected|Created|Designed)\s+(?:a|an)\s+[a-zA-Z]+ing\b\s*,", clean_prop, re.IGNORECASE):
        violations.append(f'Bullet contains broken predicate/gerund syntax: "{clean_prop[:40]}..."')

    # 7. Headless noun modifier fragment check (e.g. "global CDN distribution optimized for...")
    if not clean_prop.endswith(":") and len(prop_words) >= 4:
        first_clean = re.sub(r"[^a-zA-Z]", "", prop_words[0]).lower()
        if first_clean in {"global", "local", "scalable", "high", "low", "realtime", "comprehensive", "automated", "distributed"}:
            if not any(re.sub(r"[^a-zA-Z]", "", w).lower() in all_lead_verbs for w in prop_words[:3]):
                if orig_has_action:
                    violations.append(f'Bullet degraded to headless noun modifier fragment: "{clean_prop[:35]}..."')

    return sorted(list(set(violations)))


def has_verbatim_source_evidence(original: str, source_evidence: str) -> bool:
    """Require a concrete quotation, not an AI-written claim of grounding."""
    original_normalized = " ".join(original.lower().split())
    evidence_normalized = " ".join(source_evidence.lower().split())
    return bool(evidence_normalized and len(evidence_normalized) >= 12 and evidence_normalized in original_normalized)


def compute_deterministic_skill_reorder(
    master_skills: list[str], jd_text: str
) -> tuple[list[str], list[str], list[str], bool]:
    """
    Deterministically reorders candidate skills to prioritize JD-relevant competencies:
    1. Skills explicitly requested in the JD (in order of JD prominence)
    2. Other skills already verified on the candidate's master resume
    3. Computes unmatched JD skills (Gaps Found — Not Added)
    
    Returns: (reordered_skills, matched_skills, unmatched_jd_skills, was_reordered)
    """
    jd_tech = extract_technical_terms(jd_text)
    
    matched_skills: list[str] = []
    other_skills: list[str] = []
    seen_canon: set[str] = set()

    for skill in master_skills:
        s_clean = skill.strip()
        if not s_clean:
            continue
        canon = _canonicalize_skill(s_clean)
        if canon in seen_canon:
            continue
        seen_canon.add(canon)

        skill_tech = extract_technical_terms(s_clean)
        # Check if skill or any of its extracted terms is in the JD
        if canon in jd_tech or any(t in jd_tech for t in skill_tech):
            matched_skills.append(s_clean)
        else:
            other_skills.append(s_clean)

    reordered = matched_skills + other_skills
    
    # Identify JD required skills that the candidate lacks
    unmatched_jd_skills = [t.title() for t in jd_tech if t not in seen_canon]

    was_reordered = (
        len(matched_skills) > 0 and 
        len(master_skills) > 1 and 
        reordered != master_skills
    )

    return reordered, matched_skills, unmatched_jd_skills, was_reordered


def detect_entity_boundary_violations(
    original_entity_id: str,
    proposed_bullet: str,
    all_evidence_units: list[Any] | None = None,
) -> list[str]:
    """
    Ensures that bullet rewrites do not import metrics or claims belonging to a different entity.
    For instance, a metric from 'proj_1' ($500k) cannot be hallucinated into 'proj_0' (which had 91%).
    """
    if not all_evidence_units or not proposed_bullet or not original_entity_id:
        return []

    # Only enforce if original_entity_id is a recognized entity in all_evidence_units
    known_entity_ids = {
        getattr(ev, "entity_id", None) or (ev.get("entity_id") if isinstance(ev, dict) else None)
        for ev in all_evidence_units
    }
    if original_entity_id not in known_entity_ids:
        return []

    # Collect metrics belonging exclusively to other entities
    other_metrics: set[str] = set()
    for ev in all_evidence_units:
        ent_id = getattr(ev, "entity_id", None) or (ev.get("entity_id") if isinstance(ev, dict) else None)
        if ent_id and ent_id != original_entity_id:
            m_list = getattr(ev, "metrics", None) or (ev.get("metrics") if isinstance(ev, dict) else [])
            for m in m_list:
                m_str = str(m).strip().lower()
                if len(m_str) >= 3:
                    other_metrics.add(m_str)

    violations: list[str] = []
    proposed_lower = proposed_bullet.lower()
    for m in other_metrics:
        if m in proposed_lower:
            violations.append(f"Metric '{m}' belongs to another entity and cannot cross entity boundaries.")

    return violations


def is_target_in_protected_section(original_text: str, master_resume_text: str) -> bool:
    """Checks if a snippet being replaced belongs to a protected section (Education, Contact)."""
    if not original_text or not master_resume_text:
        return False

    orig_clean = original_text.strip().lower()
    lines = master_resume_text.splitlines()
    current_sec = "HEADER"

    for line in lines:
        line_clean = line.strip().upper()
        if any(h in line_clean for h in ("PROJECT", "EXPERIENCE", "SKILL", "SUMMARY", "WORK", "LEADERSHIP", "ACHIEVEMENT")):
            current_sec = "ELIGIBLE"
        elif any(h in line_clean for h in ("EDUCATION", "ACADEMIC BACKGROUND", "ACADEMIC QUALIFICATIONS", "CERTIFICATION", "CERTIFICATE", "CONTACT", "DEGREE")):
            current_sec = "PROTECTED"

        if orig_clean in line.lower() and current_sec == "PROTECTED":
            return True

    return False


def validate_protected_sections(
    master_parsed: dict, final_parsed: dict
) -> tuple[bool, list[str]]:
    """
    Ensures that Education items, degrees, institutions, and candidate personal contact
    info are structurally preserved and not corrupted or deleted.
    """
    errors: list[str] = []
    
    # 1. Check Education preservation
    master_edu = master_parsed.get("education_raw", master_parsed.get("education", []))
    final_edu = final_parsed.get("education_raw", final_parsed.get("education", []))
    
    if master_edu and not final_edu:
        errors.append("Education section was deleted or corrupted in tailored output.")
    elif len(final_edu) < len(master_edu):
        errors.append(f"Education entries reduced from {len(master_edu)} to {len(final_edu)}.")

    # 2. Check Personal Contact Info preservation
    master_contact = master_parsed.get("personal", master_parsed.get("personal_info", {}))
    final_contact = final_parsed.get("personal", final_parsed.get("personal_info", {}))

    if master_contact.get("email") and not final_contact.get("email"):
        errors.append("Candidate email contact was dropped during tailoring.")

    is_valid = len(errors) == 0
    return is_valid, errors


def measure_and_enforce_one_page_fit(
    content: str | dict,
    candidate_name: str = "Candidate",
    template: str = "modern",
    max_pages: int = 1,
    required_skills: list[str] | None = None,
    preserve_source_content: bool = True,
) -> tuple[str | dict, bool, int]:
    """
    Renders the tailored resume directly into the real PDF layout, measures actual page count using PyMuPDF,
    and applies deterministic priority-ordered trimming if overflow occurs:
    1. Trims low-priority project bullets (never index 0, never metrics/quantified numbers, never required skill matches).
    2. Trims low-priority experience bullets if needed.
    
    Returns: (final_content, fits_one_page, page_count)
    """
    import copy
    from app.modules.tailoring.export import generate_pdf

    if isinstance(content, dict):
        parsed = copy.deepcopy(content)
        pdf_bytes = generate_pdf(parsed, candidate_name=candidate_name, template=template)
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        page_count = doc.page_count
        doc.close()

        if page_count <= max_pages or preserve_source_content:
            return parsed, page_count <= max_pages, page_count

        # Iterative intelligent trimming on structured object
        # NEVER delete entire project entities. Only trim excess non-metric sub-bullets within projects that have > 2 bullets.
        projects = list(parsed.get("projects_raw", []))
        req_set = {s.lower() for s in (required_skills or [])}

        metric_re = re.compile(
            r"(?:\b\d+%\b|\$\d+|\€\d+|\₹\d+|\b\d+x\b|\b\d+\s*(?:ms|sec|minutes?|hours?|users?|requests?|qps|rps|tps|transactions?)\b|\b\d{1,3}(?:,\d{3})+\b|\b\d+\+)",
            re.IGNORECASE,
        )

        def can_trim_sub_bullet(line_str: str) -> bool:
            # Never trim if contains a metric or percentage
            if metric_re.search(line_str) or "%" in line_str:
                return False
            # Never trim if mentions a required skill
            l_lower = line_str.lower()
            if any(s in l_lower for s in req_set):
                return False
            # Never trim if line is a project title or tech stack header
            if not line_str.startswith(("•", "-", "*")) and ":" not in line_str:
                return False
            return True

        # Pass 1: For multi-line project blocks with > 2 bullets, trim trailing non-metric sub-bullets
        modified_any = False
        new_projects = []
        for p_item in projects:
            p_str = str(p_item).strip()
            sub_lines = [l for l in p_str.split("\n") if l.strip()]
            if len(sub_lines) > 3:
                # Keep header lines, trim trailing non-metric bullet
                header_count = sum(1 for l in sub_lines if not l.strip().startswith(("•", "-", "*")))
                bullet_lines = [l for l in sub_lines if l.strip().startswith(("•", "-", "*"))]
                for b_i in range(len(bullet_lines) - 1, 0, -1):
                    if len(bullet_lines) > 2 and can_trim_sub_bullet(bullet_lines[b_i]):
                        bullet_lines.pop(b_i)
                        modified_any = True
                        break
                headers = [l for l in sub_lines if not l.strip().startswith(("•", "-", "*"))]
                new_projects.append("\n".join(headers + bullet_lines))
            else:
                new_projects.append(p_str)

        if modified_any:
            parsed["projects_raw"] = new_projects
            pdf_bytes = generate_pdf(parsed, candidate_name=candidate_name, template=template)
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            page_count = doc.page_count
            doc.close()
            if page_count <= max_pages:
                return parsed, True, page_count

        return parsed, page_count <= max_pages, page_count

    # Plain text fallback
    final_text = str(content)
    pdf_bytes = generate_pdf(final_text, candidate_name=candidate_name, template=template)
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    page_count = doc.page_count
    doc.close()

    if page_count <= max_pages or preserve_source_content:
        return final_text, page_count <= max_pages, page_count

    lines = final_text.splitlines()
    trimmed_lines = list(lines)
    
    in_projects = False
    project_bullet_indices = []
    for idx, line in enumerate(trimmed_lines):
        upper = line.strip().upper()
        if "PROJECT" in upper:
            in_projects = True
            continue
        elif any(sec in upper for sec in ("EXPERIENCE", "EDUCATION", "SKILLS")):
            in_projects = False

        if in_projects and line.strip().startswith(("•", "-", "*")):
            has_metric = bool(re.search(r"\d+%?|\$\d+", line))
            if not has_metric:
                project_bullet_indices.append(idx)

    for b_idx in reversed(project_bullet_indices):
        trimmed_lines.pop(b_idx)
        candidate_text = "\n".join(trimmed_lines)
        pdf_bytes = generate_pdf(candidate_text, candidate_name=candidate_name, template=template)
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        page_count = doc.page_count
        doc.close()
        if page_count <= max_pages:
            return candidate_text, True, page_count

    return final_text, page_count <= max_pages, page_count


def validate_final_tailored_resume(
    master_parsed: dict,
    final_parsed: dict,
    candidate_profile: Any = None,
    source_resume_text: str = "",
) -> tuple[bool, list[str]]:
    """
    Comprehensive Truth Guard whole-document audit of the final tailored resume against master resume truth.
    Checks:
    - Technologies (cannot introduce unverified tech)
    - Metrics & Percentages (cannot invent or alter quantified metrics)
    - Dates, Companies, Roles (employment and education facts must remain accurate)
    - Projects & Achievements (no fabricated titles or phantom achievements)
    - Certifications & Education (protected sections must remain intact)
    """
    errors: list[str] = []

    def first_present(data: dict, *keys: str) -> Any:
        for key in keys:
            if key in data and data[key] is not None:
                return data[key]
        return None

    # These fields are not editable in the tailoring workflow. Keep them
    # byte-for-byte equivalent at the structured-data level.
    protected_fields = (
        ("personal/contact information", ("personal", "personal_info")),
        ("education", ("education_raw", "education")),
        ("certifications", ("certifications", "certifications_raw")),
        ("achievements", ("achievements", "achievements_raw", "awards")),
        ("publications", ("publications",)),
        ("research", ("research",)),
        ("languages", ("languages", "languages_raw", "languages_known")),
        ("links", ("links",)),
        ("additional sections", ("additional_sections",)),
    )
    for label, aliases in protected_fields:
        source_value = first_present(master_parsed, *aliases)
        final_value = first_present(final_parsed, *aliases)
        if source_value != final_value:
            errors.append(f"Protected {label} changed in the final tailored resume.")

    # 1. Protected Section Integrity (Education & Personal Contact)
    is_prot_valid, prot_errors = validate_protected_sections(master_parsed, final_parsed)
    if not is_prot_valid:
        errors.extend(prot_errors)

    # 2. Certification Integrity (Certifications cannot be fabricated)
    master_certs = {str(c).strip().lower() for c in (master_parsed.get("certifications") or []) if str(c).strip()}
    final_certs = {str(c).strip().lower() for c in (final_parsed.get("certifications") or []) if str(c).strip()}
    new_certs = final_certs - master_certs
    if new_certs:
        errors.append(f"Unsupported certification added without evidence: {', '.join(new_certs)}")

    # A final skill may be reordered or omitted, but a newly asserted skill
    # needs a match in independently stored source resume content. Missing
    # JD wording is not interpreted as evidence that the candidate lacks it.
    from app.modules.jobs.skill_vocabulary import canonicalize_skill_name

    def collect_strings(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, dict):
            return [part for child in value.values() for part in collect_strings(child)]
        if isinstance(value, (list, tuple, set)):
            return [part for child in value for part in collect_strings(child)]
        return []

    source_text = "\n".join(
        part for part in [source_resume_text, "\n".join(collect_strings(master_parsed))] if part
    )
    source_text_lower = source_text.lower()
    source_skills = {
        canonicalize_skill_name(str(skill)).lower()
        for skill in (master_parsed.get("skills") or []) + (master_parsed.get("skills_explicit") or [])
        if canonicalize_skill_name(str(skill))
    }
    source_skills.update(extract_technical_terms(source_text))
    final_skills = [
        str(skill).strip()
        for skill in (final_parsed.get("skills") or [])
        if str(skill).strip()
    ]
    unsupported_skills = []
    for skill in final_skills:
        canonical = canonicalize_skill_name(skill)
        if not canonical:
            continue
        if canonical.lower() in source_skills:
            continue
        pattern = r"(?<!\w)" + re.escape(skill.lower()) + r"(?!\w)"
        if not re.search(pattern, source_text_lower):
            unsupported_skills.append(skill)
    if unsupported_skills:
        errors.append(
            "Final tailored resume asserts skills without independent master-resume evidence: "
            + ", ".join(sorted(set(unsupported_skills)))
        )

    # Reject newly introduced technologies anywhere in the structured final
    # document. Per-evidence checks below additionally bind rewrites to their
    # original entity so a claim cannot borrow another project's metric.
    source_tech = extract_technical_terms(source_text)
    final_tech = extract_technical_terms("\n".join(collect_strings(final_parsed)))
    added_tech = final_tech - source_tech
    if added_tech:
        errors.append(
            "Final tailored resume contains unsupported technologies: "
            + ", ".join(sorted(added_tech))
        )

    # 3. Full Document Metric & Percentage Verification
    def collect_all_metrics(data: Any) -> set[str]:
        metrics = set()
        if isinstance(data, str):
            for m in _METRIC_CLAIM_RE.findall(data):
                norm = _normalize_metric(m)
                metrics.add(norm)
        elif isinstance(data, list):
            for item in data:
                metrics.update(collect_all_metrics(item))
        elif isinstance(data, dict):
            for v in data.values():
                metrics.update(collect_all_metrics(v))
        return metrics

    master_metrics = collect_all_metrics(master_parsed)
    final_metrics = collect_all_metrics(final_parsed)
    invented_metrics = final_metrics - master_metrics
    if invented_metrics:
        errors.append(f"Final tailored resume contains invented or altered metrics not found in source resume: {', '.join(sorted(invented_metrics))}")

    # Compare employment and project identity facts after parsing the raw
    # sections. The canonical `experience`/`projects` values can be stale in
    # a tailored dict because approved bullet edits are applied to *_raw.
    source_profile = candidate_profile or build_tailoring_validation_profile(master_parsed)
    final_profile = build_tailoring_validation_profile(final_parsed)

    def experience_facts(profile: Any) -> list[tuple[Any, ...]]:
        facts = []
        for section, entries in (("EXPERIENCE", profile.experience), ("INTERNSHIPS", profile.internships)):
            facts.extend(
                (
                    section,
                    exp.company,
                    exp.role,
                    exp.location,
                    exp.dates,
                    exp.start_date,
                    exp.end_date,
                    tuple((role.title, role.dates, role.start_date, role.end_date) for role in exp.progression),
                )
                for exp in entries
            )
        return facts

    def project_facts(profile: Any) -> list[tuple[Any, ...]]:
        def technologies(project: Any) -> tuple[str, ...]:
            # Strategy rendering serializes a project with both `tech_stack`
            # and `technologies`. Rebuilding a profile from that raw mapping
            # may infer the same stack from `technologies`, changing a None
            # stack into (for example) "Go". Compare the underlying technology
            # facts, not that representation detail.
            values = [str(value) for value in (project.technologies or []) if str(value).strip()]
            if not values and project.tech_stack:
                values = sorted(extract_technical_terms(str(project.tech_stack)))
            normalized = {_canonicalize_skill(value) for value in values}
            return tuple(sorted(value for value in normalized if value))

        return [
            (proj.title, technologies(proj), proj.dates, proj.url)
            for proj in profile.projects
        ]

    if experience_facts(source_profile) != experience_facts(final_profile):
        errors.append("Employment companies, titles, locations, or dates changed in the final tailored resume.")
    if project_facts(source_profile) != project_facts(final_profile):
        errors.append("Project titles, technology headers, dates, or links changed in the final tailored resume.")

    return len(errors) == 0, errors


def build_tailoring_validation_profile(parsed_resume: dict) -> Any:
    """Rebuild evidence from the final editable sections, avoiding stale entity copies."""
    from app.modules.resume.models import CandidateProfile

    data = copy.deepcopy(parsed_resume or {})
    if "experience_raw" in data:
        data.pop("experience", None)
        data.pop("experience_entities", None)
    if "projects_raw" in data:
        data.pop("projects", None)
        data.pop("projects_entities", None)
    if "internships_raw" in data:
        data.pop("internships", None)
        data.pop("internships_entities", None)
    data.pop("evidence_units", None)
    return CandidateProfile.from_parsed_dict(data)


class IntegrityAuditReport(BaseModel):
    total_source_evidence: int
    preserved_count: int
    condensed_count: int
    rewritten_count: int
    removed_count: int
    accidental_loss_count: int
    fragment_violations: list[str] = Field(default_factory=list)
    ledger_entries: list[dict[str, Any]] = Field(default_factory=list)
    is_valid: bool = True


def validate_source_evidence_ledger(
    candidate_profile: Any,
    final_parsed: dict,
    tailoring_plan: Any = None,
) -> IntegrityAuditReport:
    """
    Source-to-Final Evidence Ledger and Integrity Audit.
    Enforces atomic evidence unit tracking without silent omission or corruption:
    - Every source evidence unit is accounted for: PRESERVED, CONDENSED, REWRITTEN, or REMOVED with reason.
    - Zero accidental evidence losses allowed.
    - Zero incomplete/orphan sentence fragments allowed in final text.
    """
    evidence_units = getattr(candidate_profile, "evidence_units", []) or []
    
    # Collect all final delivery bullets across experience and projects
    from app.modules.resume.parsing.structurer import parse_experience_section, parse_projects_section

    final_bullets: list[str] = []
    exp_raw = final_parsed.get("experience_raw", []) or final_parsed.get("experience", [])
    if exp_raw:
        if isinstance(exp_raw, list) and exp_raw and isinstance(exp_raw[0], dict) and "company" in exp_raw[0] and "bullets" in exp_raw[0]:
            for e in exp_raw:
                final_bullets.extend(e.get("bullets", []))
        else:
            for ent in parse_experience_section(exp_raw):
                if ent.responsibility_groups:
                    for grp in ent.responsibility_groups:
                        final_bullets.extend(grp.bullets)
                else:
                    final_bullets.extend(ent.bullets)

    proj_raw = final_parsed.get("projects_raw", []) or final_parsed.get("projects", [])
    if proj_raw:
        if isinstance(proj_raw, list) and proj_raw and isinstance(proj_raw[0], dict) and "title" in proj_raw[0] and "bullets" in proj_raw[0]:
            for p in proj_raw:
                final_bullets.extend(p.get("bullets", []))
        else:
            for pe in parse_projects_section(proj_raw):
                final_bullets.extend(pe.bullets)

    plan_changes = []
    plan_decisions = {}
    if tailoring_plan:
        if isinstance(tailoring_plan, dict):
            plan_changes = tailoring_plan.get("changes", [])
            decisions = tailoring_plan.get("evidence_decisions", []) or tailoring_plan.get("decisions", [])
        elif hasattr(tailoring_plan, "changes"):
            plan_changes = getattr(tailoring_plan, "changes")
            decisions = getattr(tailoring_plan, "evidence_decisions", []) or getattr(tailoring_plan, "decisions", [])
        else:
            decisions = []
        for decision in decisions:
            decision_id = (
                decision.get("evidence_id", "")
                if isinstance(decision, dict)
                else getattr(decision, "evidence_id", "")
            )
            if decision_id:
                plan_decisions[decision_id] = decision

    preserved = 0
    condensed = 0
    rewritten = 0
    removed = 0
    accidental_loss = 0
    ledger_entries = []
    fragment_violations = []
    # Baseline source text per final bullet, so the structural scan can tell a
    # bullet that actually lost its leading verb from a source bullet that
    # never had one.
    bullet_baselines: dict[str, str] = {}

    for idx, ev in enumerate(evidence_units):
        orig_text = ev.original_text if hasattr(ev, "original_text") else str(ev)
        ev_id = ev.id if hasattr(ev, "id") else f"EVIDENCE_{idx+1:03d}"
        section = ev.section if hasattr(ev, "section") else "EXPERIENCE"
        entity_id = ev.entity_id if hasattr(ev, "entity_id") else None

        clean_orig = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", orig_text).strip()

        matched_final = None
        for fb in final_bullets:
            clean_fb = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", fb).strip()
            if clean_orig and (clean_orig in clean_fb or clean_fb in clean_orig):
                matched_final = fb
                bullet_baselines[fb] = clean_orig
                break


        action = "PRESERVE"
        reason = None
        final_text = matched_final or orig_text

        if not matched_final:
            # Approved rewrites need not retain literal substrings from the
            # source sentence. Bind their proposed text to the source evidence
            # named by the approved change, then verify that proposal is in
            # the final experience/project content.
            clean_orig_norm = " ".join(clean_orig.lower().split())
            final_body_norm = " ".join(" ".join(final_bullets).lower().split())
            for change in plan_changes:
                get_value = change.get if isinstance(change, dict) else lambda key, default=None: getattr(change, key, default)
                if str(get_value("status", "")).upper() != "APPROVED" or get_value("applied_safely", True) is False:
                    continue
                change_section = str(get_value("section", "EXPERIENCE")).upper()
                if section.upper() not in change_section and change_section not in section.upper():
                    continue
                change_original = re.sub(
                    r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+",
                    "",
                    str(get_value("original", "")),
                ).strip().lower()
                if not clean_orig_norm or not change_original or not (
                    clean_orig_norm in change_original or change_original in clean_orig_norm
                ):
                    continue
                proposed = " ".join(str(get_value("proposed", "")).lower().split())
                if proposed and proposed in final_body_norm:
                    matched_final = str(get_value("proposed", ""))
                    for fb in final_bullets:
                        clean_fb = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", fb).strip()
                        if proposed and proposed in " ".join(clean_fb.lower().split()):
                            bullet_baselines[fb] = clean_orig
                            break
                    break

        if matched_final:
            if clean_orig == re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", matched_final).strip():
                action = "PRESERVE"
                preserved += 1
            elif len(matched_final.split()) < len(clean_orig.split()) * 0.8:
                action = "CONDENSE"
                condensed += 1
            else:
                action = "REWRITE"
                rewritten += 1
        else:
            # Check an explicit evidence decision (including deterministic
            # page-budget trimming) before treating absence as accidental loss.
            decision = plan_decisions.get(ev_id)
            decision_action = (
                decision.get("action", "")
                if isinstance(decision, dict)
                else getattr(decision, "action", "")
            )
            decision_action = getattr(decision_action, "value", decision_action)
            decision_reason = (
                decision.get("reason", "")
                if isinstance(decision, dict)
                else getattr(decision, "reason", "")
            )
            explicit_removal = bool(
                decision
                and str(decision_action).upper() in {"REMOVE", "CONDENSE"}
                and str(decision_reason).strip()
            )
            if not explicit_removal:
                for change in plan_changes:
                    get_value = change.get if isinstance(change, dict) else lambda key, default=None: getattr(change, key, default)
                    change_action = str(get_value("action", "")).upper()
                    change_original = str(get_value("original", ""))
                    if clean_orig and clean_orig in change_original and change_action == "REMOVE":
                        change_reason = str(get_value("reason", "")).strip()
                        if change_reason:
                            action = "REMOVE"
                            reason = change_reason
                            removed += 1
                            explicit_removal = True
                            final_text = None
                        break
            if explicit_removal:
                if decision:
                    action = str(decision_action).upper()
                    reason = str(decision_reason)
                    removed += 1
                    final_text = None

            if not explicit_removal:
                action = "ACCIDENTAL_LOSS"
                accidental_loss += 1
                final_text = None

        ledger_entries.append({
            "id": ev_id,
            "section": section,
            "entity_id": entity_id,
            "original_text": orig_text,
            "action": action,
            "final_text": final_text,
            "reason": reason,
        })

    # Validate final bullets for structural fragments
    for fb in final_bullets:
        # Use the matched source bullet as the baseline when one exists, so a
        # bullet that never carried a leading verb in the source resume is not
        # reported as having "lost" one. Bullets without a source baseline are
        # still checked against the empty baseline.
        baseline = bullet_baselines.get(fb, "")
        frags = detect_sentence_fragments_and_truncation(baseline, fb)
        if frags:
            fragment_violations.extend([f'"{fb[:40]}...": {f}' for f in frags])

    is_valid = (accidental_loss == 0) and (len(fragment_violations) == 0)

    return IntegrityAuditReport(
        total_source_evidence=len(evidence_units),
        preserved_count=preserved,
        condensed_count=condensed,
        rewritten_count=rewritten,
        removed_count=removed,
        accidental_loss_count=accidental_loss,
        fragment_violations=fragment_violations,
        ledger_entries=ledger_entries,
        is_valid=is_valid,
    )


class TruthGuardAuditResult(BaseModel):
    """
    Authoritative Truth Guard Audit Report (Phase 9).
    Evaluates rewritten candidate profile against verified source evidence ledger and tailoring plan.
    """
    is_valid: bool = True
    violations: list[str] = Field(default_factory=list)
    reverted_evidence_ids: list[str] = Field(default_factory=list)
    source_coverage_summary: dict[str, int] = Field(default_factory=dict)
    unsupported_technologies: list[str] = Field(default_factory=list)
    unsupported_metrics: list[str] = Field(default_factory=list)
    scope_escalations: list[str] = Field(default_factory=list)
    structural_violations: list[str] = Field(default_factory=list)


def validate_tailored_profile_truth_guard(
    source_profile: Any,
    tailored_profile: Any,
    tailoring_plan: Any = None,
    auto_revert: bool = True,
) -> tuple[Any, TruthGuardAuditResult]:
    """
    Comprehensive Provenance-Based Truth Guard Verification.
    Validates CandidateProfile against:
    1. Source Evidence Units & Technologies (No phantom technologies)
    2. Metrics & Percentages (No inflating 50% -> 60%, no cross-entity migration)
    3. Scope & Seniority (No ungrounded leadership, architecture, deployment, or production claims)
    4. Structural Integrity (No fragments, orphan continuations, truncated bullets, tech-only fragments, duplicates)
    5. Source Coverage (Zero ACCIDENTALLY_LOST units; intentional removals must have valid reasons)
    
    Safe Failure Behavior:
    If a rewritten unit fails verification, it is automatically reverted to the original verified source claim.
    """
    violations: list[str] = []
    reverted_evidence_ids: list[str] = []
    unsupported_technologies: list[str] = []
    unsupported_metrics: list[str] = []
    scope_escalations: list[str] = []
    structural_violations: list[str] = []

    source_ev_map = {ev.id: ev for ev in getattr(source_profile, "evidence_units", [])}
    tailored_ev_map = {ev.id: ev for ev in getattr(tailored_profile, "evidence_units", [])}

    plan_decisions = {}
    if tailoring_plan:
        decisions_list = getattr(tailoring_plan, "evidence_decisions", []) or getattr(tailoring_plan, "decisions", []) or []
        for d in decisions_list:
            d_id = getattr(d, "evidence_id", "") or (d.get("evidence_id") if isinstance(d, dict) else "")
            if d_id:
                plan_decisions[d_id] = d

    # 1. Source Coverage Verification
    preserved_count = 0
    rewritten_count = 0
    condensed_count = 0
    removed_count = 0
    accidental_loss_count = 0

    for s_id, s_ev in source_ev_map.items():
        if s_id in tailored_ev_map:
            t_ev = tailored_ev_map[s_id]
            clean_s = re.sub(r"^[•\-\*\s]+", "", getattr(s_ev, "normalized_text", "") or getattr(s_ev, "text", "")).strip()
            clean_t = re.sub(r"^[•\-\*\s]+", "", getattr(t_ev, "normalized_text", "") or getattr(t_ev, "text", "")).strip()
            if clean_s == clean_t:
                preserved_count += 1
            else:
                rewritten_count += 1
        else:
            decision = plan_decisions.get(s_id)
            d_action = getattr(decision, "action", "") if decision else ""
            if isinstance(d_action, str):
                d_act_str = d_action.upper()
            elif hasattr(d_action, "value"):
                d_act_str = str(d_action.value).upper()
            else:
                d_act_str = str(d_action).upper()

            if decision and ("REMOVE" in d_act_str or "CONDENSE" in d_act_str):
                d_reason = getattr(decision, "reason", "") or (decision.get("reason") if isinstance(decision, dict) else "")
                if not d_reason and "REMOVE" in d_act_str:
                    violations.append(f"Intentional removal of EvidenceUnit '{s_id}' is missing a mandatory reason.")
                removed_count += 1
            else:
                accidental_loss_count += 1
                violations.append(f"EvidenceUnit '{s_id}' was ACCIDENTALLY_LOST from tailored profile without explicit removal decision.")

    source_coverage_summary = {
        "total_source": len(source_ev_map),
        "preserved": preserved_count,
        "rewritten": rewritten_count,
        "condensed": condensed_count,
        "removed": removed_count,
        "accidental_loss": accidental_loss_count,
    }

    # 2. Per-Evidence Rewrite Truth Verification
    seen_bullet_texts: set[str] = set()
    units_to_revert: set[str] = set()

    for t_id, t_ev in list(tailored_ev_map.items()):
        s_ev = source_ev_map.get(t_id)
        if not s_ev:
            violations.append(f"Phantom EvidenceUnit '{t_id}' added without source provenance.")
            units_to_revert.add(t_id)
            continue

        orig_text = getattr(s_ev, "original_text", "") or getattr(s_ev, "text", "")
        norm_orig = getattr(s_ev, "normalized_text", "") or orig_text
        prop_text = getattr(t_ev, "normalized_text", "") or getattr(t_ev, "text", "")

        clean_prop = re.sub(r"^[•\-\*\s]+", "", prop_text).strip()
        clean_orig = re.sub(r"^[•\-\*\s]+", "", norm_orig).strip()

        unit_has_violation = False

        # Check duplicate bullets
        if clean_prop.lower() in seen_bullet_texts:
            v_msg = f"Duplicated evidence bullet detected across profile: '{clean_prop[:40]}...'"
            structural_violations.append(v_msg)
            violations.append(v_msg)
            unit_has_violation = True
        seen_bullet_texts.add(clean_prop.lower())

        if clean_prop != clean_orig:
            # Bullet was rewritten -> Execute full Truth Guard checks
            # a. Technology Fabrication Check
            if hasattr(source_profile, "get_all_demonstrated_skills"):
                verified_candidate_terms: list[str] = list(source_profile.get_all_demonstrated_skills(include_inferred=False))
            else:
                verified_candidate_terms: list[str] = list(getattr(source_profile, "skills", []))
            if getattr(source_profile, "summary", ""):
                verified_candidate_terms.append(str(source_profile.summary))
            for exp in getattr(source_profile, "experience", []):
                if getattr(exp, "role", ""):
                    verified_candidate_terms.append(str(exp.role))
                if getattr(exp, "company", ""):
                    verified_candidate_terms.append(str(exp.company))
                for b in getattr(exp, "bullets", []):
                    verified_candidate_terms.append(str(b))
                for prog in getattr(exp, "progression", []):
                    if getattr(prog, "title", ""):
                        verified_candidate_terms.append(str(prog.title))
                    for b in getattr(prog, "bullets", []):
                        verified_candidate_terms.append(str(b))
                for grp in getattr(exp, "responsibility_groups", []):
                    if getattr(grp, "heading", ""):
                        verified_candidate_terms.append(str(grp.heading))
                    for b in getattr(grp, "bullets", []):
                        verified_candidate_terms.append(str(b))
            for proj in getattr(source_profile, "projects", []):
                if getattr(proj, "title", ""):
                    verified_candidate_terms.append(str(proj.title))
                if getattr(proj, "technologies", []):
                    verified_candidate_terms.extend([str(t) for t in proj.technologies])
                for b in getattr(proj, "bullets", []):
                    verified_candidate_terms.append(str(b))
            for cert in getattr(source_profile, "certifications", []):
                cert_val = getattr(cert, "name", str(cert))
                if cert_val:
                    verified_candidate_terms.append(str(cert_val))
            for add_sec in getattr(source_profile, "additional_sections", []):
                if getattr(add_sec, "heading", ""):
                    verified_candidate_terms.append(str(add_sec.heading))
                for itm in getattr(add_sec, "items", []):
                    verified_candidate_terms.append(str(itm))
            for ev in getattr(source_profile, "evidence_units", []):
                if getattr(ev, "technologies", []):
                    verified_candidate_terms.extend([str(t) for t in ev.technologies])
                if getattr(ev, "text", ""):
                    verified_candidate_terms.append(str(ev.text))

            unsupported_tech = detect_fabricated_claims(norm_orig, prop_text, "", verified_candidate_terms)
            if unsupported_tech:
                unsupported_technologies.extend(unsupported_tech)
                violations.append(f"EvidenceUnit '{t_id}' contains ungrounded technologies: {', '.join(unsupported_tech)}")
                unit_has_violation = True

            source_entity_id = getattr(s_ev, "entity_id", "") or ""
            source_section = (getattr(s_ev, "section", "") or "").upper()
            entity_collection = {
                "PROJECTS": "projects",
                "EXPERIENCE": "experience",
                "INTERNSHIPS": "internships",
            }.get(source_section)
            source_entity = next(
                (
                    entity for entity in getattr(source_profile, entity_collection, [])
                    if getattr(entity, "id", "") == source_entity_id
                ),
                None,
            ) if entity_collection else None
            if source_entity:
                source_entity_values = [
                    getattr(source_entity, "title", ""),
                    getattr(source_entity, "company", ""),
                    getattr(source_entity, "role", ""),
                    getattr(source_entity, "tech_stack", ""),
                    getattr(source_entity, "location", ""),
                    getattr(source_entity, "dates", ""),
                ]
                source_entity_values.extend(getattr(source_entity, "technologies", []) or [])
                source_entity_values.extend(getattr(source_entity, "bullets", []) or [])
                for progression in getattr(source_entity, "progression", []) or []:
                    source_entity_values.append(getattr(progression, "title", ""))
                    source_entity_values.extend(getattr(progression, "bullets", []) or [])
                source_entity_text = " ".join(str(value) for value in source_entity_values if value)
                entity_tech_violations = detect_entity_technology_violations(
                    prop_text, source_entity_text
                )
                if entity_tech_violations:
                    unsupported_technologies.extend(entity_tech_violations)
                    violations.append(
                        f"EvidenceUnit '{t_id}' introduces technologies not evidenced for its resume entity: "
                        f"{', '.join(entity_tech_violations)}"
                    )
                    unit_has_violation = True

            # b. Metric Alteration / Inflation Check (e.g. 50% -> 60%)
            unsupported_mets = detect_unsupported_metrics(norm_orig, prop_text)
            if unsupported_mets:
                unsupported_metrics.extend(unsupported_mets)
                violations.append(f"EvidenceUnit '{t_id}' contains ungrounded/altered metrics: {', '.join(unsupported_mets)}")
                unit_has_violation = True

            # c. Cross-Entity Contamination Check
            s_ent_id = getattr(s_ev, "entity_id", "") or ""
            entity_viols = detect_entity_boundary_violations(s_ent_id, prop_text, getattr(source_profile, "evidence_units", []))
            if entity_viols:
                for ev_viol in entity_viols:
                    violations.append(f"EvidenceUnit '{t_id}': {ev_viol}")
                unit_has_violation = True

            # d. Scope & Seniority Escalation Check
            scope_viols = detect_unsupported_action_verbs_and_scope(orig_text, prop_text)
            if scope_viols:
                scope_escalations.extend(scope_viols)
                for sc_viol in scope_viols:
                    violations.append(f"EvidenceUnit '{t_id}': {sc_viol}")
                unit_has_violation = True

            # e. Structural Validation (Fragments, dangling starts/ends, truncation)
            struct_viols = detect_sentence_fragments_and_truncation(orig_text, prop_text)
            
            # Reject technology-only fragments (e.g. "• Python, Docker, React.")
            prop_words = [w.strip(",.;:").lower() for w in clean_prop.split() if w.strip(",.;:")]
            if len(prop_words) >= 1 and all(w in ALL_TECH_TERMS or w in {"and", "&", "or"} for w in prop_words):
                struct_viols.append(f"Technology-only fragment without delivery context: '{clean_prop}'")

            if struct_viols:
                structural_violations.extend(struct_viols)
                for st_viol in struct_viols:
                    violations.append(f"EvidenceUnit '{t_id}': {st_viol}")
                unit_has_violation = True

        if unit_has_violation:
            units_to_revert.add(t_id)

    # 3. Safe Failure Fallback: Auto-Revert Failed Bullets
    if auto_revert and units_to_revert:
        for ev_id in units_to_revert:
            s_ev = source_ev_map.get(ev_id)
            if not s_ev:
                continue
            orig_text = getattr(s_ev, "original_text", "") or getattr(s_ev, "text", "")
            
            # Revert in Experience
            for exp in getattr(tailored_profile, "experience", []):
                for ev in getattr(exp, "evidence_units", []):
                    if ev.id == ev_id:
                        ev.normalized_text = orig_text
                exp.bullets = [ev.text for ev in exp.evidence_units]

            # Revert in Projects
            for proj in getattr(tailored_profile, "projects", []):
                for ev in getattr(proj, "evidence_units", []):
                    if ev.id == ev_id:
                        ev.normalized_text = orig_text
                proj.bullets = [ev.text for ev in proj.evidence_units]

            # Revert in Additional Sections
            for add_sec in getattr(tailored_profile, "additional_sections", []):
                for ev in getattr(add_sec, "evidence_units", []):
                    if ev.id == ev_id:
                        ev.normalized_text = orig_text
                add_sec.items = [ev.text for ev in add_sec.evidence_units]

            reverted_evidence_ids.append(ev_id)

        # Sync top-level evidence units
        all_active: list[Any] = []
        for exp in getattr(tailored_profile, "experience", []):
            all_active.extend(exp.evidence_units)
        for proj in getattr(tailored_profile, "projects", []):
            all_active.extend(proj.evidence_units)
        for add_sec in getattr(tailored_profile, "additional_sections", []):
            all_active.extend(add_sec.evidence_units)
        tailored_profile.evidence_units = all_active

    is_valid = (len(violations) == 0) and (accidental_loss_count == 0)

    report = TruthGuardAuditResult(
        is_valid=is_valid,
        violations=violations,
        reverted_evidence_ids=reverted_evidence_ids,
        source_coverage_summary=source_coverage_summary,
        unsupported_technologies=sorted(list(set(unsupported_technologies))),
        unsupported_metrics=sorted(list(set(unsupported_metrics))),
        scope_escalations=sorted(list(set(scope_escalations))),
        structural_violations=sorted(list(set(structural_violations))),
    )

    return tailored_profile, report
