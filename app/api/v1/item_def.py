"""
Step 1 — Item Definition Routes

Handles creation and management of the item definition:
name, description, functions (F1…Fn), operating scenarios (OS1…OSn),
optional hazards, and optional architecture diagram upload.

All subsequent steps (HAZOP, HARA, mechanisms, FSR) depend on this data.
Gate 1 approval locks this step before proceeding.

Field naming convention:
  MongoDB storage  → snake_case  (project_id, created_by, item_def, ...)
  API responses    → camelCase   (converted manually before returning)
  Matches the pattern used across all other SLIKWORKS backends.
"""

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query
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
# REQUEST MODELS
# ==============================================================================

class CreateDocRequest(BaseModel):
    project_id: str


class UpdateItemDefRequest(BaseModel):
    name:        str
    description: str


class FunctionItem(BaseModel):
    ref_id:      str              # F1, F2, F3 ...
    name:        str
    description: Optional[str] = ""
    source:      str = "manual"  # manual | csv | image | hazop


class OperatingScenario(BaseModel):
    operating_scenario_id: str
    type:                  str
    scenario:              str
    exposure:              str        # E0–E4
    exposure_rationale:    str
    image:                 Optional[str] = None
    source:                str = "manual"


class HazardItem(BaseModel):
    ref_id:      str              # H1, H2 ...
    description: str


class BulkFunctionsRequest(BaseModel):
    functions: List[FunctionItem]


class BulkScenariosRequest(BaseModel):
    scenarios: List[OperatingScenario]


class BulkHazardsRequest(BaseModel):
    hazards: List[HazardItem]


# ==============================================================================
# HELPERS
# ==============================================================================

def _serialize_doc(doc: dict) -> dict:
    """Convert snake_case MongoDB doc to camelCase API response."""
    doc["id"]          = str(doc.pop("_id"))
    doc["projectId"]   = doc.pop("project_id", "")
    doc["createdBy"]   = doc.pop("created_by", "")
    doc["currentStep"] = doc.pop("current_step", 1)
    doc["createdAt"]   = doc.pop("created_at", None)
    doc["updatedAt"]   = doc.pop("updated_at", None)

    item_def = doc.pop("item_def", {})
    doc["itemDef"] = {
        "name":        item_def.get("name", ""),
        "description": item_def.get("description", ""),
        "functions":   item_def.get("functions", []),
        "scenarios":   item_def.get("scenarios", []),
        "hazards":     item_def.get("hazards", []),
        "archFileId":  item_def.get("arch_file_id"),
    }
    return doc


async def _get_doc_or_404(doc_id: str, db: AsyncIOMotorDatabase) -> dict:
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Requirements document not found")
    return doc


def _is_gate1_locked(doc: dict) -> bool:
    return doc.get("gates", {}).get("1", {}).get("status") == "approved"


# ==============================================================================
# ROUTES
# ==============================================================================

@router.post("")
async def create_requirements_doc(
    body:    CreateDocRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    now = datetime.utcnow()
    doc = {
        "project_id":   body.project_id,
        "created_by":   user_id,
        "current_step": 1,
        "status":       "draft",
        "item_def": {
            "name":         "",
            "description":  "",
            "functions":    [],
            "scenarios":    [],
            "hazards":      [],
            "arch_file_id": None,
        },
        "gates": {
            "1": {"status": "pending", "approved_by": None, "approved_at": None, "note": ""},
            "2": {"status": "pending", "approved_by": None, "approved_at": None, "note": ""},
            "3": {"status": "pending", "approved_by": None, "approved_at": None, "note": ""},
            "4": {"status": "pending", "approved_by": None, "approved_at": None, "note": ""},
            "5": {"status": "pending", "approved_by": None, "approved_at": None, "note": ""},
        },
        "created_at": now,
        "updated_at": now,
    }
    result = await db.requirement_docs.insert_one(doc)
    return {"doc_id": str(result.inserted_id), "already_exists": False}

@router.delete("/{doc_id}")
async def delete_requirements_doc(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    doc = await _get_doc_or_404(doc_id, db)

    # Cascade delete all related data
    await db.analysis_links.delete_many({"doc_id": doc_id})
    await db.lifecycle_deps.delete_many({"doc_id": doc_id})
    await db.uploaded_files.delete_many({"doc_id": doc_id})
    await db.requirement_docs.delete_one({"_id": ObjectId(doc_id)})

    logger.info(f"[REQUIREMENTS] Deleted doc {doc_id} by {user_id}")
    return {"success": True}


@router.get("")
async def list_requirements_docs(
    project_id: str = Query(...),
    user_id:    str = Depends(get_mongo_user_id),
    db:         AsyncIOMotorDatabase = Depends(get_db),
):
    cursor = db.requirement_docs.find(
        {"project_id": project_id}
    ).sort("created_at", -1)
    docs = []
    async for doc in cursor:
        docs.append({
            "id":          str(doc["_id"]),
            "projectId":   doc["project_id"],
            "name":        doc.get("item_def", {}).get("name") or "Untitled",
            "status":      doc.get("status", "draft"),
            "currentStep": doc.get("current_step", 1),
            "gate1Status": doc.get("gates", {}).get("1", {}).get("status", "pending"),
            "createdAt":   doc.get("created_at"),
            "updatedAt":   doc.get("updated_at"),
        })
    return {"docs": docs}

@router.get("/{doc_id}")
async def get_requirements_doc(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Get full document state — current step, gate statuses, item def."""
    doc = await _get_doc_or_404(doc_id, db)
    return _serialize_doc(doc)


@router.put("/{doc_id}/item-definition")
async def update_item_definition(
    doc_id:  str,
    body:    UpdateItemDefRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Update item name and description."""
    doc = await _get_doc_or_404(doc_id, db)

    # if _is_gate1_locked(doc):
    #     raise HTTPException(status_code=409, detail="Item definition is locked after Gate 1 approval")

    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {
            "item_def.name":        body.name,
            "item_def.description": body.description,
            "updated_at":           datetime.utcnow(),
        }}
    )
    return {"success": True}


@router.post("/{doc_id}/functions")
async def set_functions(
    doc_id:  str,
    body:    BulkFunctionsRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Bulk replace the function list.
    Replaces the entire list on every call — send the full set each time.
    """
    doc = await _get_doc_or_404(doc_id, db)

    # if _is_gate1_locked(doc):
    #     raise HTTPException(status_code=409, detail="Item definition is locked after Gate 1 approval")

    functions = [f.model_dump() for f in body.functions]

    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {
            "item_def.functions": functions,
            "updated_at":         datetime.utcnow(),
        }}
    )
    return {"success": True, "count": len(functions)}


@router.post("/{doc_id}/operating-scenarios")
async def set_operating_scenarios(
    doc_id:  str,
    body:    BulkScenariosRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Bulk replace the operating scenario list."""
    doc = await _get_doc_or_404(doc_id, db)

    # if _is_gate1_locked(doc):
    #     raise HTTPException(status_code=409, detail="Item definition is locked after Gate 1 approval")

    scenarios = [s.model_dump() for s in body.scenarios]

    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {
            "item_def.scenarios": scenarios,
            "updated_at":         datetime.utcnow(),
        }}
    )
    return {"success": True, "count": len(scenarios)}


@router.post("/{doc_id}/hazards")
async def set_hazards(
    doc_id:  str,
    body:    BulkHazardsRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Bulk replace optional hazard list."""
    doc = await _get_doc_or_404(doc_id, db)

    # if _is_gate1_locked(doc):
    #     raise HTTPException(status_code=409, detail="Item definition is locked after Gate 1 approval")

    hazards = [h.model_dump() for h in body.hazards]

    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {
            "item_def.hazards": hazards,
            "updated_at":       datetime.utcnow(),
        }}
    )
    return {"success": True, "count": len(hazards)}


@router.post("/{doc_id}/architecture")
async def upload_architecture_diagram(
    doc_id:  str,
    file:    UploadFile           = File(...),
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Upload optional architecture diagram.
    Accepted: PDF, PNG, SVG, VSDX.
    Stored in architecture_files collection — reference ID saved on the document.
    """
    doc = await _get_doc_or_404(doc_id, db)

    allowed = {"application/pdf", "image/png", "image/svg+xml"}
    if file.content_type not in allowed and not (file.filename or "").endswith(".vsdx"):
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {file.content_type}")

    contents = await file.read()

    file_record = {
        "doc_id":       doc_id,
        "file_type":    "architecture",
        "filename":     file.filename,
        "content_type": file.content_type,
        "size":         len(contents),
        "data":         contents,
        "uploaded_by":  user_id,
        "uploaded_at":  datetime.utcnow(),
    }
    result  = await db.uploaded_files.insert_one(file_record)
    file_id = str(result.inserted_id)

    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {
            "item_def.arch_file_id": file_id,
            "updated_at":            datetime.utcnow(),
        }}
    )

    logger.info(f"[REQUIREMENTS] Architecture diagram uploaded for doc {doc_id} — file {file_id}")
    return {"success": True, "file_id": file_id}


@router.post("/{doc_id}/upload-file")
async def upload_file_for_extraction(
    doc_id:  str,
    file:    UploadFile           = File(...),
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Upload a CSV, Excel, or image file for AI extraction.

    Step 1: call this endpoint to upload the file → get back file_id
    Step 2: call POST /{doc_id}/extract?file_id=...&type=functions|scenarios

    Accepted: CSV, XLSX, PNG, JPG, PDF.
    Stored in uploaded_files collection.
    """
    await _get_doc_or_404(doc_id, db)

    allowed = {
        "text/csv",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "image/png",
        "image/jpeg",
        "application/pdf",
    }
    if file.content_type not in allowed:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {file.content_type}")

    contents = await file.read()

    file_record = {
        "doc_id":       doc_id,
        "file_type":    "extraction",
        "filename":     file.filename,
        "content_type": file.content_type,
        "size":         len(contents),
        "data":         contents,
        "uploaded_by":  user_id,
        "uploaded_at":  datetime.utcnow(),
    }
    result  = await db.uploaded_files.insert_one(file_record)
    file_id = str(result.inserted_id)

    logger.info(f"[REQUIREMENTS] File uploaded for extraction — doc {doc_id}, file {file_id}")
    return {"success": True, "file_id": file_id, "filename": file.filename}


@router.post("/{doc_id}/extract")
async def extract_from_file(
    doc_id:  str,
    file_id: str                  = Query(..., description="ID returned from POST /upload-file"),
    type:    str                  = Query(..., description="'functions' or 'scenarios'"),
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    AI extraction from a previously uploaded CSV, Excel, or image file.

    Returns parsed rows ready to populate the table inline.
    The frontend populates the table directly — user edits in-place.
    No intermediate confirmation step.

    Query params:
        file_id: ID returned from POST /{doc_id}/upload-file
        type:    "functions" or "scenarios"
    """
    if type not in ("functions", "scenarios"):
        raise HTTPException(status_code=400, detail="type must be 'functions' or 'scenarios'")

    file_record = await db.uploaded_files.find_one({
        "_id":      ObjectId(file_id),
        "doc_id":   doc_id,
        "file_type": "extraction",
    })
    if not file_record:
        raise HTTPException(status_code=404, detail="File not found — upload via POST /{doc_id}/upload-file first")

    extraction_service = ExtractionService()
    rows = await extraction_service.extract(
        file_data=file_record["data"],
        content_type=file_record["content_type"],
        extraction_type=type,
    )

    logger.info(f"[REQUIREMENTS] Extracted {len(rows)} {type} from file {file_id}")
    return {"success": True, "rows": rows, "count": len(rows)}