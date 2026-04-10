# app/models/analysis_link.py

from pydantic import BaseModel, Field, ConfigDict
from pydantic_core import core_schema
from typing import Optional, Any, Literal
from datetime import datetime
from bson import ObjectId


class PyObjectId(ObjectId):
    @classmethod
    def __get_pydantic_core_schema__(cls, source_type: Any, handler: Any) -> core_schema.CoreSchema:
        def validate(value: Any) -> ObjectId:
            if isinstance(value, ObjectId):
                return value
            if isinstance(value, str):
                if not ObjectId.is_valid(value):
                    raise ValueError(f"Invalid ObjectId: {value}")
                return ObjectId(value)
            raise TypeError(f"ObjectId expected, got {type(value)}")
        return core_schema.union_schema([
            core_schema.is_instance_schema(ObjectId),
            core_schema.no_info_plain_validator_function(validate),
        ])
 
    @classmethod
    def __get_pydantic_json_schema__(cls, _schema: Any, _handler: Any) -> dict[str, Any]:
        return {"type": "string", "format": "objectid"}
    
LinkType = Literal["hazop", "hara"]
LinkStatus = Literal["pending", "complete", "in_progress", "stale"]

_DB_CONFIG = ConfigDict(
    populate_by_name=True,
    arbitrary_types_allowed=True,
    json_encoders={ObjectId: str, PyObjectId: str},
)

class AnalysisLinkInDB(BaseModel):
    id: Optional[PyObjectId] = Field(default=None, alias="_id")
    doc_id: str
    type: LinkType
    run_id: str
    snap_hash: Optional[str] = None
    