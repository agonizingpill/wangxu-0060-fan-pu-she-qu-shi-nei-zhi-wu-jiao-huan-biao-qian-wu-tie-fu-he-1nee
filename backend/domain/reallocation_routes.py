"""Supplementary stub counts and supervisor signing of cross-card reallocations."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import reallocations

router = APIRouter(tags=["Cross-card pot reallocation"])


@router.post("/pot-reallocations", status_code=201)
def supplement(body: reallocations.ReallocationRequest, _user=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return reallocations.register(conn, body)


@router.post("/pot-reallocations/{case_id}/sign", status_code=201)
def sign(case_id: int, body: reallocations.ReallocationSign, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return reallocations.sign(conn, case_id, body, actor["username"])


@router.get("/pot-reallocations/{case_id}")
def detail(case_id: int, _user=Depends(allow())):
    with transaction() as conn:
        return reallocations.detail(conn, case_id)
