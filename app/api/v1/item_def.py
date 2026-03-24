"""
Step 1 — Item Definition Routes
 
Handles creation and management of the item definition:
name, description, functions (F1…Fn), operating scenarios (OS1…OSn),
optional hazards, and optional architecture diagram upload.
 
All subsequent steps (HAZOP, HARA, mechanisms, FSR) depend on this data.
Gate 1 approval locks this step before proceeding.
"""

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime
from bson import ObjectId
import logging

from app.deps import get_db, get_mongo_user_id
from app.services.extraction import ExtractionService

logger = logging.getLogger(__name__)

router = APIRouter()

# ==============================================================================
# REQUEST / RESPONSE MODELS
# ==============================================================================
 
class CreateDocRequest(BaseModel):
    project_id: str
    
class UpdateItemDefRequest(BaseModel):
    name: str
    description: str
    
class FunctionItem(BaseModel):
    ref_id: str
    name: str
    description: Optional[str] = ""
    source: str = "manual"      # manual | csv | immage | hazop
    
class OperatingScenario(BaseModel):
    ref_id: str
    name: str
    conditions: Optional[str] = ""
    source: str = "manual"
    
class HazardItem(BaseModel):
    ref_id: str
    description: str
    
class BulkFunctionsRequest(BaseModel):
    functions: List[FunctionItem]
    
class BulkScenariosRequest(BaseModel):
    scenarios: List[OperatingScenario]
    
class BulkHazardsRequest(BaseModel):
    hazards: List[HazardItem]
    

# ==============================================================================
# ROUTES
# ==============================================================================

@router.post("")
async def create_requirements_doc(
    body: CreateDocRequest,
    user_id: str = Depends(get_mongo_user_id),
    db: AsyncIOMotorDatabase = Depends(get_db)
):
    """
    Create a new requirements document for a project.
    One document per project — returns existing doc if already created.
    """
    existing = await db.requirement_docs.find_one({
        "projectId": body.project_id,
        "createdBy": user_id,
    })
    if existing:
        return {"doc_id": str(existing["_id"]), "already_exists": True}
    
    doc = {
        "projectId": body.project_id,
        "createdBy": user_id,
        "currentStep": 1,
        "status": "draft",
        "itemDef": {
            "name": "",
            "description": "",
            "functions": [],
            "scenarios": [],
            "hazards": [],
            "archFileId": None,
        },
         "gates": {
            "1": {"status": "pending", "approvedBy": None, "approvedAt": None},
            "2": {"status": "pending", "approvedBy": None, "approvedAt": None},
            "3": {"status": "pending", "approvedBy": None, "approvedAt": None},
            "4": {"status": "pending", "approvedBy": None, "approvedAt": None},
            "5": {"status": "pending", "approvedBy": None, "approvedAt": None},
        },
        "createdAt": datetime.utcnow(),
        "updatedAt": datetime.utcnow(),
    }
    
    result = await db.requirement_docs.insert_one(doc)
    doc_id = str(result.inserted_id)
    
    logger.info(f"[REQUIREMENTS] Created doc {doc_id} for project {body.project_id}")
    return {"doc_id": doc_id, "already_exists": False}


@router.get("/{doc_id}")
async def get_requirements_doc(
    doc_id: str,
    user_id: str = Depends(get_mongo_user_id),
    db: AsyncIOMotorDatabase = Depends(get_db)
):
    """Get full document state including current step, gate statuses and item def."""
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Requirements document not found")
    
    doc["_id"] = str(doc["_id"])
    return doc

@router.put("/{doc_id}/item-definition")
async def updayye_item_definition(
    doc_id: str,
    body: UpdateItemDefRequest,
    user_id: str = Depends(get_mongo_user_id),
    db: AsyncIOMotorDatabase = Depends(get_db),
):
    """Update item name and description"""
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Requirements document not found")
    
    if doc["gates"]["1"]["status"] == "approved":
        raise HTTPException(status_code=409, detail="Item Definition is locked after gate 1 approval")
    
    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {
            "itemDef.name":        body.name,
            "itemDef.description": body.description,
            "updatedAt":           datetime.utcnow(),
        }}
    )
    
    return {"success": True}
    
    
@router.post("/{doc_id}/functions")
async def set_functions(
    doc_id:  str,
    body:    BulkFunctionsRequest,
    user_id: str                    = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase   = Depends(get_db),
):
    """
    Bulk replace the function list.
    Replaces the entire list — send the full set on every call.
    """
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Requirements document not found")
    
    if doc["gates"]["1"]["status"] == "approved":
        raise HTTPException(status_code=409, detail="Item definition is locked after Gate 1 approval")
    
    functions = [f.model_dump() for f in body.functions]
    
    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {
            "itemDef.functions": functions,
            "updatedAt":         datetime.utcnow(),
        }}
    )
    return {"success": True, "count": len(functions)}
 
 
@router.post("/{doc_id}/operating-scenarios")
async def set_operating_scenarios(
    doc_id:  str,
    body:    BulkScenariosRequest,
    user_id: str                    = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase   = Depends(get_db),
):
    """Bulk replace the operating scenario list."""
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Requirements document not found")
 
    if doc["gates"]["1"]["status"] == "approved":
        raise HTTPException(status_code=409, detail="Item definition is locked after Gate 1 approval")
 
    scenarios = [s.model_dump() for s in body.scenarios]
 
    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {
            "itemDef.scenarios": scenarios,
            "updatedAt":         datetime.utcnow(),
        }}
    )
    return {"success": True, "count": len(scenarios)}
 
 
@router.post("/{doc_id}/hazards")
async def set_hazards(
    doc_id:  str,
    body:    BulkHazardsRequest,
    user_id: str                    = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase   = Depends(get_db),
):
    """Bulk replace optional hazard list."""
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Requirements document not found")
 
    if doc["gates"]["1"]["status"] == "approved":
        raise HTTPException(status_code=409, detail="Item definition is locked after Gate 1 approval")
 
    hazards = [h.model_dump() for h in body.hazards]
 
    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {
            "itemDef.hazards": hazards,
            "updatedAt":       datetime.utcnow(),
        }}
    )
    return {"success": True, "count": len(hazards)}
 
 
@router.post("/{doc_id}/architecture")
async def upload_architecture_diagram(
    doc_id:  str,
    file:    UploadFile                = File(...),
    user_id: str                       = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase      = Depends(get_db),
):
    """
    Upload optional architecture diagram.
    Accepted: PDF, PNG, SVG, VSDX.
    File stored in file storage — reference ID saved on the document.
    """
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Requirements document not found")
 
    allowed = {"application/pdf", "image/png", "image/svg+xml"}
    if file.content_type not in allowed and not file.filename.endswith(".vsdx"):
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {file.content_type}")
 
    contents = await file.read()
 
    file_record = {
        "docId":       doc_id,
        "filename":    file.filename,
        "contentType": file.content_type,
        "size":        len(contents),
        "data":        contents,
        "uploadedBy":  user_id,
        "uploadedAt":  datetime.utcnow(),
    }
    result  = await db.architecture_files.insert_one(file_record)
    file_id = str(result.inserted_id)
 
    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {
            "itemDef.archFileId": file_id,
            "updatedAt":          datetime.utcnow(),
        }}
    )
 
    logger.info(f"[REQUIREMENTS] Architecture diagram uploaded for doc {doc_id}")
    return {"success": True, "file_id": file_id}
 
 
@router.post("/{doc_id}/extract")
async def extract_from_file(
    doc_id:    str,
    file_id:   str,
    type:      str,                   # functions | scenarios
    user_id:   str                    = Depends(get_mongo_user_id),
    db:        AsyncIOMotorDatabase   = Depends(get_db),
):
    """
    AI extraction from an uploaded image or CSV file.
 
    Returns parsed rows ready to populate the table inline.
    The frontend displays results directly — user edits in-place.
 
    Args:
        file_id: ID of previously uploaded file
        type:    "functions" or "scenarios"
    """
    if type not in ("functions", "scenarios"):
        raise HTTPException(status_code=400, detail="type must be 'functions' or 'scenarios'")
 
    file_record = await db.architecture_files.find_one({"_id": ObjectId(file_id)})
    if not file_record:
        raise HTTPException(status_code=404, detail="File not found")
 
    extraction_service = ExtractionService()
    rows = await extraction_service.extract(
        file_data=file_record["data"],
        content_type=file_record["contentType"],
        extraction_type=type,
    )
 
    return {"success": True, "rows": rows, "count": len(rows)}