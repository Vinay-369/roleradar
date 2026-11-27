from fastapi import APIRouter, Depends, HTTPException, Query, Response, status as http_status
import logging
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import Settings, get_settings
from app.db.mongo import get_db
from app.modules.auth.dependencies import get_current_user
from app.modules.jobs import services as jobs_services
from app.modules.matching import services as matching_services
from app.modules.matching.schemas import JobMatchLookupOut, JobMatchOut
from app.modules.profile import repositories as profile_repo
from app.modules.resume import repositories as resume_repo

router = APIRouter()
logger = logging.getLogger("roleradar.matching")


@router.get("/job/{job_id}", response_model=JobMatchLookupOut)
async def match_single_job(
    job_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    """Compute or retrieve the signed-in user's match for one opportunity."""
    user_id = str(current_user["_id"])
    job = await jobs_services.get_job(db, job_id, user_id=user_id)
    if job is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Job not found")

    resume = await resume_repo.get_active_master_resume(db, user_id)
    if resume is None:
        return JobMatchLookupOut(
            status="RESUME_REQUIRED",
            message="Upload a readable master resume to calculate technical alignment and compatibility.",
        )

    raw_text = str(resume.get("raw_text") or "")
    parsed = resume.get("parsed")
    if not raw_text.strip() and not (isinstance(parsed, dict) and any(parsed.values())):
        return JobMatchLookupOut(
            status="RESUME_UNREADABLE",
            resume_version=resume.get("version"),
            message="The active master resume has no readable text or parsed evidence. Re-upload a readable PDF or DOCX.",
        )

    try:
        requirements = await jobs_services.get_canonical_job_requirements(db, job)
        if requirements:
            job["structured_requirements"] = requirements.model_dump(mode="json")
            extracted_skills = list(dict.fromkeys(requirements.must_have_skills or requirements.required_skills))
            job["skills_required"] = extracted_skills if extracted_skills else list(job.get("skills_required") or [])
            job["skills_nice_to_have"] = list(dict.fromkeys(requirements.preferred_skills))

        profile = await profile_repo.get_profile(db, user_id) or {
            "target_roles": [],
            "experience_years": 0,
            "preferred_locations": [],
            "remote_preference": "any",
            "min_lpa": None,
            "min_stipend": None,
            "category": "FRESHER",
        }
        matches = await matching_services.get_or_compute_matches(
            db, user_id, resume, profile, [job], settings
        )
    except Exception as exc:
        import logging

        logging.getLogger("roleradar.matching").exception(
            "Single-job match computation failed (%s)", type(exc).__name__
        )
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Matching is temporarily unavailable. Opportunity details are still available; please retry.",
        ) from exc

    if not matches:
        return JobMatchLookupOut(
            status="UNAVAILABLE",
            resume_version=resume.get("version"),
            message="A match could not be calculated from the active resume. Check the resume parse results and retry.",
        )
    return JobMatchLookupOut(
        status="READY",
        match=JobMatchOut(**matches[0]),
        resume_version=resume.get("version"),
    )


def _sort_matches_by_score(matches: list[dict]) -> list[dict]:
    return sorted(
        matches,
        key=lambda match: (
            -float(match.get("overall_score") or 0),
            int(match.get("posted_days_ago") or 0),
            str(match.get("job_id") or ""),
        ),
    )


@router.get("/recommended", response_model=list[JobMatchOut])
async def recommended_matches(
    job_type: str | None = None,
    live_only: bool = False,
    opportunity_type: str | None = None,
    experience_tier: str | None = None,
    location_preset: str | None = None,
    workplace_type: str | None = None,
    region: str | None = None,
    role: str | None = None,
    domain: str | None = None,
    stage: str | None = None,
    search: str | None = None,
    sort_by: str | None = None,
    max_posted_days: int | None = None,
    page: int = 1,
    page_size: int = 50,
    response: Response = Response(),
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    user_id = str(current_user["_id"])
    profile = await profile_repo.get_profile(db, user_id)
    resume = await resume_repo.get_active_master_resume(db, user_id)

    raw_page = page.default if hasattr(page, "default") else page
    raw_page_size = page_size.default if hasattr(page_size, "default") else page_size
    safe_page = max(1, int(raw_page or 1))
    safe_page_size = min(max(1, int(raw_page_size or 50)), 100)
    skip = (safe_page - 1) * safe_page_size

    # Opportunity discovery queries persisted MongoDB opportunities directly without
    # blocking on external ATS synchronizations (decoupled in Phase 16C).
    search_filters: dict = {
        "skip": skip,
        "limit": safe_page_size,
        "active_discovery_only": True,
        "direct_apply_only": True,
    }
    if job_type:
        search_filters["job_type"] = job_type
    if live_only:
        search_filters["source"] = "live"
    if opportunity_type:
        search_filters["opportunity_type"] = opportunity_type
    if experience_tier:
        search_filters["experience_tier"] = experience_tier
    if location_preset:
        search_filters["location_preset"] = location_preset
    if workplace_type:
        search_filters["workplace_type"] = workplace_type
    if role:
        search_filters["role"] = role
    if domain:
        search_filters["domain"] = domain
    if stage:
        search_filters["stage"] = stage
    if search:
        search_filters["search"] = search
    if sort_by:
        search_filters["sort_by"] = sort_by
    if max_posted_days:
        search_filters["max_posted_days"] = max_posted_days
    if region:
        search_filters["region"] = region

    total_count = await jobs_services.count_jobs(db, search_filters, user_id=user_id)
    if response is not None:
        response.headers["X-Total-Count"] = str(total_count)
        response.headers["Access-Control-Expose-Headers"] = "X-Total-Count"

    sort_by_match = sort_by == "match" and resume is not None
    if sort_by_match:
        search_filters["skip"] = 0
        search_filters["limit"] = max(total_count, 1)

    jobs = await jobs_services.search_jobs(db, search_filters, user_id=user_id)
    from app.modules.jobs.verification import is_opportunity_expired
    jobs = [j for j in jobs if not is_opportunity_expired(j)]
    if live_only:
        jobs = [j for j in jobs if j.get("source") == "live" or (j.get("apply_url") and "example.com" not in j.get("apply_url", ""))]

    # Attach compensation metadata so salary/stipend fields are populated for
    # seed data that stores numeric values without currency/unit/period context.
    from app.modules.jobs.routes import _attach_compensation_meta
    for _j in jobs:
        _attach_compensation_meta(_j)

    from app.modules.jobs.location_normalization import is_india_opportunity

    if isinstance(region, str) and region.lower() in ("india", "in"):
        jobs = [j for j in jobs if (j.get("country") == "India" or is_india_opportunity(j.get("location")))]

    # If candidate has an active master resume, compute personalized matching
    if resume is not None:
        effective_profile = profile or {
            "target_roles": [],
            "experience_years": 0,
            "preferred_locations": [],
            "remote_preference": "any",
            "min_lpa": None,
            "min_stipend": None,
            "category": "FRESHER",
        }
        matches = await matching_services.get_or_compute_matches(db, user_id, resume, effective_profile, jobs, settings)
        jobs_by_id = {str(job.get("id")): job for job in jobs}
        for match in matches:
            source_job = jobs_by_id.get(str(match.get("job_id")))
            if source_job:
                match.setdefault("first_seen_at", source_job.get("first_seen_at"))
                match.setdefault("last_seen_at", source_job.get("last_seen_at"))
        if sort_by_match:
            matches = _sort_matches_by_score(matches)[skip:skip + safe_page_size]
        else:
            job_order = {str(job["id"]): index for index, job in enumerate(jobs)}
            matches.sort(key=lambda match: job_order.get(str(match.get("job_id")), len(job_order)))
        return [JobMatchOut(**m) for m in matches]

    # Pre-Resume Discovery Mode:
    # Return canonical live/curated opportunities without fabricating match scores
    from app.modules.jobs.classification import classify_opportunity
    from app.modules.jobs.location_normalization import normalize_india_location, detect_workplace_type, extract_country_from_location

    results = []
    for j in jobs:
        created_val = j.get("created_at") or j.get("created")
        created_str = created_val.isoformat() if hasattr(created_val, "isoformat") else (str(created_val) if created_val else None)

        classification = classify_opportunity(
            j.get("title", ""),
            j.get("description", ""),
            j.get("experience_min"),
            j.get("experience_max"),
            j.get("job_type", "full_time"),
        )
        wp_mode = detect_workplace_type(j.get("location"), j.get("description", ""), j.get("is_remote", False))
        norm_loc = normalize_india_location(j.get("location"))

        stipend_val = j.get("stipend") or j.get("stipend_min")
        stipend_curr = j.get("stipend_currency")
        stipend_per = j.get("stipend_period")

        intrinsic_eligibility = {
            "status": "ELIGIBLE" if (classification.fresher_eligible or classification.student_eligible) else "UNKNOWN",
            "reasons": ["Student / Fresher friendly opening"] if (classification.fresher_eligible or classification.student_eligible) else ["Upload resume to evaluate detailed eligibility"],
            "checks": {
                "experience": "PASS" if classification.fresher_eligible else "UNKNOWN",
                "education": "UNKNOWN",
                "location": "UNKNOWN",
                "opportunity_type": "PASS",
            },
            "realistic_fit": "UNKNOWN",
            "fit_explanation": "Upload your resume to see your personalized eligibility and match score.",
        }

        results.append(JobMatchOut(
            job_id=j["id"],
            job_title=j["title"],
            company=j["company"],
            source_id=j.get("source_id") or j.get("source_job_id"),
            internal_source=j.get("internal_source") or j.get("source"),
            overall_score=None,
            skill_score=None,
            role_score=None,
            experience_score=None,
            location_score=None,
            salary_score=None,
            industry_score=None,
            matched_skills=[],
            partial_skills=[],
            missing_skills=[],
            skills_required=j.get("skills_required", []),
            apply_readiness=None,
            job_type=j.get("job_type", "full_time"),
            source=j.get("source", "curated"),
            apply_url=j.get("apply_url", ""),
            location=j.get("location"),
            is_remote=j.get("is_remote", False),
            salary_min=j.get("salary_min"),
            salary_max=j.get("salary_max"),
            experience_min=j.get("experience_min"),
            experience_max=j.get("experience_max"),
            experience_text=j.get("experience_text"),
            stipend_min=j.get("stipend_min"),
            stipend_max=j.get("stipend_max"),
            stipend=stipend_val,
            stipend_currency=stipend_curr,
            stipend_period=stipend_per,
            stipend_unit=j.get("stipend_unit"),
            salary_disclosed=j.get("salary_disclosed", False),
            salary_currency=j.get("salary_currency"),
            salary_period=j.get("salary_period"),
            salary_unit=j.get("salary_unit"),
            registration_closing_date=j.get("registration_closing_date") or j.get("application_deadline") or j.get("end_date"),
            application_deadline=j.get("registration_closing_date") or j.get("application_deadline") or j.get("end_date"),
            end_date=j.get("registration_closing_date") or j.get("application_deadline") or j.get("end_date"),
            posted_days_ago=j.get("posted_days_ago"),
            created_at=created_str,
            has_match=False,
            source_job_id=j.get("source_job_id"),
            source_url=j.get("source_url"),
            verification_status=j.get("verification_status", "VERIFIED_ACTIVE"),
            verified_at=j.get("verified_at"),
            last_verified_at=j.get("last_verified_at") or j.get("verified_at"),
            verification_reason=j.get("verification_reason"),
            verification_method=j.get("verification_method"),
            url_type=j.get("url_type", "UNVERIFIED"),
            is_direct_apply=j.get("is_direct_apply", j.get("url_type") == "DIRECT_REQUISITION"),
            posted_at=j.get("posted_at"),
            first_seen_at=j.get("first_seen_at"),
            last_seen_at=j.get("last_seen_at"),
            country=j.get("country") or extract_country_from_location(j.get("location")),
            opportunity_type=classification.opportunity_type.value,
            candidate_suitability=classification.suitability.value,
            student_eligible=classification.student_eligible,
            fresher_eligible=classification.fresher_eligible,
            compensation_type=j.get("compensation_type"),
            compensation_text=j.get("compensation_text"),
            eligibility_text=intrinsic_eligibility["reasons"][0],
            degree_requirements=classification.degree_requirements,
            graduation_year_requirements=classification.graduation_year_requirements,
            workplace_type=wp_mode,
            normalized_location=norm_loc,
            eligibility=intrinsic_eligibility,
            realistic_fit="UNKNOWN",
            fit_explanation=intrinsic_eligibility["fit_explanation"],
            contextual_requirements=j.get("contextual_requirements", []),
            **matching_services._get_role_metadata(j),
        ))
    return results


@router.get("/job/{job_id}", response_model=JobMatchLookupOut)
async def match_single_job(
    job_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    """Compute or retrieve the signed-in user's match for one opportunity."""
    user_id = str(current_user["_id"])
    job = await jobs_services.get_job(db, job_id, user_id=user_id)
    if job is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Job not found")

    resume = await resume_repo.get_active_master_resume(db, user_id)
    if resume is None:
        return JobMatchLookupOut(
            status="RESUME_REQUIRED",
            message="Upload a readable master resume to calculate technical alignment and compatibility.",
        )

    raw_text = str(resume.get("raw_text") or "")
    parsed = resume.get("parsed")
    if not raw_text.strip() and not (isinstance(parsed, dict) and any(parsed.values())):
        return JobMatchLookupOut(
            status="RESUME_UNREADABLE",
            resume_version=resume.get("version"),
            message="The active master resume has no readable text or parsed evidence. Re-upload a readable PDF or DOCX.",
        )

    try:
        requirements = await jobs_services.get_canonical_job_requirements(db, job)
        if requirements:
            job["structured_requirements"] = requirements.model_dump(mode="json")
            extracted_skills = list(dict.fromkeys(requirements.must_have_skills or requirements.required_skills))
            job["skills_required"] = extracted_skills if extracted_skills else list(job.get("skills_required") or [])
            job["skills_nice_to_have"] = list(dict.fromkeys(requirements.preferred_skills))

        profile = await profile_repo.get_profile(db, user_id) or {
            "target_roles": [],
            "experience_years": 0,
            "preferred_locations": [],
            "remote_preference": "any",
            "min_lpa": None,
            "min_stipend": None,
            "category": "FRESHER",
        }
        matches = await matching_services.get_or_compute_matches(
            db, user_id, resume, profile, [job], settings
        )
    except Exception as exc:
        logger.exception("Single-job match computation failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Matching is temporarily unavailable. Opportunity details are still available; please retry.",
        ) from exc

    if not matches:
        return JobMatchLookupOut(
            status="UNAVAILABLE",
            resume_version=resume.get("version"),
            message="A match could not be calculated from the active resume. Check the resume parse results and retry.",
        )
    return JobMatchLookupOut(
        status="READY",
        match=JobMatchOut(**matches[0]),
        resume_version=resume.get("version"),
    )
