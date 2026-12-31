from typing import Annotated, Optional

from pydantic import BaseModel, ConfigDict, StringConstraints

ChainName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class RetailChainWrite(BaseModel):
    name: ChainName
    # Omitted: the aliases are kept
    aliases: Optional[list[ChainName]] = None


class RetailChainOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str


class RetailChainDetailOut(RetailChainOut):
    aliases: list[str]


class RetailChainMatchOut(BaseModel):
    retail_chain_id: Optional[int]


class RetailChainListOut(RetailChainDetailOut):
    shop_count: int
    product_count: int
