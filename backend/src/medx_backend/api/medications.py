"""Authenticated access to local TMT matching and FEST pair checks."""

from fastapi import APIRouter, Depends, Query, Request
from medx_contracts.api import DraftAllergyCheck, DraftAllergyCheckRequest
from medx_contracts.medication_screening import FestScreeningReport, MedicationScreeningRequest, TMTProductMatches
from medx_graph.nodes.fest import screen_medications as screen_pairs
from medx_graph.nodes.pharma import draft_allergy_issues
from medx_graph.nodes.tmt import Catalogue

from .. import models
from ..deps import require
from ..errors import ApiError, responses
from ..permissions import Action

router = APIRouter(tags=["medications"])
_reader = require(Action.READ_PATIENT)


def _catalogue(request: Request) -> Catalogue:
    catalogue = request.app.state.pharmacy.catalogue
    if catalogue is None:
        raise ApiError(503, "The local TMT catalogue is unavailable.", "catalogue_unavailable")
    return catalogue


@router.get("/medications/catalogue", response_model=TMTProductMatches, responses=responses(401, 403, 503))
def search_medications(
    request: Request,
    q: str = Query(min_length=1, max_length=120),
    strength: str | None = Query(default=None, max_length=120),
    form: str | None = Query(default=None, max_length=120),
    _: models.User = Depends(_reader),
) -> TMTProductMatches:
    """Find local product candidates by name, label or TPU and optional strength and form."""
    catalogue = _catalogue(request)
    return TMTProductMatches(tmt_release=catalogue.release, products=catalogue.search(q, strength=strength, form=form))


@router.post("/medications/screen", response_model=FestScreeningReport, responses=responses(401, 403, 503))
def screen_medications(
    request: Request, body: MedicationScreeningRequest, _: models.User = Depends(_reader),
) -> FestScreeningReport:
    """Compare explicitly selected local products and return source rules and coverage for each pair."""
    catalogue = _catalogue(request)
    return screen_pairs(catalogue, body.rows, request.app.state.pharmacy.fest, request.app.state.pharmacy.ddinter)


@router.post("/medications/allergy-check", response_model=DraftAllergyCheck, responses=responses(401, 403, 503))
def check_draft_allergies(
    request: Request, body: DraftAllergyCheckRequest, _: models.User = Depends(_reader),
) -> DraftAllergyCheck:
    """Possible allergy conflicts in a prescription draft, before it is saved. Stores nothing."""
    catalogue = _catalogue(request)
    issues = draft_allergy_issues(catalogue, request.app.state.pharmacy.fest, body.allergens, body.rows)
    return DraftAllergyCheck(tmt_release=catalogue.release, issues=issues)
