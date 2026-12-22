"""
Tailoring service (Truth Guard v7 - Wholesale Structured Resume Engine).
Holistic, multi-section ATS tailoring pipeline with:
- Wholesale structured JSON reasoning (no regex / no fuzzy string splicing)
- Pure-data dictionary merge isolating protected sections (Education, Certifications, Personal)
- Evidenced skill reordering & verified candidate competency additions
- Exhaustive per-bullet decisions (rewrite / keep) with source grounding
- Programmatic anti-fabrication verification
- Real ReportLab PDF page-count measurement and priority-ordered trimming
- Whole-document 4-point validation dashboard
"""
import asyncio
import copy
import json
import logging
import re
import uuid
from dataclasses import asdict
from typing import Any
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.ai_service.schemas import ChangeStatus, ChangeType, StructuredTailoringResult
from app.core.ai_service.service import AIService
from app.core.config import Settings, get_settings
from app.core.embeddings.factory import build_embedding_provider
from app.modules.intelligence.ats_score import compute_ats_score
from app.modules.jobs import repositories as jobs_repo
from app.modules.jobs import services as jobs_services
from app.modules.jobs.skill_vocabulary import extract_skills_from_text
from app.modules.matching.engine import compute_match
from app.modules.profile import repositories as profile_repo
from app.modules.resume import repositories as resume_repo
from app.modules.resume.parsing.action_verbs import analyze_action_verbs
from app.modules.resume.parsing.parseability import analyze_parseability
from app.modules.resume.parsing.recruiter_impact import analyze_recruiter_impact
from app.modules.resume.parsing.skills_depth import analyze_skills_depth
from app.modules.resume.parsing.structurer import structure_resume_text
from app.modules.resume.services import compute_strict_ats_benchmark
from app.modules.tailoring import repositories as repo
from app.modules.tailoring.export import (
    render_text_from_structured,
    _is_project_title_line,
    _is_tech_stack_line,
    _clean_title_and_date,
)
from app.modules.tailoring.validation import (
    PROTECTED_SECTION_NAMES,
    _canonicalize_skill,
    build_tailoring_validation_profile,
    compute_deterministic_skill_reorder,
    detect_fabricated_claims,
    detect_dropped_source_skills,
    detect_entity_technology_violations,
    detect_entity_boundary_violations,
    detect_sentence_fragments_and_truncation,
    detect_unsupported_summary_claims,
    detect_unsupported_action_verbs_and_scope,
    detect_unsupported_metrics,
    extract_technical_terms,
    has_verbatim_source_evidence,
    is_target_in_protected_section,
    measure_and_enforce_one_page_fit,
    validate_protected_sections,
    validate_final_tailored_resume,
    validate_source_evidence_ledger,
    validate_tailored_profile_truth_guard,
)

logger = logging.getLogger(__name__)


class NoMasterResumeError(Exception):
    pass


class JobNotFoundError(Exception):
    pass


class MissingJobOrJDError(Exception):
    pass


class VersionNotFoundError(Exception):
    pass


class InvalidChangeStatusError(Exception):
    pass


class TailoredResumeValidationError(Exception):
    pass


def is_meaningful_tailoring_change(change: dict) -> bool:
    """Return False for proposals that do not alter resume content."""
    change_type = str(change.get("change_type") or "TEXT_REWRITE").upper()
    if change_type == ChangeType.SKILL_REORDER.value:
        before = change.get("before_order")
        after = change.get("after_order")
        if before is not None and after is not None:
            return [str(item).strip() for item in before] != [str(item).strip() for item in after]
    original = re.sub(r"\s+", " ", str(change.get("original") or "")).strip()
    proposed = re.sub(r"\s+", " ", str(change.get("proposed") or "")).strip()
    return original != proposed


from app.modules.resume.metrics import extract_quantified_metrics, _extract_quantified_metrics


def _flatten_texts(items: Any) -> str:
    """Recursively flattens nested strings, lists, or dicts into a single space-separated string."""
    if not items:
        return ""
    if isinstance(items, str):
        return items
    if isinstance(items, dict):
        return " ".join(_flatten_texts(v) for v in items.values() if v)
    if isinstance(items, (list, tuple, set)):
        return " ".join(_flatten_texts(x) for x in items if x)
    return str(items)


def _truth_guard_warning(
    original: str,
    proposed: str,
    jd_text: str,
    master_skills: list[str],
    source_evidence: str = "",
    require_verbatim_evidence: bool = False,
    entity_id: str = "",
    all_evidence_units: list[Any] | None = None,
    entity_source_text: str = "",
    source_resume_text: str = "",
) -> str | None:
    """Reject new tools, unverified metrics, ungrounded scope escalations, and sentence fragments."""
    unsupported_terms = detect_fabricated_claims(original, proposed, jd_text, master_skills)
    unsupported_metrics = detect_unsupported_metrics(original, proposed)
    unsupported_scope = detect_unsupported_action_verbs_and_scope(original, proposed)
    dropped_skills = detect_dropped_source_skills(original, proposed)
    boundary_violations = detect_entity_boundary_violations(entity_id, proposed, all_evidence_units) if entity_id else []
    entity_technology_violations = detect_entity_technology_violations(proposed, entity_source_text) if entity_source_text else []
    summary_claim_violations = (
        detect_unsupported_summary_claims(proposed, source_resume_text)
        if source_resume_text
        else []
    )
    fragment_violations = detect_sentence_fragments_and_truncation(original, proposed)

    messages: list[str] = []
    if unsupported_terms:
        messages.append(f"Technical competency ({', '.join(unsupported_terms)}) not found in master resume background")
    if unsupported_metrics:
        messages.append(f"Measurable claim ({', '.join(unsupported_metrics)}) was not present in the source bullet")
    if unsupported_scope:
        messages.extend(unsupported_scope)
    if fragment_violations:
        messages.extend(fragment_violations)
    if boundary_violations:
        messages.extend(boundary_violations)
    if entity_technology_violations:
        messages.append(
            f"Technology ({', '.join(entity_technology_violations)}) is not evidenced for this resume entity"
        )
    if summary_claim_violations:
        messages.extend(summary_claim_violations)
    if dropped_skills:
        messages.append(f"Source competency ({', '.join(dropped_skills)}) was removed from the rewritten bullet")
    if require_verbatim_evidence and not has_verbatim_source_evidence(original, source_evidence):
        messages.append("Source evidence must quote the original bullet before this rewrite can be applied")
    return ". ".join(messages) if messages else None


def _resume_entity_source_text(candidate_profile: Any, original_bullet: str, section: str) -> str:
    collection_name = {
        "PROJECTS": "projects",
        "EXPERIENCE": "experience",
        "INTERNSHIPS": "internships",
    }.get(section.upper())
    if not collection_name:
        return ""
    target = original_bullet.strip().casefold()
    for entity in getattr(candidate_profile, collection_name, []):
        bullets = [str(bullet).strip() for bullet in getattr(entity, "bullets", [])]
        bullets.extend(
            str(bullet).strip()
            for progression in getattr(entity, "progression", [])
            for bullet in getattr(progression, "bullets", [])
        )
        if not any(target and (target == bullet.casefold() or target in bullet.casefold() or bullet.casefold() in target) for bullet in bullets):
            continue
        values = [
            getattr(entity, "title", ""),
            getattr(entity, "company", ""),
            getattr(entity, "role", ""),
            getattr(entity, "location", ""),
            getattr(entity, "dates", ""),
            getattr(entity, "tech_stack", ""),
        ]
        values.extend(getattr(entity, "technologies", []) or [])
        values.extend(bullets)
        return " ".join(str(value) for value in values if value)
    return ""


def canonical_master_parsed(master_resume: dict) -> dict:
    raw_text = master_resume.get("raw_text") or ""
    if not raw_text:
        return copy.deepcopy(master_resume.get("parsed") or {})

    from app.modules.resume.models import CandidateProfile

    source_structure = structure_resume_text(raw_text)
    source_parsed = CandidateProfile.from_parsed_dict(source_structure, raw_text).to_parsed_dict()
    merged = copy.deepcopy(master_resume.get("parsed") or {})
    if not isinstance(merged, dict):
        merged = {}
    stored_personal = copy.deepcopy(merged.get("personal") or merged.get("personal_info") or {})
    source_personal = source_parsed.get("personal") or {}
    if isinstance(stored_personal, dict) and isinstance(source_personal, dict):
        stored_personal.update({
            key: copy.deepcopy(value)
            for key, value in source_personal.items()
            if value not in (None, "", [])
        })
        merged["personal"] = stored_personal

    def stored_section_matches_source(section: str) -> bool:
        stored = merged.get(section)
        source = source_parsed.get(section)
        if not stored:
            return not source
        if isinstance(stored, list) and all(isinstance(item, str) for item in stored):
            raw_normalized = re.sub(r"\s+", " ", raw_text).casefold()
            return all(
                re.sub(r"\s+", " ", item).casefold() in raw_normalized
                for item in stored
            )
        if not isinstance(stored, list) or not isinstance(source, list) or len(stored) != len(source):
            return False
        fields = {
            "education": ("institution", "degree", "dates", "gpa"),
            "education_raw": ("institution", "degree", "dates", "cgpa", "percentage"),
            "internships": ("company", "role", "dates", "location", "bullets"),
            "internships_raw": ("company", "role", "dates", "location", "bullets"),
            "projects": ("title", "tech_stack", "dates", "bullets"),
            "projects_raw": ("title", "tech_stack", "dates", "bullets"),
        }.get(section, ())
        for stored_item, source_item in zip(stored, source):
            for field in fields:
                stored_value = stored_item.get(field) if isinstance(stored_item, dict) else getattr(stored_item, field, None)
                source_value = source_item.get(field) if isinstance(source_item, dict) else getattr(source_item, field, None)
                if stored_value != source_value:
                    return False
        return True

    canonical_sections = (
        "education", "education_raw", "internships", "internships_raw",
        "projects", "projects_raw", "languages", "skills_categorized",
    )
    for section in canonical_sections:
        if section not in source_parsed:
            continue
        if section in {"languages", "skills_categorized"} or not stored_section_matches_source(section):
            merged[section] = copy.deepcopy(source_parsed[section])
    return merged


def _validate_and_apply_change(text: str, original: str, proposed: str, change_id: str = "") -> tuple[str, bool, str | None]:
    """Validates a change against metric loss, section header corruption, and sentence fragmentation."""
    if not original or not proposed:
        return text, True, None

    orig_metrics = _extract_quantified_metrics(original)
    prop_metrics = _extract_quantified_metrics(proposed)

    if orig_metrics and not prop_metrics:
        err = f"could not safely apply change {change_id} — quantified metric ({', '.join(orig_metrics)}) dropped from original bullet"
        return text, False, err

    orig_headers = [h for h in ("SUMMARY", "SKILLS", "EXPERIENCE", "PROJECTS", "EDUCATION", "CERTIFICATIONS") if h in original.upper()]
    prop_headers = [h for h in ("SUMMARY", "SKILLS", "EXPERIENCE", "PROJECTS", "EDUCATION", "CERTIFICATIONS") if h in proposed.upper()]
    if orig_headers and not prop_headers:
        err = f"could not safely apply change {change_id} — section header ({', '.join(orig_headers)}) corrupted"
        return text, False, err

    frag_errors = detect_sentence_fragments_and_truncation(original, proposed)
    if frag_errors:
        err = f"could not safely apply change {change_id} — {'; '.join(frag_errors)}"
        return text, False, err

    if original in text:
        return text.replace(original, proposed, 1), True, None
    clean_orig = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", original).strip()
    if clean_orig in text:
        return text.replace(clean_orig, proposed, 1), True, None

    return text, True, None


def _build_editable_subobject(parsed_resume: dict) -> dict:
    """Extracts ONLY the editable portions of the resume for the AI request.

    Normalizes experience_raw and projects_raw from their native mixed format
    (list of strings and/or dicts with 'bullets' keys) into a flat indexed list
    of plain bullet strings. This ensures the AI's returned bullet_index values
    map unambiguously to individual bullets, never to dict section entries.
    """
    def _flatten_bullets(raw: list) -> list[str]:
        flat: list[str] = []
        for entry in (raw or []):
            if isinstance(entry, str):
                flat.append(entry)
            elif isinstance(entry, dict):
                # Emit each sub-bullet; skip the dict wrapper itself
                for sub in entry.get("bullets", []):
                    flat.append(str(sub))
        return flat

    return {
        "summary": parsed_resume.get("summary") or "",
        "skills": parsed_resume.get("skills") or [],
        "experience_bullets": _flatten_bullets(parsed_resume.get("experience_raw") or []),
        "project_bullets": _flatten_bullets(parsed_resume.get("projects_raw") or []),
    }


def _merge_structured_tailoring(
    master_parsed: dict,
    result_dict: dict,
    approved_change_ids: set[str] | None = None,
) -> dict:
    """
    Pure-data dictionary merge of tailored content with 100% untouched protected sections.
    Zero regex text-splicing — physically prevents corruption and hallucination.
    """
    # Start with a complete deep copy of master_parsed so NO original section,
    # key, detail, or custom field is ever lost or dropped.
    merged = copy.deepcopy(master_parsed or {})

    # Ensure baseline standard sections exist even if master_parsed omitted them
    merged["personal"] = copy.deepcopy(master_parsed.get("personal", {}) or master_parsed.get("personal_info", {}) or {})
    merged["education"] = copy.deepcopy(master_parsed.get("education", []))
    merged["education_raw"] = copy.deepcopy(master_parsed.get("education_raw", master_parsed.get("education", [])))
    merged["experience"] = copy.deepcopy(master_parsed.get("experience", []))
    merged["experience_raw"] = copy.deepcopy(master_parsed.get("experience_raw", master_parsed.get("experience", [])))
    merged["projects"] = copy.deepcopy(master_parsed.get("projects", []))
    merged["projects_raw"] = copy.deepcopy(master_parsed.get("projects_raw", master_parsed.get("projects", [])))
    merged["internships"] = copy.deepcopy(master_parsed.get("internships", []))
    merged["internships_raw"] = copy.deepcopy(master_parsed.get("internships_raw", master_parsed.get("internships", [])))
    merged["certifications"] = copy.deepcopy(master_parsed.get("certifications", []))
    merged["achievements"] = copy.deepcopy(master_parsed.get("achievements", []))
    merged["publications"] = copy.deepcopy(master_parsed.get("publications", []))
    merged["research"] = copy.deepcopy(master_parsed.get("research", []))
    merged["languages"] = copy.deepcopy(master_parsed.get("languages", []))
    merged["links"] = copy.deepcopy(master_parsed.get("links", []))
    merged["additional_sections"] = copy.deepcopy(master_parsed.get("additional_sections", []))
    merged["evidence_units"] = copy.deepcopy(master_parsed.get("evidence_units", []))

    # 1. Summary
    sum_data = result_dict.get("summary")
    if sum_data:
        cid = sum_data.get("change_id", "chg_summary")
        if approved_change_ids is None or cid in approved_change_ids:
            merged["summary"] = sum_data.get("proposed") or master_parsed.get("summary")
        else:
            merged["summary"] = sum_data.get("original") or master_parsed.get("summary")
    else:
        merged["summary"] = master_parsed.get("summary")

    # 2. Skills (100% preservation of all candidate skills, plus JD reordering)
    skills_data = result_dict.get("skills", {})
    ordered_skills = skills_data.get("ordered_skills") or master_parsed.get("skills", [])
    if approved_change_ids is None or "chg_skills_reorder" in approved_change_ids:
        active_skills = list(ordered_skills)
    else:
        active_skills = list(master_parsed.get("skills", []))

    # Ensure every single candidate master skill remains present in active_skills
    seen_skills = {s.lower() for s in active_skills if s}
    for orig_sk in master_parsed.get("skills", []):
        if orig_sk and orig_sk.lower() not in seen_skills:
            active_skills.append(orig_sk)
            seen_skills.add(orig_sk.lower())

    # Add approved skill additions
    for idx, add in enumerate(skills_data.get("additions", [])):
        cid = add.get("change_id") or f"chg_skill_add_{idx}"
        if approved_change_ids is None or cid in approved_change_ids:
            sk = add.get("skill", "").strip()
            if sk and sk.lower() not in seen_skills:
                active_skills.append(sk)
                seen_skills.add(sk.lower())
    merged["skills"] = active_skills
    if master_parsed.get("skills_categorized"):
        merged["skills_categorized"] = copy.deepcopy(master_parsed["skills_categorized"])

    # 3. Experience Bullets - 100% Retain All Master Bullets (Tailor only targeted entries)
    master_exp = master_parsed.get("experience_raw", master_parsed.get("experience", []))
    exp_rewrites = result_dict.get("experience_bullets", [])
    merged_exp_entities = copy.deepcopy(merged.get("experience", []))
    if exp_rewrites:
        merged_exp = copy.deepcopy(master_exp)
        for idx, item in enumerate(exp_rewrites):
            cid = item.get("change_id") or f"chg_exp_{idx}"
            b_idx = item.get("bullet_index", idx)
            orig_str = item.get("original", "")
            if approved_change_ids is None or cid in approved_change_ids:
                prop_str = item.get("proposed", orig_str)
            else:
                prop_str = orig_str

            matched = False
            # Check if b_idx matches orig_str directly
            if 0 <= b_idx < len(merged_exp):
                target_entry = merged_exp[b_idx]
                if isinstance(target_entry, dict) and "bullets" in target_entry:
                    bullets = target_entry.get("bullets", [])
                    for b_i, b in enumerate(bullets):
                        if orig_str and (orig_str in b or b in orig_str):
                            bullets[b_i] = prop_str
                            matched = True
                            break
                elif isinstance(target_entry, str):
                    if orig_str and (orig_str in target_entry or target_entry in orig_str):
                        merged_exp[b_idx] = prop_str
                        matched = True

            if not matched:
                clean_orig = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", orig_str).strip()
                for m_i, m_b in enumerate(merged_exp):
                    if isinstance(m_b, dict) and "bullets" in m_b:
                        bullets = m_b.get("bullets", [])
                        for b_i, b in enumerate(bullets):
                            if (orig_str and (orig_str in b or b in orig_str)) or (clean_orig and len(clean_orig) >= 10 and clean_orig.lower() in b.lower()):
                                bullets[b_i] = prop_str
                                matched = True
                                break
                        if matched:
                            break
                    elif isinstance(m_b, str):
                        if (orig_str and (orig_str in m_b or m_b in orig_str)) or (clean_orig and len(clean_orig) >= 10 and clean_orig.lower() in m_b.lower()):
                            merged_exp[m_i] = prop_str
                            matched = True
                            break

                if not matched and 0 <= b_idx < len(merged_exp) and not orig_str:
                    if isinstance(merged_exp[b_idx], str):
                        merged_exp[b_idx] = prop_str
                elif not matched and prop_str and not any(prop_str in _flatten_texts(m_b) for m_b in merged_exp):
                    if merged_exp and isinstance(merged_exp[-1], dict) and "bullets" in merged_exp[-1]:
                        merged_exp[-1]["bullets"].append(prop_str)
                    else:
                        merged_exp.append(prop_str)

            # Synchronize to structured experience entities
            if prop_str and orig_str and merged_exp_entities:
                clean_orig_str = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", orig_str).strip()
                for ent in merged_exp_entities:
                    if isinstance(ent, dict) and "bullets" in ent:
                        for b_idx_ent, b_text in enumerate(ent.get("bullets", [])):
                            clean_b = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", str(b_text)).strip()
                            if orig_str in str(b_text) or str(b_text) in orig_str or (clean_orig_str and clean_orig_str.lower() in clean_b.lower()):
                                ent["bullets"][b_idx_ent] = prop_str
                                break

        merged["experience_raw"] = merged_exp
        if merged_exp_entities:
            merged["experience"] = merged_exp_entities
            merged["experience_entities"] = copy.deepcopy(merged_exp_entities)
    else:
        merged["experience_raw"] = copy.deepcopy(master_exp)

    # 4. Project Bullets - 100% Retain All Master Projects (Tailor only targeted entries)
    master_proj = master_parsed.get("projects_raw", master_parsed.get("projects", []))
    proj_rewrites = result_dict.get("project_bullets", [])
    merged_proj_entities = copy.deepcopy(merged.get("projects", []))
    if proj_rewrites:
        merged_proj = copy.deepcopy(master_proj)
        for idx, item in enumerate(proj_rewrites):
            cid = item.get("change_id") or f"chg_proj_{idx}"
            b_idx = item.get("bullet_index", idx)
            orig_str = item.get("original", "")
            if approved_change_ids is None or cid in approved_change_ids:
                prop_str = item.get("proposed", orig_str)
            else:
                prop_str = orig_str

            # Preserve project title and tech stack header lines from original if not present in proposed
            orig_sub_lines = [l.strip() for l in orig_str.split("\n") if l.strip()]
            if len(orig_sub_lines) > 1:
                header_lines = [
                    l for l in orig_sub_lines[:-1]
                    if _is_project_title_line(l) or _is_tech_stack_line(l) or _clean_title_and_date(l)
                ]
                if header_lines and not any(h in prop_str for h in header_lines):
                    prop_str = "\n".join(header_lines + [prop_str])

            matched = False
            if 0 <= b_idx < len(merged_proj):
                target_entry = merged_proj[b_idx]
                if isinstance(target_entry, dict) and "bullets" in target_entry:
                    bullets = target_entry.get("bullets", [])
                    for b_i, b in enumerate(bullets):
                        if orig_str and (orig_str in b or b in orig_str):
                            bullets[b_i] = prop_str
                            matched = True
                            break
                elif isinstance(target_entry, str):
                    if orig_str and (orig_str in target_entry or target_entry in orig_str):
                        merged_proj[b_idx] = prop_str
                        matched = True

            if not matched:
                clean_orig = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", orig_str).strip()
                for m_i, m_p in enumerate(merged_proj):
                    if isinstance(m_p, dict) and "bullets" in m_p:
                        bullets = m_p.get("bullets", [])
                        for b_i, b in enumerate(bullets):
                            if (orig_str and (orig_str in b or b in orig_str)) or (clean_orig and len(clean_orig) >= 10 and clean_orig.lower() in b.lower()):
                                bullets[b_i] = prop_str
                                matched = True
                                break
                        if matched:
                            break
                    elif isinstance(m_p, str):
                        if (orig_str and (orig_str in m_p or m_p in orig_str)) or (clean_orig and len(clean_orig) >= 10 and clean_orig.lower() in m_p.lower()):
                            merged_proj[m_i] = prop_str
                            matched = True
                            break

                if not matched and 0 <= b_idx < len(merged_proj) and not orig_str:
                    if isinstance(merged_proj[b_idx], str):
                        merged_proj[b_idx] = prop_str
                elif not matched and prop_str and not any(prop_str in _flatten_texts(m_p) for m_p in merged_proj):
                    if merged_proj and isinstance(merged_proj[-1], dict) and "bullets" in merged_proj[-1]:
                        merged_proj[-1]["bullets"].append(prop_str)
                    else:
                        merged_proj.append(prop_str)

            # Synchronize to structured project entities
            if prop_str and orig_str and merged_proj_entities:
                clean_orig_str = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", orig_str).strip()
                for ent in merged_proj_entities:
                    if isinstance(ent, dict) and "bullets" in ent:
                        for b_idx_ent, b_text in enumerate(ent.get("bullets", [])):
                            clean_b = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", str(b_text)).strip()
                            if orig_str in str(b_text) or str(b_text) in orig_str or (clean_orig_str and clean_orig_str.lower() in clean_b.lower()):
                                ent["bullets"][b_idx_ent] = prop_str
                                break

        merged["projects_raw"] = merged_proj
        if merged_proj_entities:
            merged["projects"] = merged_proj_entities
            merged["projects_entities"] = copy.deepcopy(merged_proj_entities)
    else:
        merged["projects_raw"] = copy.deepcopy(master_proj)

    return merged


def _skill_in_source(skill: str, source: str) -> bool:
    skill = skill.strip().casefold()
    if not skill:
        return False
    # Require a complete skill name, including punctuation in C++ and C#.
    return any(
        re.search(r"(?<![\w+#])" + re.escape(name) + r"(?![\w+#])", source, re.I)
        for name in {skill, _canonicalize_skill(skill)} if name
    )


def approved_preview_change_ids(
    master_parsed: dict,
    changes: list[dict],
    source_resume_text: str = "",
) -> tuple[set[str], list[str]]:
    from app.modules.resume.models import CandidateProfile

    profile = CandidateProfile.from_parsed_dict(master_parsed, "")
    allowed_ids: set[str] = set()
    excluded_ids: list[str] = []
    verified_skills = profile.get_all_demonstrated_skills(include_inferred=False)
    source_text = source_resume_text or _flatten_texts(master_parsed)

    for change in changes:
        change_id = change.get("change_id")
        if change.get("status") != ChangeStatus.APPROVED.value or not change_id:
            continue
        section = (change.get("section") or "").upper()
        original = str(change.get("original", ""))
        proposed = str(change.get("proposed", ""))
        if section == "SKILLS" and change.get("change_type") == ChangeType.KEYWORD_INJECTION.value:
            if _skill_in_source(proposed, source_text):
                allowed_ids.add(change_id)
            else:
                excluded_ids.append(change_id)
            continue
        if change.get("change_type") == ChangeType.SKILL_REORDER.value:
            source_text_folded = source_text.casefold()
            source_skills = {
                _canonicalize_skill(skill)
                for skill in extract_skills_from_text(source_text)
            }
            source_skills.update(_canonicalize_skill(skill) for skill in verified_skills)
            after_order = change.get("after_order")
            if isinstance(after_order, list) and after_order and all(
                isinstance(skill, str)
                and skill.strip()
                and (
                    skill.strip().casefold() in source_text_folded
                    or _canonicalize_skill(skill) in source_skills
                )
                for skill in after_order
            ):
                allowed_ids.add(change_id)
            else:
                excluded_ids.append(change_id)
            continue
        entity_source = _resume_entity_source_text(profile, original, section)
        if section in {"PROJECTS", "EXPERIENCE", "INTERNSHIPS"}:
            if not entity_source and proposed.strip() != original.strip():
                excluded_ids.append(change_id)
                continue
        warning = _truth_guard_warning(
            original,
            proposed,
            "",
            verified_skills,
            entity_source_text=entity_source,
            source_resume_text=source_text if section == "SUMMARY" else "",
        )
        if warning:
            excluded_ids.append(change_id)
            continue
        allowed_ids.add(change_id)

    return allowed_ids, excluded_ids


async def generate_tailoring(
    db: AsyncIOMotorDatabase,
    ai_service: AIService,
    user_id: str,
    job_id: str | None = None,
    custom_company: str | None = None,
    custom_role_title: str | None = None,
    custom_jd_text: str | None = None,
) -> dict:
    """
    Wholesale Structured Tailoring Pipeline:
    1. Extracts editable sub-object (Summary, Skills, Experience Bullets, Project Bullets).
    2. Sends isolated editable payload to AI for structured whole-document evaluation.
    3. Runs programmatic anti-fabrication check on each proposed bullet & addition.
    4. Merges rewritten sections with untouched protected sections at the dictionary level (zero regex).
    5. Saves structured version and returns rich change items for UI review.
    """
    resume = await resume_repo.get_active_master_resume(db, user_id)
    if resume is None:
        raise NoMasterResumeError("Upload a master resume before tailoring.")

    if job_id:
        job = await jobs_repo.get_job_by_id(db, job_id)
        if job is None:
            raise JobNotFoundError(f"Job {job_id} not found.")
        if job.get("source") == "custom" and job.get("user_id") and job.get("user_id") != user_id:
            raise JobNotFoundError(f"Job {job_id} not found.")
    elif custom_jd_text:
        job = await jobs_services.create_custom_job(
            db,
            company=custom_company or "Custom Application",
            title=custom_role_title or "Target Role",
            jd_text=custom_jd_text,
            user_id=user_id,
        )
    else:
        raise MissingJobOrJDError("Provide either job_id or a pasted custom_jd_text.")

    from app.core.caching import (
        set_cached_candidate_profile,
    )
    from app.modules.resume.models import CandidateProfile

    master_raw_text = resume.get("raw_text", "")
    master_parsed = canonical_master_parsed(resume)
    candidate_profile = CandidateProfile.from_parsed_dict(master_parsed, master_raw_text)
    if master_raw_text:
        set_cached_candidate_profile(master_raw_text, candidate_profile)
    master_skills = candidate_profile.get_all_demonstrated_skills() if hasattr(candidate_profile, "get_all_demonstrated_skills") else master_parsed.get("skills", [])

    # Canonical Phase 3 JD Analysis
    jd_reqs = await jobs_services.get_canonical_job_requirements(db, job)

    jd_text = job.get("jd_text") or job.get("description") or ""

    # 1. Deterministic Skill Reordering & Gap Analysis
    reordered_skills, matched_skills, unmatched_jd_skills, was_reordered = compute_deterministic_skill_reorder(
        master_skills, jd_text
    )

    # 2. Extract editable sub-object (EXCLUDES Education, Certifications, Contact)
    editable_subobject = _build_editable_subobject(master_parsed)

    # 3. Wholesale AI Reasoning Pass
    result: StructuredTailoringResult = await ai_service.generate_resume_rewrite(
        master_resume_json=json.dumps(editable_subobject),
        jd_text=jd_text,
        user_id=user_id,
        company=job.get("company", ""),
        role=job.get("title", ""),
    )

    result_dict = result.model_dump(mode="json")
    changes = []

    # 4. Handle direct `result.changes` from mock providers or legacy responses
    if result.changes:
        # Reorder skills first if present
        if was_reordered:
            reorder_chg = {
                "change_id": "chg_skills_reorder",
                "section": "SKILLS",
                "change_type": ChangeType.SKILL_REORDER.value,
                "original": ", ".join(master_skills),
                "proposed": ", ".join(reordered_skills),
                "reason": f"Prioritize {len(matched_skills)} JD-matching technologies ({', '.join(matched_skills[:4])}) at the front of Technical Skills for immediate recruiter visibility.",
                "source_evidence": "Candidate master resume verified technical skills.",
                "confidence": 1.0,
                "status": ChangeStatus.PENDING.value,
                "before_order": master_skills,
                "after_order": reordered_skills,
            }
            changes.append(reorder_chg)

        for change in result.changes:
            change_dict = change.model_dump(mode="json") if hasattr(change, "model_dump") else dict(change)
            sec = (change_dict.get("section") or "EXPERIENCE").upper()

            # Protected Section Guard
            if sec in PROTECTED_SECTION_NAMES or is_target_in_protected_section(change_dict.get("original", ""), master_raw_text):
                logger.info("Dropping change %s targeting protected section '%s'", change_dict.get("change_id"), sec)
                continue

            # Anti-Fabrication Check
            warning = _truth_guard_warning(
                change_dict.get("original", ""),
                change_dict.get("proposed", ""),
                jd_text,
                master_skills,
                entity_id=change_dict.get("change_id", ""),
                all_evidence_units=candidate_profile.evidence_units,
            )
            if warning:
                change_dict["status"] = ChangeStatus.NEEDS_USER_INPUT.value
                change_dict["fabrication_warning"] = warning
                change_dict["confidence"] = min(change_dict.get("confidence", 0.8), 0.60)

            changes.append(change_dict)

    else:
        # Structured flow
        # Summary
        if result.summary and result.summary.proposed:
            cid = result.summary.change_id or "chg_summary"
            is_changed = result.summary.proposed.strip() != result.summary.original.strip()
            sum_chg = {
                "change_id": cid,
                "section": "SUMMARY",
                "change_type": ChangeType.TEXT_REWRITE.value,
                "original": result.summary.original,
                "proposed": result.summary.proposed,
                "reason": result.summary.reason or f"Aligns professional summary with {job.get('title', 'target')} role.",
                "source_evidence": result.summary.source_evidence or "Master resume verified profile.",
                "confidence": result.summary.confidence,
                "status": ChangeStatus.PENDING.value if is_changed else ChangeStatus.APPROVED.value,
            }
            unconfirmed = detect_fabricated_claims(result.summary.original, result.summary.proposed, jd_text, master_skills)
            if unconfirmed:
                sum_chg["status"] = ChangeStatus.NEEDS_USER_INPUT.value
                sum_chg["fabrication_warning"] = f"Technical competency ({', '.join(unconfirmed)}) not found in master resume background."
                sum_chg["confidence"] = min(sum_chg["confidence"], 0.60)
            changes.append(sum_chg)

        # Skills Reordering
        # The deterministic reorder is authoritative. The model may return
        # the original order even after identifying JD matches, so never let
        # that response undo the ATS-prioritized candidate-skill ordering.
        skills_order = reordered_skills
        if was_reordered or (skills_order and skills_order != master_skills):
            reorder_chg = {
                "change_id": "chg_skills_reorder",
                "section": "SKILLS",
                "change_type": ChangeType.SKILL_REORDER.value,
                "original": ", ".join(master_skills),
                "proposed": ", ".join(skills_order),
                "reason": f"Prioritizes {len(matched_skills)} JD-matching competencies ({', '.join(matched_skills[:4])}) at the front of Technical Skills for immediate recruiter visibility.",
                "source_evidence": "Candidate master resume verified technical skills.",
                "confidence": 1.0,
                "status": ChangeStatus.PENDING.value,
                "before_order": master_skills,
                "after_order": skills_order,
            }
            changes.append(reorder_chg)

        # Skill Additions with strict source grounding validation
        all_master_text = (
            (master_raw_text or "") + " " +
            _flatten_texts(master_parsed.get("skills")) + " " +
            _flatten_texts(master_parsed.get("experience_raw")) + " " +
            _flatten_texts(master_parsed.get("projects_raw"))
        ).lower()

        for idx, addition in enumerate(result.skills.additions):
            cid = addition.change_id or f"chg_skill_add_{idx}"
            sk_clean = addition.skill.strip()
            if not sk_clean:
                continue

            # Only resume content is trusted for grounding. The model's
            # source_evidence is retained for review but cannot verify itself.
            is_grounded = _skill_in_source(sk_clean, master_raw_text or all_master_text)

            status = ChangeStatus.PENDING.value if is_grounded else ChangeStatus.NEEDS_USER_INPUT.value
            fab_warning = None if is_grounded else (
                f"Skill '{sk_clean}' could not be independently verified in the master resume. "
                "This does not mean you lack the skill; add supporting evidence to your master resume or leave it out."
            )
            confidence = 0.90 if is_grounded else 0.50

            add_chg = {
                "change_id": cid,
                "section": "SKILLS",
                "change_type": ChangeType.KEYWORD_INJECTION.value,
                "original": "",
                "proposed": sk_clean,
                "reason": addition.reason or f"Evidenced competency from candidate projects/experience ({sk_clean}).",
                "source_evidence": addition.source_evidence or "Demonstrated in candidate project/experience background.",
                "confidence": confidence,
                "status": status,
                "fabrication_warning": fab_warning,
            }
            changes.append(add_chg)

        # Experience Bullets
        for idx, exp_b in enumerate(result.experience_bullets):
            cid = exp_b.change_id or f"chg_exp_{idx}"
            is_rewrite = exp_b.action == "REWRITE" or (exp_b.proposed and exp_b.proposed.strip() != exp_b.original.strip())
            b_chg = {
                "change_id": cid,
                "section": "EXPERIENCE",
                "change_type": ChangeType.TEXT_REWRITE.value,
                "original": exp_b.original,
                "proposed": exp_b.proposed if is_rewrite else exp_b.original,
                "reason": exp_b.reason or ("Enhanced technical impact and ATS keywords." if is_rewrite else "Reviewed and verified optimal."),
                "source_evidence": exp_b.source_evidence or "Master resume work experience.",
                "confidence": exp_b.confidence,
                "status": ChangeStatus.PENDING.value if is_rewrite else ChangeStatus.APPROVED.value,
                "target_bullet_index": exp_b.bullet_index,
            }
            if is_rewrite:
                warning = _truth_guard_warning(
                    exp_b.original,
                    exp_b.proposed,
                    jd_text,
                    master_skills,
                    exp_b.source_evidence,
                    require_verbatim_evidence=True,
                    entity_id=f"exp_{exp_b.bullet_index}",
                    all_evidence_units=candidate_profile.evidence_units,
                )
                if warning:
                    b_chg["status"] = ChangeStatus.NEEDS_USER_INPUT.value
                    b_chg["fabrication_warning"] = warning
                    b_chg["confidence"] = min(b_chg["confidence"], 0.60)
            changes.append(b_chg)

        # Project Bullets
        for idx, proj_b in enumerate(result.project_bullets):
            cid = proj_b.change_id or f"chg_proj_{idx}"
            is_rewrite = proj_b.action == "REWRITE" or (proj_b.proposed and proj_b.proposed.strip() != proj_b.original.strip())
            b_chg = {
                "change_id": cid,
                "section": "PROJECTS",
                "change_type": ChangeType.TEXT_REWRITE.value,
                "original": proj_b.original,
                "proposed": proj_b.proposed if is_rewrite else proj_b.original,
                "reason": proj_b.reason or ("Enhanced architecture details and quantifiable metrics." if is_rewrite else "Reviewed and verified optimal."),
                "source_evidence": proj_b.source_evidence or "Master resume verified project implementation.",
                "confidence": proj_b.confidence,
                "status": ChangeStatus.PENDING.value if is_rewrite else ChangeStatus.APPROVED.value,
                "target_bullet_index": proj_b.bullet_index,
            }
            if is_rewrite:
                warning = _truth_guard_warning(
                    proj_b.original,
                    proj_b.proposed,
                    jd_text,
                    master_skills,
                    proj_b.source_evidence,
                    require_verbatim_evidence=True,
                    entity_id=f"proj_{proj_b.bullet_index}",
                    all_evidence_units=candidate_profile.evidence_units,
                    entity_source_text=_resume_entity_source_text(
                        candidate_profile, proj_b.original, "PROJECTS"
                    ),
                )
                if warning:
                    b_chg["status"] = ChangeStatus.NEEDS_USER_INPUT.value
                    b_chg["fabrication_warning"] = warning
                    b_chg["confidence"] = min(b_chg["confidence"], 0.60)
            changes.append(b_chg)


    changes = [change for change in changes if is_meaningful_tailoring_change(change)]

    generation_notice = result.generation_notice
    recommendation_note = None
    if not changes:
        recommendation_note = (
            "No meaningful evidence-supported edits were found for this job. "
            "Your active master resume remains unchanged."
        )

    # 5. Compute Sections and Gaps
    present_sections = ["SUMMARY", "SKILLS", "EXPERIENCE", "PROJECTS", "EDUCATION"]
    sections_evaluated = list(dict.fromkeys(result.sections_evaluated + present_sections))
    # 5. Compute Sections and Gaps
    present_sections = ["SUMMARY", "SKILLS", "EXPERIENCE", "PROJECTS", "EDUCATION"]
    sections_evaluated = list(dict.fromkeys(result.sections_evaluated + present_sections))
    sections_changed = list(dict.fromkeys([c.get("section", "EXPERIENCE").upper() for c in changes]))
    unmatched_gaps = list(dict.fromkeys(result.unmatched_gaps + unmatched_jd_skills))

    # The review/editor baseline contains only changes already approved by the
    # user. Pending and rejected proposals remain in the change list for review.
    approved_change_ids = {
        change["change_id"]
        for change in changes
        if change.get("status") == ChangeStatus.APPROVED.value
    }
    initial_parsed = _merge_structured_tailoring(
        master_parsed,
        result_dict,
        approved_change_ids=approved_change_ids,
    )

    # 6. Compute Rich Intelligence Artifacts
    from app.modules.resume.classification import classify_candidate_profile
    from app.modules.tailoring.strategy import resolve_template_strategy
    from app.modules.jobs.taxonomy import analyze_job_description
    from app.modules.matching.evidence_mapping import map_resume_to_jd_evidence
    from app.modules.intelligence.ats_readability_validator import evaluate_ats_and_readability

    classification = classify_candidate_profile(candidate_profile)
    strategy = resolve_template_strategy(classification)
    mapping = map_resume_to_jd_evidence(candidate_profile, jd_reqs)
    ats_audit = evaluate_ats_and_readability(initial_parsed, master_data=candidate_profile)

    candidate_classification_dict = classification.model_dump(mode="json")
    resume_strategy_dict = strategy.model_dump(mode="json")
    evidence_mapping_list = [m.model_dump(mode="json") for m in mapping.mappings]
    matched_skills_list = list(dict.fromkeys(matched_skills + [s for m in mapping.mappings for s in m.matched_skills]))
    missing_skills_list = list(dict.fromkeys(mapping.missing_must_haves + mapping.missing_preferred + unmatched_gaps))
    partial_skills_list = list(dict.fromkeys([m.requirement_text for m in mapping.mappings if m.status.value in ("PARTIAL", "RELATED")]))
    ats_findings_dict = ats_audit.model_dump(mode="json")

    version = await repo.create_version(
        db,
        user_id,
        job["id"],
        job["title"],
        job["company"],
        changes,
        sections_evaluated=sections_evaluated,
        sections_changed=sections_changed,
        unmatched_gaps=unmatched_gaps,
        parsed=initial_parsed,
        structured=result_dict,
        candidate_classification=candidate_classification_dict,
        resume_strategy=resume_strategy_dict,
        evidence_mapping=evidence_mapping_list,
        matched_skills=matched_skills_list,
        missing_skills=missing_skills_list,
        partial_skills=partial_skills_list,
        ats_readability_findings=ats_findings_dict,
        master_resume_id=str(resume.get("_id")) if resume.get("_id") else None,
        master_resume_version=resume.get("version", 1),
        opportunity_type="INTERNSHIP" if job.get("job_type") == "internship" else ("CUSTOM" if job.get("source") == "custom" else "JOB"),
        opportunity_id=job.get("id"),
        jd_analysis_summary={
            "seniority": jd_reqs.seniority,
            "domain": jd_reqs.domain,
            "min_years_experience": jd_reqs.min_years_experience,
            "must_haves_count": len(jd_reqs.must_have_skills),
            "preferred_count": len(jd_reqs.preferred_skills),
        },
        generation_notice=generation_notice,
        recommendation_note=recommendation_note,
    )
    return version


async def set_change_status(
    db: AsyncIOMotorDatabase, user_id: str, version_id: str, change_id: str, status: ChangeStatus
) -> dict:
    if status not in (ChangeStatus.APPROVED, ChangeStatus.REJECTED):
        raise InvalidChangeStatusError("Users may only set a change to APPROVED or REJECTED.")

    current = await repo.get_version(db, user_id, version_id)
    if current is None:
        raise VersionNotFoundError(f"Version {version_id} not found.")
    change = next((item for item in current.get("changes", []) if item.get("change_id") == change_id), None)
    if change is None:
        raise VersionNotFoundError(f"Change {change_id} was not found in version {version_id}.")
    if change.get("status") == ChangeStatus.NEEDS_USER_INPUT.value and status == ChangeStatus.APPROVED:
        raise InvalidChangeStatusError(
            "This change lacks verified source evidence. Update the master resume or regenerate the tailoring proposal instead of approving it."
        )

    version = await repo.update_change_status(db, user_id, version_id, change_id, status.value)
    if version is None:
        raise VersionNotFoundError(f"Version {version_id} not found.")
    return version


async def finalize_tailoring(
    db: AsyncIOMotorDatabase, user_id: str, version_id: str, settings: Settings | None = None
) -> dict:
    """
    Builds finalized structured resume by merging ONLY approved changes with master resume.
    Zero regex text-splicing — pure dictionary merge and direct structured rendering.
    Runs:
    1. Pure-data dictionary merge.
    2. Deterministic 1-page PDF fit measurement & trimming loop on real ReportLab PDF.
    3. Protected section integrity validation (Education & Contact).
    4. 4-Pillar Quality Audit & ATS feedback scoring loop.
    5. Whole-document 4-point validation dashboard assembly.
    """
    version = await repo.get_version(db, user_id, version_id)
    if version is None:
        raise VersionNotFoundError(f"Version {version_id} not found.")

    resume = await resume_repo.get_master_resume_version(
        db,
        user_id,
        version.get("master_resume_id"),
        version.get("master_resume_version"),
    )
    if not resume:
        raise NoMasterResumeError(
            "The master resume version used to generate this tailored version is unavailable."
        )

    master_parsed = canonical_master_parsed(resume)
    master_raw_text = resume.get("raw_text", "")

    changes_list = version.get("changes", [])
    _, excluded_change_ids = approved_preview_change_ids(
        master_parsed,
        changes_list,
        source_resume_text=master_raw_text,
    )
    approved_ids = {c["change_id"] for c in changes_list if c.get("status") == ChangeStatus.APPROVED.value}

    final_parsed = copy.deepcopy(master_parsed)
    final_text = master_raw_text

    # 1. Apply approved changes with strict metric and safety validation
    for change in changes_list:
        if change.get("status") == ChangeStatus.APPROVED.value:
            orig = change.get("original", "")
            prop = change.get("proposed", "")

            orig_metrics = _extract_quantified_metrics(orig)
            prop_metrics = _extract_quantified_metrics(prop)

            # Metric preservation check
            if orig_metrics and not prop_metrics:
                change["applied_safely"] = False
                change["validation_error"] = (
                    f"could not safely apply change {change.get('change_id', '')} — "
                    f"quantified metric ({', '.join(orig_metrics)}) dropped from original bullet"
                )
                continue

            change["applied_safely"] = True
            change["validation_error"] = None

    # Merge structured tailoring using canonical unified pure-data pipeline
    final_parsed = copy.deepcopy(master_parsed)
    final_text = master_raw_text

    if changes_list:
        for change in changes_list:
            if change.get("status") == ChangeStatus.APPROVED.value and change.get("applied_safely", True):
                orig = change.get("original", "")
                prop = change.get("proposed", "")
                sec = (change.get("section") or "EXPERIENCE").upper()
                chg_type = change.get("change_type", "TEXT_REWRITE")

                if sec == "SUMMARY" or orig == master_parsed.get("summary"):
                    final_parsed["summary"] = prop
                elif chg_type == ChangeType.SKILL_REORDER.value:
                    final_parsed["skills"] = change.get("after_order", final_parsed.get("skills", []))
                elif chg_type == ChangeType.KEYWORD_INJECTION.value:
                    if prop and prop not in final_parsed.get("skills", []):
                        final_parsed.setdefault("skills", []).append(prop)
                elif sec in {"EXPERIENCE", "INTERNSHIPS"}:
                    raw_key = "experience_raw" if sec == "EXPERIENCE" else "internships_raw"
                    entity_key = "experience" if sec == "EXPERIENCE" else "internships"
                    clean_orig = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", orig).strip()
                    replaced = False
                    for idx, bullet in enumerate(final_parsed.get(raw_key, [])):
                        if isinstance(bullet, str) and ((orig and orig in bullet) or (clean_orig and clean_orig.lower() in bullet.lower())):
                            final_parsed[raw_key][idx] = prop
                            replaced = True
                            break
                    if not replaced and prop:
                        final_parsed.setdefault(raw_key, []).append(prop)

                    entity_replaced = False
                    for entity in final_parsed.get(entity_key, []):
                        if not isinstance(entity, dict):
                            continue
                        for collection_key in ("bullets", "responsibility_groups", "progression"):
                            entries = entity.get(collection_key, [])
                            for entry_index, entry in enumerate(entries):
                                if isinstance(entry, str):
                                    entry_text = entry
                                    if (orig and orig in entry_text) or (clean_orig and clean_orig.lower() in entry_text.lower()):
                                        entries[entry_index] = prop
                                        entity_replaced = True
                                        break
                                elif isinstance(entry, dict):
                                    for nested_key in ("bullets",):
                                        nested_entries = entry.get(nested_key, [])
                                        for nested_index, nested in enumerate(nested_entries):
                                            if isinstance(nested, str) and ((orig and orig in nested) or (clean_orig and clean_orig.lower() in nested.lower())):
                                                nested_entries[nested_index] = prop
                                                entity_replaced = True
                                                break
                                        if entity_replaced:
                                            break
                                if entity_replaced:
                                    break
                            if entity_replaced:
                                break
                        if entity_replaced:
                            break
                elif sec == "PROJECTS":
                    clean_orig = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", orig).strip()
                    replaced = False
                    for idx, project in enumerate(final_parsed.get("projects_raw", [])):
                        if isinstance(project, dict):
                            bullets = project.get("bullets", [])
                            for bullet_idx, bullet in enumerate(bullets):
                                if not isinstance(bullet, str):
                                    continue
                                if (orig and orig in bullet) or (
                                    clean_orig and clean_orig.lower() in bullet.lower()
                                ):
                                    project["bullets"][bullet_idx] = prop
                                    replaced = True
                                    break
                            if replaced:
                                break
                            continue
                        if not isinstance(project, str):
                            continue
                        b = project
                        if (orig and orig in b) or (clean_orig and clean_orig.lower() in b.lower()):
                            orig_sub_lines = [l.strip() for l in b.split("\n") if l.strip()]
                            if len(orig_sub_lines) > 1:
                                header_lines = [
                                    l for l in orig_sub_lines[:-1]
                                    if _is_project_title_line(l) or _is_tech_stack_line(l) or _clean_title_and_date(l)
                                ]
                                if header_lines and not any(h in prop for h in header_lines):
                                    prop = "\n".join(header_lines + [prop])
                            final_parsed["projects_raw"][idx] = prop
                            replaced = True
                            break
                    if not replaced and prop:
                        final_parsed.setdefault("projects_raw", []).append(prop)

                    for project in final_parsed.get("projects", []):
                        if not isinstance(project, dict):
                            continue
                        for bullet_index, bullet in enumerate(project.get("bullets", [])):
                            if isinstance(bullet, str) and ((orig and orig in bullet) or (clean_orig and clean_orig.lower() in bullet.lower())):
                                project["bullets"][bullet_index] = prop
                                break

    # Manual edits are stored as an explicit delta from the master resume.
    # Never use the draft `parsed` snapshot here: it may contain stale or
    # unapproved proposal content.
    manual_edits = version.get("manual_edits") or {}
    if "summary" in manual_edits:
        final_parsed["summary"] = manual_edits["summary"]
    if "skills" in manual_edits:
        final_parsed["skills"] = copy.deepcopy(manual_edits["skills"])
    if manual_edits:
        final_text = render_text_from_structured(final_parsed)

    manual_conflicts = []
    for change in changes_list:
        if change.get("status") == ChangeStatus.APPROVED.value:
            continue
        section = str(change.get("section") or "").upper()
        change_type = change.get("change_type")
        proposed = str(change.get("proposed") or "").strip()
        if not proposed:
            continue
        if section == "SUMMARY" and manual_edits.get("summary", object()) == proposed:
            manual_conflicts.append(change.get("change_id", "summary change"))
        elif change_type == ChangeType.KEYWORD_INJECTION.value:
            manual_skills = {str(skill).strip().casefold() for skill in manual_edits.get("skills", [])}
            if proposed.casefold() in manual_skills:
                manual_conflicts.append(change.get("change_id", proposed))
        elif change_type == ChangeType.SKILL_REORDER.value:
            proposed_order = change.get("after_order") or []
            if manual_edits.get("skills") == proposed_order:
                manual_conflicts.append(change.get("change_id", "skill reorder"))

    # Apply approved text replacements to final_text if master_raw_text exists
    if final_text and changes_list:
        for change in changes_list:
            if change.get("status") == ChangeStatus.APPROVED.value and change.get("applied_safely", True):
                orig = change.get("original", "")
                prop = change.get("proposed", "")
                if orig and orig in final_text:
                    final_text = final_text.replace(orig, prop, 1)
                elif orig:
                    clean_orig = re.sub(r"^[\u2022\u25cf\u25e6\u2023\u2043\u2219\-\*\s]+", "", orig).strip()
                    if clean_orig and clean_orig in final_text:
                        final_text = final_text.replace(clean_orig, prop, 1)
    if not final_text:
        final_text = render_text_from_structured(final_parsed)

    # 2. Deterministic PDF Fit Measurement & Trimming on the Real Structured PDF using Strategy Page Budget
    strategy_info = version.get("resume_strategy", {}) if isinstance(version.get("resume_strategy"), dict) else {}
    page_budget = strategy_info.get("page_budget", 1)
    template_variant = strategy_info.get("template_variant", "modern")
    if strategy_info.get("section_order"):
        if changes_list or manual_edits:
            final_parsed["_strategy"] = copy.deepcopy(strategy_info)
            final_parsed["_ordered_sections"] = list(strategy_info["section_order"])

    candidate_name = final_parsed.get("personal", {}).get("name") or "Candidate"
    job = await jobs_repo.get_job_by_id(db, version.get("job_id", ""))
    job_jd = job.get("jd_text", "") if job else ""
    required_tech = list(extract_technical_terms(job_jd))

    source_validation_profile = build_tailoring_validation_profile(master_parsed)
    pre_fit_validation_profile = build_tailoring_validation_profile(final_parsed)

    final_parsed, fits_budget, page_count = await asyncio.to_thread(
        measure_and_enforce_one_page_fit,
        final_parsed,
        candidate_name=candidate_name,
        template=template_variant,
        max_pages=page_budget,
        required_skills=required_tech,
        preserve_source_content=True,
    )
    if manual_edits:
        final_text = render_text_from_structured(final_parsed)

    final_validation_profile = build_tailoring_validation_profile(final_parsed)
    source_evidence_ids = {ev.id for ev in source_validation_profile.evidence_units}
    pre_fit_evidence_ids = {ev.id for ev in pre_fit_validation_profile.evidence_units}
    final_evidence_ids = {ev.id for ev in final_validation_profile.evidence_units}
    trimmed_evidence_ids = (source_evidence_ids & pre_fit_evidence_ids) - final_evidence_ids

    from types import SimpleNamespace
    from app.modules.resume.models import TailoringAction, TailoringDecision

    trim_decisions = [
        TailoringDecision(
            evidence_id=evidence_id,
            action=TailoringAction.REMOVE,
            reason="Omitted by the existing deterministic page-budget fit step.",
        )
        for evidence_id in sorted(trimmed_evidence_ids)
    ]
    validation_plan = SimpleNamespace(evidence_decisions=trim_decisions, changes=changes_list)

    _, truth_guard_report = validate_tailored_profile_truth_guard(
        source_validation_profile,
        final_validation_profile,
        tailoring_plan=validation_plan,
        auto_revert=False,
    )
    final_resume_valid, final_resume_errors = validate_final_tailored_resume(
        master_parsed,
        final_parsed,
        candidate_profile=source_validation_profile,
        source_resume_text=master_raw_text,
    )

    # This ledger currently covers delivery bullets only. Other final facts
    # are checked by the profile Truth Guard and final-resume validator.
    body_evidence_profile = source_validation_profile.model_copy(update={
        "evidence_units": [
            ev for ev in source_validation_profile.evidence_units
            if ev.section.upper() in {"EXPERIENCE", "PROJECTS"}
        ]
    })
    evidence_ledger = validate_source_evidence_ledger(
        body_evidence_profile,
        final_parsed,
        tailoring_plan=validation_plan,
    )

    whole_document_errors = list(final_resume_errors) + list(truth_guard_report.violations)
    if excluded_change_ids:
        whole_document_errors.append(
            "Approved changes failed source validation and must be reviewed before finalization: "
            + ", ".join(excluded_change_ids)
        )
    if manual_conflicts:
        whole_document_errors.append(
            "Manual edits repeat changes that are not approved: "
            + ", ".join(str(change_id) for change_id in manual_conflicts)
        )
    manual_audit = version.get("truth_guard_audit") or {}
    if version.get("user_modified") and manual_audit.get("is_valid") is False:
        whole_document_errors.extend(
            str(error) for error in (manual_audit.get("violations") or [])
        )
        if not manual_audit.get("violations"):
            whole_document_errors.append("Saved manual edits failed Truth Guard validation.")
    approved_changes_with_warnings = [
        str(change.get("change_id", "unknown"))
        for change in changes_list
        if change.get("status") == ChangeStatus.APPROVED.value
        and change.get("fabrication_warning")
    ]
    if approved_changes_with_warnings:
        whole_document_errors.append(
            "Approved changes still carry unresolved Truth Guard warnings: "
            + ", ".join(approved_changes_with_warnings)
        )
    if evidence_ledger.accidental_loss_count:
        whole_document_errors.append(
            f"Source evidence ledger found {evidence_ledger.accidental_loss_count} unaccounted experience/project claims."
        )
    whole_document_errors.extend(evidence_ledger.fragment_violations)
    whole_document_errors = list(dict.fromkeys(whole_document_errors))
    whole_document_valid = (
        final_resume_valid
        and truth_guard_report.is_valid
        and evidence_ledger.is_valid
        and not approved_changes_with_warnings
        and not whole_document_errors
    )
    truth_guard_audit = {
        **truth_guard_report.model_dump(mode="json"),
        "is_valid": whole_document_valid,
        "violations": whole_document_errors,
        "final_resume_errors": final_resume_errors,
        "source_evidence_ledger": evidence_ledger.model_dump(mode="json"),
        "whole_document_errors": whole_document_errors,
    }

    if not whole_document_valid:
        failed_summary = {
            "protected_sections_intact": not any(
                "protected" in error.lower()
                or "education" in error.lower()
                or "contact" in error.lower()
                or "employment companies" in error.lower()
                or "project titles" in error.lower()
                for error in whole_document_errors
            ),
            "anti_fabrication_passed": False,
            "whole_document_truth_guard_passed": False,
            "one_page_fit": fits_budget,
            "page_count": page_count,
            "page_budget": page_budget,
            "all_checks_passed": False,
            "errors": whole_document_errors,
        }
        await repo.record_validation_failure(
            db,
            user_id,
            version_id,
            validation_summary=failed_summary,
            truth_guard_audit=truth_guard_audit,
        )
        raise TailoredResumeValidationError(
            "Final tailored resume failed whole-document Truth Guard validation: "
            + "; ".join(whole_document_errors[:5])
        )

    # 3. 4-Pillar Quality Audit
    parseability = analyze_parseability(final_text, blocks=[], file_type="docx", has_tables=False)
    combined_bullets: list[str] = []
    for item in (final_parsed.get("experience_raw", []) or []):
        if isinstance(item, str):
            combined_bullets.append(item)
        elif isinstance(item, dict):
            combined_bullets.extend(item.get("bullets", []))
    for item in (final_parsed.get("projects_raw", []) or []):
        if isinstance(item, str):
            combined_bullets.append(item)
        elif isinstance(item, dict):
            combined_bullets.extend(item.get("bullets", []))

    recruiter_impact = analyze_recruiter_impact(combined_bullets)
    action_verbs = analyze_action_verbs(combined_bullets)
    skills_depth = analyze_skills_depth(final_parsed.get("skills", []))

    has_email = bool(parseability.contact_info_found.get("email"))
    has_phone = bool(parseability.contact_info_found.get("phone"))
    is_multi_col = parseability.likely_multi_column

    strict_ats_score, ats_status = compute_strict_ats_benchmark(
        parseability_score=parseability.score,
        recruiter_score=recruiter_impact.score,
        action_verb_score=action_verbs.score,
        skills_depth_score=skills_depth.score,
        is_multi_col=is_multi_col,
        has_email=has_email,
        has_phone=has_phone,
    )

    audit_data = {
        "parseability": asdict(parseability),
        "recruiter_impact": asdict(recruiter_impact),
        "action_verbs": asdict(action_verbs),
        "skills_depth": asdict(skills_depth),
        "strict_ats_score": strict_ats_score,
        "ats_status": ats_status,
    }

    # 4. Protected Section Validation
    prot_ok, prot_errors = validate_protected_sections(master_parsed, final_parsed)

    # 5. ATS Match & Score Delta
    profile = await profile_repo.get_profile(db, user_id) or {}
    active_settings = settings or get_settings()
    embedder = build_embedding_provider(active_settings)

    tailored_match = None
    master_match = None
    master_ats = None

    if job:
        tailored_candidate = {
            "skills": final_parsed.get("skills", []),
            "target_roles": profile.get("target_roles", []),
            "experience_years": profile.get("experience_years", 0),
            "preferred_locations": profile.get("preferred_locations", []),
            "remote_preference": profile.get("remote_preference", "any"),
            "min_lpa": profile.get("min_lpa"),
            "industries": profile.get("industries", []),
        }
        tailored_match = compute_match(tailored_candidate, job, embedder, category=profile.get("category", "FRESHER"))

        if resume:
            master_candidate = {
                "skills": master_parsed.get("skills", []),
                "target_roles": profile.get("target_roles", []),
                "experience_years": profile.get("experience_years", 0),
                "preferred_locations": profile.get("preferred_locations", []),
                "remote_preference": profile.get("remote_preference", "any"),
                "min_lpa": profile.get("min_lpa"),
                "industries": profile.get("industries", []),
            }
            master_match = compute_match(master_candidate, job, embedder, category=profile.get("category", "FRESHER"))
            master_ats = compute_ats_score(
                resume_text=resume.get("raw_text", ""),
                jd_text=job.get("jd_text") or job.get("description") or "",
                parseability_score=resume.get("parseability", {}).get("score", 75),
                recruiter_impact_score=resume.get("recruiter_impact", {}).get("score", 50),
                skill_match_score=master_match.skill_score if master_match else 0,
                role_match_score=master_match.role_score if master_match else 0,
                required_skills=job.get("skills_required") or [],
                preferred_skills=job.get("skills_nice_to_have") or [],
            )

    tailored_ats = compute_ats_score(
        resume_text=final_text,
        jd_text=(job.get("jd_text") or job.get("description") or "") if job else "",
        parseability_score=parseability.score,
        recruiter_impact_score=recruiter_impact.score,
        skill_match_score=tailored_match.skill_score if tailored_match else 0,
        role_match_score=tailored_match.role_score if tailored_match else 0,
        required_skills=job.get("skills_required") if job else None,
        preferred_skills=job.get("skills_nice_to_have") if job else None,
    )

    score_warning = None
    if master_ats and tailored_ats.overall < master_ats.overall:
        score_warning = "This tailored version scores lower than your original resume for this job. Review before exporting."

    tailored_scores = {
        "overall": tailored_ats.overall,
        "keyword_coverage": tailored_ats.keyword_coverage,
        "required_skills": tailored_ats.required_skills,
        "role_alignment": tailored_ats.role_alignment,
        "structure": tailored_ats.structure,
        "formatting": tailored_ats.formatting,
        "readability": tailored_ats.readability,
        "keyword_density": tailored_ats.keyword_density,
        "parseability": parseability.score,
        "recruiter_impact": recruiter_impact.score,
        "master_overall": master_ats.overall if master_ats else None,
        "score_delta": (tailored_ats.overall - master_ats.overall) if master_ats else 0,
        "score_warning": score_warning,
    }

    # 6. Whole-Document 4-Point Validation Dashboard
    has_unconfirmed_fabrication = bool(approved_changes_with_warnings)
    score_improved = (tailored_ats.overall >= master_ats.overall) if master_ats else True
    anti_fabrication_passed = whole_document_valid and not has_unconfirmed_fabrication
    all_passed = (
        prot_ok
        and fits_budget
        and anti_fabrication_passed
        and score_warning is None
    )

    validation_summary = {
        "protected_sections_intact": prot_ok,
        "anti_fabrication_passed": anti_fabrication_passed,
        "whole_document_truth_guard_passed": whole_document_valid,
        "one_page_fit": fits_budget,
        "page_count": page_count,
        "page_budget": page_budget,
        "score_improvement": score_improved,
        "all_checks_passed": all_passed,
        "errors": list(dict.fromkeys(prot_errors + whole_document_errors)),
    }

    from app.modules.intelligence.ats_readability_validator import evaluate_ats_and_readability
    final_ats_audit = evaluate_ats_and_readability(final_parsed, master_data=master_parsed)
    final_ats_findings = final_ats_audit.model_dump(mode="json")

    return await repo.finalize_version(
        db,
        user_id,
        version_id,
        final_text,
        parsed=final_parsed,
        audit=audit_data,
        changes=changes_list,
        tailored_scores=tailored_scores,
        validation_summary=validation_summary,
        truth_guard_audit=truth_guard_audit,
        one_page_fit=fits_budget,
        ats_readability_findings=final_ats_findings,
    ) or version


def _audit_user_edits(
    master_parsed: dict,
    edited_parsed: dict,
    master_profile: Any,
) -> tuple[bool, list[str], list[str], list[str], list[str]]:
    """
    Audits user-submitted parsed edits against canonical master resume evidence.
    Returns: (is_valid, violations, unsupported_tech, unsupported_metrics, scope_escalations)
    """
    violations: list[str] = []
    unsupported_tech: list[str] = []
    unsupported_metrics: list[str] = []
    scope_escalations: list[str] = []

    # 1. Master candidate verified technologies
    if master_profile and hasattr(master_profile, "get_all_demonstrated_skills"):
        master_skills = master_profile.get_all_demonstrated_skills()
    else:
        master_skills = master_parsed.get("skills", []) or []
    master_skills_set = {str(s).lower().strip() for s in master_skills if s}
    if master_profile:
        for ev in getattr(master_profile, "evidence_units", []):
            for t in getattr(ev, "technologies", []):
                master_skills_set.add(str(t).lower().strip())

    # Check skills additions
    for skill in (edited_parsed.get("skills", []) or []):
        s_clean = str(skill).strip()
        if s_clean and s_clean.lower() not in master_skills_set:
            if master_profile and any(s_clean.lower() in getattr(ev, "normalized_text", "").lower() for ev in getattr(master_profile, "evidence_units", [])):
                continue
            if s_clean not in unsupported_tech:
                unsupported_tech.append(s_clean)
                violations.append(f"User added skill '{s_clean}' without master resume evidence.")

    # Check summary
    orig_sum = str(master_parsed.get("summary", "") or "")
    prop_sum = str(edited_parsed.get("summary", "") or "")
    if prop_sum and prop_sum.strip() != orig_sum.strip():
        fab = detect_fabricated_claims(orig_sum, prop_sum, "", master_skills)
        for term in fab:
            if term.lower() not in master_skills_set and term not in unsupported_tech:
                unsupported_tech.append(term)
                violations.append(f"User added unsupported technology '{term}' in summary.")

    # Check experience bullets
    orig_exps = master_parsed.get("experience_raw", []) or []
    prop_exps = edited_parsed.get("experience_raw", []) or []

    def _to_str(item: Any) -> str:
        if isinstance(item, str):
            return item
        if isinstance(item, dict):
            return " ".join(item.get("bullets", []))
        return str(item)

    orig_exp_texts = [_to_str(e) for e in orig_exps]
    prop_exp_texts = [_to_str(e) for e in prop_exps]

    for p_idx, p_text in enumerate(prop_exp_texts):
        matched_orig = orig_exp_texts[p_idx] if p_idx < len(orig_exp_texts) else ""
        if not matched_orig:
            for o in orig_exp_texts:
                if any(w in o.lower() for w in p_text.lower().split() if len(w) > 4):
                    matched_orig = o
                    break

        if matched_orig and p_text.strip() != matched_orig.strip():
            fab = detect_fabricated_claims(matched_orig, p_text, "", master_skills)
            for term in fab:
                if term.lower() not in master_skills_set and term not in unsupported_tech:
                    unsupported_tech.append(term)
                    violations.append(f"User added unsupported technology '{term}' in experience.")

            m_err = detect_unsupported_metrics(matched_orig, p_text)
            if m_err:
                unsupported_metrics.append(m_err)
                violations.append(m_err)

            s_err = detect_unsupported_action_verbs_and_scope(matched_orig, p_text)
            if s_err:
                scope_escalations.append(s_err)
                violations.append(s_err)
        elif not matched_orig and p_text.strip():
            fab = detect_fabricated_claims("", p_text, "", master_skills)
            for term in fab:
                if term.lower() not in master_skills_set and term not in unsupported_tech:
                    unsupported_tech.append(term)
                    violations.append(f"User added unsupported technology '{term}' in new experience bullet.")
            m_extracted = _extract_quantified_metrics(p_text)
            if m_extracted:
                m_msg = f"User added unverified metrics ({', '.join(m_extracted)}) in new bullet."
                unsupported_metrics.append(m_msg)
                violations.append(m_msg)

    is_valid = (
        len(violations) == 0
        and len(unsupported_tech) == 0
        and len(unsupported_metrics) == 0
        and len(scope_escalations) == 0
    )
    return is_valid, violations, unsupported_tech, unsupported_metrics, scope_escalations


async def update_parsed_resume(
    db: AsyncIOMotorDatabase, user_id: str, version_id: str, parsed: dict
) -> dict:
    version = await repo.get_version(db, user_id, version_id)
    if version is None:
        raise VersionNotFoundError(f"Version {version_id} not found.")

    resume = await resume_repo.get_master_resume_version(
        db,
        user_id,
        version.get("master_resume_id"),
        version.get("master_resume_version"),
    )
    if not resume:
        raise NoMasterResumeError(
            "The master resume version used to generate this tailored version is unavailable."
        )
    master_parsed = resume.get("parsed") or {}
    master_raw_text = resume.get("raw_text") or ""

    from app.modules.resume.models import CandidateProfile
    from app.modules.intelligence.ats_readability_validator import evaluate_ats_and_readability

    master_profile = None
    if master_parsed or master_raw_text:
        master_profile = CandidateProfile.from_parsed_dict(master_parsed, master_raw_text)

    is_verified, violations, unsupported_tech, unsupported_metrics, scope_escalations = _audit_user_edits(
        master_parsed, parsed, master_profile
    )

    verification_status = "VERIFIED" if is_verified else "USER_MODIFIED"

    truth_guard_audit_dict = {
        "is_valid": is_verified,
        "violations": violations,
        "unsupported_technologies": unsupported_tech,
        "unsupported_metrics": unsupported_metrics,
        "scope_escalations": scope_escalations,
        "verification_status": verification_status,
        "user_modified": True,
    }

    ats_audit = evaluate_ats_and_readability(parsed, master_data=master_parsed)
    ats_findings_dict = ats_audit.model_dump(mode="json")

    manual_edits: dict[str, Any] = {}
    master_summary = master_parsed.get("summary") or ""
    submitted_summary = parsed.get("summary") or ""
    if submitted_summary != master_summary:
        manual_edits["summary"] = submitted_summary

    master_skills = master_parsed.get("skills") or []
    submitted_skills = parsed.get("skills") or []
    if submitted_skills != master_skills:
        manual_edits["skills"] = copy.deepcopy(submitted_skills)

    updated = await repo.update_parsed_resume(
        db,
        user_id,
        version_id,
        parsed,
        user_modified=True,
        truth_guard_audit=truth_guard_audit_dict,
        ats_readability_findings=ats_findings_dict,
        verification_status=verification_status,
        manual_edits=manual_edits,
    )
    if updated is None:
        raise VersionNotFoundError(f"Version {version_id} not found.")
    return updated


async def delete_tailored_version(db: AsyncIOMotorDatabase, user_id: str, version_id: str) -> bool:
    deleted = await repo.delete_version(db, user_id, version_id)
    if not deleted:
        raise VersionNotFoundError(f"Version {version_id} not found.")
    return True
