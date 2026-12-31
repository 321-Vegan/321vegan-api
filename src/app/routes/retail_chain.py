from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.crud.retail_chain import retail_chain_crud
from app.database.db import get_db
from app.models.retail_chain import RetailChain
from app.routes.dependencies import RoleChecker, get_current_active_user_or_client
from app.schemas.retail_chain import RetailChainDetailOut, RetailChainListOut, RetailChainMatchOut, RetailChainWrite


router = APIRouter()
read_access = Depends(get_current_active_user_or_client)
write_access = Depends(RoleChecker(["contributor", "admin"]))


def _get_chain(id: int, db: Session) -> RetailChain:
    chain = db.get(RetailChain, id)
    if chain is None:
        raise HTTPException(status_code=404, detail=f"Retail chain with id {id} not found")
    return chain


def _save_chain(db: Session, chain: RetailChain, payload: RetailChainWrite) -> RetailChain:
    try:
        return retail_chain_crud.save(db, chain, name=payload.name, aliases=payload.aliases)
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(status_code=409, detail="A retail chain with this name already exists") from e


@router.get("/", response_model=list[RetailChainListOut], dependencies=[read_access])
def list_retail_chains(db: Session = Depends(get_db)):
    return retail_chain_crud.get_all_with_counts(db)


@router.get("/match", response_model=RetailChainMatchOut, dependencies=[read_access])
def match_retail_chain(name: str, db: Session = Depends(get_db)):
    """The chain a shop with this name is linked to (null: none)."""
    return {"retail_chain_id": retail_chain_crud.matcher(db)(name)}


@router.get("/{id}", response_model=RetailChainDetailOut, dependencies=[read_access])
def get_retail_chain(id: int, db: Session = Depends(get_db)):
    return _get_chain(id, db)


@router.post("/", response_model=RetailChainDetailOut, status_code=201, dependencies=[write_access])
def create_retail_chain(payload: RetailChainWrite, db: Session = Depends(get_db)):
    """Create a chain, and link to it the shops whose name matches."""
    return _save_chain(db, RetailChain(), payload)


@router.put("/{id}", response_model=RetailChainDetailOut, dependencies=[write_access])
def update_retail_chain(id: int, payload: RetailChainWrite, db: Session = Depends(get_db)):
    """Edit a chain. Its shops follow the new names, except those set by a moderator."""
    return _save_chain(db, _get_chain(id, db), payload)


@router.delete("/{id}", status_code=204, dependencies=[write_access])
def delete_retail_chain(id: int, db: Session = Depends(get_db)):
    """Delete a chain no product uses. Its shops are kept, without a chain."""
    db.delete(_get_chain(id, db))
    try:
        db.commit()
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(status_code=409, detail="Retail chain is assigned to a product") from e
