# app/models/requirement_doc.py

from pydantic import BaseModel, Field, ConfigDict
from pydantic_core import core_schema
from typing import Optional, Any, List, Literal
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
 
 
_DB_CONFIG = ConfigDict(
    populate_by_name=True,
    arbitrary_types_allowed=True,
    json_encoders={ObjectId: str, PyObjectId: str},
)


# ==============================================================================
# GATE
# ==============================================================================

class GateStatus(BaseModel):
    status: str = "pending"  # pending | approved
    approved_by: Optional[str] = None
    approved_at: Optional[datetime] = None
    note: Optional[str] = None
    

# ==============================================================================
# ITEM DEF (embedded in doc)
# ==============================================================================

class FunctionItem(BaseModel):
    ref_id: str
    name: str
    description: Optional[str] = ""
    source: str = "manual"   # manual | csv | image | hazop
    
class OperatingScenario(BaseModel):
    operating_scenario_id: str
    type: str
    scenario: str
    exposure: Literal["E0", "E1", "E2", "E3", "E4"]
    exposure_rational: str
    image: Optional[str] = None # base64 or URL, uploaded later
    source: str = "manual" # manual | csv | image | hazop
    
class HazardItem(BaseModel):
    ref_id: str
    description: str
    
class ItemDef(BaseModel):
    name: str = ""
    description: str = ""
    functions: List[FunctionItem] = Field(default_factory=list)
    scenarios: List[OperatingScenario] = Field(default_factory=list)
    hazards: List[HazardItem] = Field(default_factory=list)
    arch_file_id: Optional[str] = None
    
    
# ==============================================================================
# REQUIREMENT DOC
# ==============================================================================
 
class RequirementDocInDB(BaseModel):
    id: Optional[PyObjectId] = Field(default=None, alias="_id")
    project_id: str
    created_by: str
    current_step: int = 1
    status: str = "draft"   # draft | complete
    item_def: ItemDef = Field(default_factory=ItemDef)
    gates: dict = Field(default_factory=lambda:{
         "1": GateStatus().model_dump(),
        "2": GateStatus().model_dump(),
        "3": GateStatus().model_dump(),
        "4": GateStatus().model_dump(),
        "5": GateStatus().model_dump(),
    })
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    model_config = _DB_CONFIG
    
    
class RequirementDocResponse(BaseModel):
    id:           str
    project_id:   str                  = Field(..., serialization_alias="projectId")
    created_by:   str                  = Field(..., serialization_alias="createdBy")
    current_step: int                  = Field(..., serialization_alias="currentStep")
    status:       str
    item_def:     dict                 = Field(..., serialization_alias="itemDef")
    gates:        dict
    created_at:   datetime             = Field(..., serialization_alias="createdAt")
    updated_at:   datetime             = Field(..., serialization_alias="updatedAt")
 
    model_config = ConfigDict(
        from_attributes=True,
        populate_by_name=True,
        serialize_by_alias=True,
    )