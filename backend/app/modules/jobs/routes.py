from fastapi import APIRouter, Depends, HTTPException, status
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import Settings, get_settings
from app.core.rate_limit import rate_limit
from app.db.mongo import get_db
from app.modules.auth.dependencies import get_current_user
from app.modules.jobs import services
from app.modules.jobs.schemas import JobOut, CreateCustomJobRequest
from app.modules.profile import repositories as profile_repo
from app.modules.resume import repositories as resume_repo

router = APIRouter()


def _attach_canonical_role_meta(job: dict) -> None:
    if job.get("canonical_role"):
        job.setdefault("canonical_role_key", None)
        job.setdefault("role_domain", job.get("industry") or "Technology")
        return
    from app.modules.learning.role_taxonomy import ROLE_TAXONOMY, resolve_role
    title = job.get("title") or ""
    prof, _, _ = resolve_role(title)
    if prof:
        job.setdefault("canonical_role", prof.canonical_role)
        canon_key = None
        for k, p in ROLE_TAXONOMY.items():
            if p.canonical_role == prof.canonical_role:
                canon_key = k
                break
        job.setdefault("canonical_role_key", canon_key)
        job.setdefault("role_domain", prof.domain)
    else:
        job.setdefault("canonical_role", title or None)
        job.setdefault("canonical_role_key", None)
        job.setdefault("role_domain", job.get("industry") or "Technology")


def _attach_compensation_meta(job: dict) -> None:
    if (
        job.get("source") == "adzuna"
        and job.get("compensation_type") == "NUMERIC"
        and (job.get("salary_min") is not None or job.get("salary_max") is not None)
    ):
        job["salary_currency"] = job.get("salary_currency") or "INR"
        job["salary_period"] = job.get("salary_period") or "YEAR"
        job["salary_unit"] = job.get("salary_unit") or "LPA"

    is_intern = (
        job.get("opportunity_type") == "INTERNSHIP"
        or job.get("job_type") == "internship"
        or "intern" in (job.get("title") or "").lower()
    )
    comp = None
    if job.get("compensation_type") in (None, "UNDISCLOSED") or not job.get("compensation_text"):
        from app.modules.jobs.compensation_extractor import extract_compensation_from_payload_and_text
        text = f"{job.get('description') or ''} {job.get('raw_html') or ''}"
        comp = extract_compensation_from_payload_and_text(
            text=text,
            raw_payload=job.get("raw_payload") or {},
            is_internship=is_intern,
        )
        if job.get("compensation_type") in (None, "UNDISCLOSED"):
            job["compensation_type"] = comp.compensation_type
        if not job.get("compensation_text"):
            job["compensation_text"] = comp.compensation_text
        for field in (
            "salary_currency",
            "salary_period",
            "salary_unit",
            "stipend_currency",
            "stipend_period",
            "stipend_unit",
        ):
            if job.get(field) is None:
                job[field] = getattr(comp, field)
        if comp.salary_min is not None and job.get("salary_min") is None:
            job["salary_min"] = comp.salary_min
        if comp.salary_max is not None and job.get("salary_max") is None:
            job["salary_max"] = comp.salary_max
        if comp.stipend_min is not None and job.get("stipend_min") is None:
            job["stipend_min"] = comp.stipend_min
        if comp.stipend_max is not None and job.get("stipend_max") is None:
            job["stipend_max"] = comp.stipend_max
        if comp.stipend is not None and job.get("stipend") is None:
            job["stipend"] = comp.stipend
        if comp.salary_disclosed and not job.get("salary_disclosed"):
            job["salary_disclosed"] = True

        # Infer defaults for pre-existing seed values that lack unit/currency/period metadata.
        # When the extractor found nothing (UNDISCLOSED) but the job already has numeric
        # salary/stipend values, infer sensible defaults so the frontend can render properly.
        _has_seed_salary = job.get("salary_min") is not None or job.get("salary_max") is not None
        _has_seed_stipend = job.get("stipend_min") is not None or job.get("stipend") is not None
        _extractor_found_nothing = comp is None or (
            comp.compensation_type in (None, "UNDISCLOSED")
            and comp.salary_min is None
            and comp.salary_max is None
            and comp.stipend_min is None
            and comp.stipend_max is None
        )

        if (is_intern and _has_seed_stipend) or (_has_seed_salary and not is_intern):
            if is_intern:
                if job.get("stipend_currency") is None:
                    job["stipend_currency"] = comp.stipend_currency or "INR"
                if job.get("stipend_period") is None:
                    job["stipend_period"] = "MONTH"
                if job.get("stipend_unit") is None:
                    job["stipend_unit"] = "CURRENCY"
            else:
                if job.get("salary_currency") is None:
                    job["salary_currency"] = "INR"
                if job.get("salary_period") is None:
                    job["salary_period"] = "YEAR"
                if job.get("salary_unit") is None:
                    job["salary_unit"] = "LPA"
            if _extractor_found_nothing:
                job["compensation_type"] = "STIPEND" if is_intern and _has_seed_stipend else "SALARY"
                if _has_seed_stipend:
                    if job.get("salary_disclosed") is not True:
                        job["salary_disclosed"] = True
                elif _has_seed_salary:
                    if job.get("salary_disclosed") is not True:
                        job["salary_disclosed"] = True
            if job.get("compensation_text") is None:
                from app.modules.jobs.compensation_extractor import _format_range
                if is_intern and _has_seed_stipend:
                    _min = job.get("stipend_min")
                    _max = job.get("stipend_max")
                    _cur = job.get("stipend_currency")
                    _period = job.get("stipend_period")
                else:
                    _min = job.get("salary_min")
                    _max = job.get("salary_max")
                    _cur = job.get("salary_currency")
                    _period = job.get("salary_period")
                if _min is not None:
                    _txt = _format_range(_min, _max, _cur, _period)
                    if _txt:
                        job["compensation_text"] = _txt
                    elif is_intern:
                        job["compensation_text"] = f"{_min:g}/month"
                    else:
                        unit = job.get("salary_unit") or "LPA"
                        symbol = "₹" if _cur == "INR" else (_cur or "")
                        job["compensation_text"] = f"{symbol}{_min:g}–{_max:g} {unit}" if _max is not None else f"{symbol}{_min:g} {unit}"


def _attach_completeness_meta(job: dict) -> None:
    if not job.get("completeness_status") or not job.get("quality_tier") or "available_information" not in job:
        from app.modules.jobs.completeness import evaluate_opportunity_completeness
        comp_eval = evaluate_opportunity_completeness(job)
        job["completeness_status"] = comp_eval.source_completeness.value
        job["quality_tier"] = comp_eval.quality_tier.value
        job["recommendation_quality"] = comp_eval.recommendation_quality.value
        job["missing_required_information"] = comp_eval.missing_required_information
        job["available_information"] = comp_eval.available_information
        if comp_eval.rejection_reason:
            rej_val = comp_eval.rejection_reason.value if hasattr(comp_eval.rejection_reason, "value") else str(comp_eval.rejection_reason)
            job["rejection_reason"] = rej_val


def _strip_for_list(job: dict) -> dict:
    """Lighter payload for the list view — full description/responsibilities
    aren't needed until someone opens the detail view."""
    from app.modules.jobs.location_normalization import extract_country_from_location
    job = {**job}
    job.pop("_id", None)
    job.pop("jd_text", None)
    job.pop("responsibilities", None)
    job.pop("qualifications", None)
    job.setdefault("source_id", job.get("source_job_id"))
    job.setdefault("internal_source", job.get("source"))
    job.setdefault("url_type", "UNVERIFIED")
    job.setdefault("is_direct_apply", job.get("url_type") == "DIRECT_REQUISITION")
    job.setdefault("verification_status", "VERIFIED_ACTIVE")
    job.setdefault("country", extract_country_from_location(job.get("location")))
    job.setdefault("contextual_requirements", [])
    from app.modules.jobs.taxonomy import normalize_provider_experience
    normalize_provider_experience(job)
    closing_date = job.get("registration_closing_date") or job.get("application_deadline") or job.get("end_date")
    job["registration_closing_date"] = closing_date
    job["application_deadline"] = closing_date
    job["end_date"] = closing_date
    _attach_canonical_role_meta(job)
    _attach_compensation_meta(job)
    _attach_completeness_meta(job)
    return job


def _strip_for_detail(job: dict) -> dict:
    """Full payload for the job detail view — keeps responsibilities and qualifications."""
    from app.modules.jobs.location_normalization import extract_country_from_location
    job = {**job}
    job.pop("_id", None)
    job.pop("jd_text", None)
    job.setdefault("source_id", job.get("source_job_id"))
    job.setdefault("internal_source", job.get("source"))
    job.setdefault("responsibilities", [])
    job.setdefault("qualifications", [])
    job.setdefault("url_type", "UNVERIFIED")
    job.setdefault("is_direct_apply", job.get("url_type") == "DIRECT_REQUISITION")
    job.setdefault("verification_status", "VERIFIED_ACTIVE")
    job.setdefault("country", extract_country_from_location(job.get("location")))
    job.setdefault("contextual_requirements", [])
    from app.modules.jobs.taxonomy import normalize_provider_experience
    normalize_provider_experience(job)
    closing_date = job.get("registration_closing_date") or job.get("application_deadline") or job.get("end_date")
    job["registration_closing_date"] = closing_date
    job["application_deadline"] = closing_date
    job["end_date"] = closing_date
    _attach_canonical_role_meta(job)
    _attach_compensation_meta(job)
    _attach_completeness_meta(job)
    return job


@router.get("", response_model=list[JobOut])
async def list_jobs(
    job_type: str | None = None,
    opportunity_type: str | None = None,
    location: str | None = None,
    remote_only: bool = False,
    min_lpa: float | None = None,
    fresher_friendly_only: bool = False,
    skill: str | None = None,
    region: str | None = None,
    role: str | None = None,
    domain: str | None = None,
    stage: str | None = None,
    search: str | None = None,
    sort_by: str | None = None,
    max_posted_days: int | None = None,
    page: int = 1,
    page_size: int = 50,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    safe_page = max(1, page)
    safe_page_size = min(max(1, page_size), 100)
    skip = (safe_page - 1) * safe_page_size

    filters = {
        "job_type": job_type,
        "opportunity_type": opportunity_type,
        "location": location,
        "remote_only": remote_only,
        "min_lpa": min_lpa,
        "fresher_friendly_only": fresher_friendly_only,
        "skill": skill,
        "role": role,
        "domain": domain,
        "stage": stage,
        "search": search,
        "sort_by": sort_by,
        "region": region,
        "max_posted_days": max_posted_days,
        "skip": skip,
        "limit": safe_page_size,
        "active_discovery_only": True,
        "direct_apply_only": True,
    }

    # Opportunity discovery queries persisted MongoDB opportunities directly without
    # blocking on external ATS synchronizations (decoupled in Phase 16C).
    jobs = await services.search_jobs(db, filters, user_id=str(current_user["_id"]))

    # Direct employer ATS listings remain the primary feed. When a fresher or
    # internship search has no direct results, include the separately marked
    # live aggregator lane populated by the scheduled sync worker.
    if not jobs and (stage == "FRESHER" or job_type == "internship" or opportunity_type == "INTERNSHIP"):
        aggregator_filters = {**filters, "include_aggregators": True}
        jobs = await services.search_jobs(db, aggregator_filters, user_id=str(current_user["_id"]))

    from app.modules.jobs.location_normalization import is_india_opportunity

    def _is_india_job(j: dict) -> bool:
        return j.get("country") == "India" or is_india_opportunity(j.get("location"))

    if isinstance(region, str) and region.lower() in ("india", "in"):
        jobs = [j for j in jobs if _is_india_job(j)]

    jobs.sort(key=lambda j: (
        0 if _is_india_job(j) else 1,
        j.get("posted_days_ago") if isinstance(j.get("posted_days_ago"), (int, float)) else float("inf"),
    ))
    return [JobOut(**_strip_for_list(j)) for j in jobs]


@router.post(
    "/sync",
    dependencies=[Depends(rate_limit(max_requests=5, window_seconds=60, key_prefix="jobs_sync"))],
)
async def sync_live_jobs(
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    """
    Explicit on-demand synchronization of configured direct employer ATS boards.
    """
    sync_result = await services.refresh_live_jobs(db, settings, {}, include_report=True)
    if isinstance(sync_result, dict):
        return {"status": "success", **sync_result}
    return {"status": "success", "added_count": sync_result, "errors": []}


@router.post(
    "/custom",
    response_model=JobOut,
    dependencies=[Depends(rate_limit(max_requests=20, window_seconds=60, key_prefix="jobs_custom"))],
)
async def create_custom_job_endpoint(
    payload: CreateCustomJobRequest,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    if not payload.jd_text or not payload.jd_text.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Job description text is required.",
        )
    job = await services.create_custom_job(
        db,
        company=payload.company or "",
        title=payload.title or "",
        jd_text=payload.jd_text,
        user_id=str(current_user["_id"]),
    )
    from app.modules.jobs.verification import is_opportunity_expired
    job["is_expired"] = is_opportunity_expired(job)
    if job["is_expired"] and job.get("verification_status") not in ("CLOSED", "EXPIRED"):
        job["verification_status"] = "EXPIRED"
    return JobOut(**_strip_for_detail(job))


@router.get("/{job_id}", response_model=JobOut)
async def get_job(
    job_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    job = await services.get_job(db, job_id, user_id=str(current_user["_id"]))
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")


    # Resolve canonical requirements from canonical JD analysis
    try:
        import html
        reqs = await services.get_canonical_job_requirements(db, job)
        if reqs:
            if reqs.required_skills or reqs.must_have_skills:
                job["skills_required"] = [html.unescape(s).strip() for s in (reqs.required_skills or reqs.must_have_skills)]

            if reqs.preferred_skills:
                job["skills_nice_to_have"] = [html.unescape(s).strip() for s in reqs.preferred_skills]

            if reqs.responsibilities:
                job["responsibilities"] = [html.unescape(r).strip() for r in reqs.responsibilities]

            if reqs.qualifications:
                job["qualifications"] = [html.unescape(q).strip() for q in reqs.qualifications]

            if reqs.min_years_experience is not None:
                job["experience_min"] = reqs.min_years_experience

            if reqs.max_years_experience is not None:
                job["experience_max"] = reqs.max_years_experience

            contextual = [
                html.unescape(k).strip() for k in (list(reqs.technologies) + reqs.domain_keywords + reqs.tools + reqs.keywords)
                if k not in job.get("skills_required", []) and k not in job.get("skills_nice_to_have", [])
            ]
            job["contextual_requirements"] = list(dict.fromkeys(contextual))[:10]
    except Exception:
        pass

    if job.get("location"):
        from app.modules.jobs.location_normalization import normalize_location_string
        job["location"] = normalize_location_string(job["location"])

    try:
        from app.modules.profile import repositories as profile_repo
        from app.modules.resume import repositories as resume_repo
        from app.modules.matching.services import build_india_metadata
        from app.modules.matching import repositories as matching_repo

        user_id = str(current_user["_id"])
        profile = await profile_repo.get_profile(db, user_id)
        resume = await resume_repo.get_active_master_resume(db, user_id)
        meta = build_india_metadata(job, profile, resume)
        job.update(meta)

        if resume:
            cached = await matching_repo.get_cached_matches_for_jobs(
                db,
                user_id,
                resume.get("version", 1),
                [job_id],
                {job_id: matching_repo.job_match_fingerprint(job)},
            )
            if job_id in cached:
                job["match"] = cached[job_id].get("match_data")
    except Exception:
        pass

    from app.modules.jobs.verification import is_opportunity_expired
    job["is_expired"] = is_opportunity_expired(job)
    if job["is_expired"] and job.get("verification_status") not in ("CLOSED", "EXPIRED"):
        job["verification_status"] = "EXPIRED"
    return JobOut(**_strip_for_detail(job))
