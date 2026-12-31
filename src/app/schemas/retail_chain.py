from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints


class RetailChainWrite(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class RetailChainOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
