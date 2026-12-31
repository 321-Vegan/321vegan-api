from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.db import get_db
from app.models.retail_chain import RetailChain
from app.routes.dependencies import RoleChecker, get_current_active_user_or_client
from app.schemas.retail_chain import RetailChainOut, RetailChainWrite


router = APIRouter()
read_access = Depends(get_current_active_user_or_client)
write_access = Depends(RoleChecker(["contributor", "admin"]))


def _get_chain(id: int, db: Session) -> RetailChain:
    chain = db.get(RetailChain, id)
    if chain is None:
        raise HTTPException(status_code=404, detail=f"Retail chain with id {id} not found")
    return chain


def _save_chain(db: Session, chain: RetailChain) -> RetailChain:
    db.add(chain)
    try:
        db.commit()
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(status_code=409, detail="A retail chain with this name already exists") from e
    return chain


@router.get("/", response_model=list[RetailChainOut], dependencies=[read_access])
def list_retail_chains(db: Session = Depends(get_db)):
    return db.scalars(select(RetailChain).order_by(func.lower(RetailChain.name))).all()


@router.get("/{id}", response_model=RetailChainOut, dependencies=[read_access])
def get_retail_chain(id: int, db: Session = Depends(get_db)):
    return _get_chain(id, db)


@router.post("/", response_model=RetailChainOut, status_code=201, dependencies=[write_access])
def create_retail_chain(payload: RetailChainWrite, db: Session = Depends(get_db)):
    return _save_chain(db, RetailChain(name=payload.name))


@router.put("/{id}", response_model=RetailChainOut, dependencies=[write_access])
def rename_retail_chain(id: int, payload: RetailChainWrite, db: Session = Depends(get_db)):
    chain = _get_chain(id, db)
    chain.name = payload.name
    return _save_chain(db, chain)


@router.delete("/{id}", status_code=204, dependencies=[write_access])
def delete_retail_chain(id: int, db: Session = Depends(get_db)):
    db.delete(_get_chain(id, db))
    try:
        db.commit()
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(status_code=409, detail="Retail chain is assigned to a product") from e
