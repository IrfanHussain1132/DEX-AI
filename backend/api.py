"""
api.py
------
FastAPI HTTP server for DEX-AI — Agentic Text-to-SQL application.

Endpoints
---------
  POST /api/connect           — Connect user's own database
  POST /api/disconnect        — Disconnect a user database session
  POST /api/query             — Natural language → SQL → results
  GET  /api/health            — Database + LLM connectivity check
  GET  /api/schema            — Live database schema (table / column info)
  POST /api/documents/upload  — Upload PDF for Document Intelligence
  POST /api/documents/ask     — Ask question about uploaded PDF

Run:
    cd backend
    uvicorn api:app --host 0.0.0.0 --port 8000 --reload
"""

import os
import time
import logging
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from dotenv import load_dotenv

load_dotenv()

# ── local imports ────────────────────────────────────────────────────────────
try:
    from agents.sql_generator       import generate_sql
    from service.query_executor     import execute_query
    from service.document_service   import save_and_process_document, ask_document_question
    from connection                 import engine as default_engine
    from schema                     import get_database_schema
    from connection_manager         import (
        connect_database, disconnect_database,
        get_engine, get_schema_for_engine, get_db_info,
    )
except ImportError:
    import sys
    sys.path.insert(0, os.path.dirname(__file__))
    from agents.sql_generator       import generate_sql
    from service.query_executor     import execute_query
    from service.document_service   import save_and_process_document, ask_document_question
    from connection                 import engine as default_engine
    from schema                     import get_database_schema
    from connection_manager         import (
        connect_database, disconnect_database,
        get_engine, get_schema_for_engine, get_db_info,
    )

# ── logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("dex_api")

# ── CORS origins ──────────────────────────────────────────────────────────────
_raw_origins = os.getenv("ALLOWED_ORIGINS", "http://localhost:5173,http://localhost:4173,http://localhost:3000")
ALLOWED_ORIGINS = [o.strip() for o in _raw_origins.split(",") if o.strip()]

# ── FastAPI app ───────────────────────────────────────────────────────────────
app = FastAPI(
    title="DEX AI — Agentic Text-to-SQL API",
    description="Natural language to MySQL query pipeline powered by Groq.",
    version="2.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Pydantic schemas ──────────────────────────────────────────────────────────
class ConnectRequest(BaseModel):
    host:     str = Field(..., description="Database hostname or IP")
    port:     int = Field(3306, description="Database port")
    user:     str = Field(..., description="Database username")
    password: str = Field(..., description="Database password")
    database: str = Field(..., description="Database / schema name")
    db_type:  str = Field("mysql", description="Database type: mysql | postgresql")


class DisconnectRequest(BaseModel):
    connection_id: str


class QueryRequest(BaseModel):
    question:      str           = Field(..., min_length=1, max_length=2000)
    connection_id: Optional[str] = Field(None, description="User DB session ID (omit to use default DB)")


class QueryResponse(BaseModel):
    success:        bool
    question:       str
    sql:            Optional[str]   = None
    columns:        Optional[list]  = None
    rows:           Optional[list]  = None
    count:          Optional[int]   = None
    execution_time: Optional[float] = None
    error:          Optional[str]   = None


class DocumentAskRequest(BaseModel):
    question:    str           = Field(..., min_length=1)
    document_id: Optional[str] = None


# ── Global error handler ──────────────────────────────────────────────────────
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled exception on %s", request.url)
    return JSONResponse(
        status_code=500,
        content={"success": False, "error": f"Internal server error: {exc}"},
    )


# ── POST /api/connect ─────────────────────────────────────────────────────────
@app.post("/api/connect")
async def connect_user_db(body: ConnectRequest):
    """
    Accept user database credentials, test the connection, return a connection_id.
    The connection_id is then passed with every /api/query call to use this DB.
    """
    logger.info("Connect request: %s@%s:%s/%s", body.user, body.host, body.port, body.database)
    result = connect_database(
        host=body.host,
        port=body.port,
        user=body.user,
        password=body.password,
        database=body.database,
        db_type=body.db_type,
    )
    if not result["success"]:
        return JSONResponse(status_code=400, content=result)
    return result


# ── POST /api/disconnect ──────────────────────────────────────────────────────
@app.post("/api/disconnect")
async def disconnect_user_db(body: DisconnectRequest):
    """Dispose the user's DB connection engine."""
    return disconnect_database(body.connection_id)


# ── POST /api/query ───────────────────────────────────────────────────────────
@app.post("/api/query", response_model=QueryResponse)
async def query_database(body: QueryRequest):
    """
    Convert a natural-language question into SQL and return results.
    If connection_id is supplied, queries the user's database.
    Otherwise falls back to the default DEX-AI database.
    """
    question = body.question.strip()
    conn_id  = body.connection_id
    logger.info("Query: '%s' (conn_id: %s)", question, conn_id or "default")

    t_start = time.perf_counter()

    # ── Resolve the engine + schema ───────────────────────────────────────────
    db_type = "mysql"
    if conn_id:
        user_engine = get_engine(conn_id)
        if not user_engine:
            return QueryResponse(
                success=False, question=question,
                error="Database session not found. Please reconnect your database.",
                execution_time=0,
            )
        db_info = get_db_info(conn_id) or {}
        db_type = db_info.get("db_type", "mysql")
        schema = get_schema_for_engine(user_engine)
    else:
        user_engine = None
        schema = get_database_schema()   # default DB

    # ── SQL generation ────────────────────────────────────────────────────────
    gen = generate_sql(question, schema=schema, db_type=db_type)

    if not gen["success"]:
        elapsed = round((time.perf_counter() - t_start) * 1000, 1)
        return QueryResponse(
            success=False, question=question,
            error=gen["error"], execution_time=elapsed,
        )

    sql = gen["sql"]

    # ── Query execution ───────────────────────────────────────────────────────
    result = execute_query(sql, engine_override=user_engine)
    elapsed = round((time.perf_counter() - t_start) * 1000, 1)

    if not result["success"]:
        return QueryResponse(
            success=False, question=question, sql=sql,
            error=result["error"], execution_time=elapsed,
        )

    logger.info("Query done in %.1f ms — %d row(s).", elapsed, result["count"])
    return QueryResponse(
        success=True, question=question, sql=sql,
        columns=result["columns"], rows=result["rows"],
        count=result["count"], execution_time=elapsed,
    )


# ── GET /api/health ───────────────────────────────────────────────────────────
@app.get("/api/health")
async def health_check():
    db_ok, db_name, db_error, table_count = False, None, None, 0
    try:
        with default_engine.connect() as conn:
            db_name    = conn.execute(text("SELECT DATABASE()")).scalar()
            table_count = len(conn.execute(text("SHOW TABLES")).fetchall())
            db_ok      = True
    except SQLAlchemyError as exc:
        db_error = str(exc)
        logger.error("Health check — DB error: %s", exc)

    return {
        "status":   "ok" if db_ok else "degraded",
        "database": {"connected": db_ok, "name": db_name, "table_count": table_count, "error": db_error},
        "llm":      {"provider": "Groq", "model": os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")},
        "version":  "2.0.0",
    }


# ── GET /api/schema ───────────────────────────────────────────────────────────
@app.get("/api/schema")
async def get_schema(connection_id: Optional[str] = None):
    """Return schema for the user's DB (if connection_id given) or the default DB."""
    try:
        if connection_id:
            eng = get_engine(connection_id)
            if not eng:
                raise HTTPException(status_code=404, detail="Connection ID not found.")
            schema = get_schema_for_engine(eng)
        else:
            schema = get_database_schema()
        return {"success": True, "schema": schema, "table_count": len(schema)}
    except Exception as exc:
        logger.error("Schema fetch error: %s", exc)
        raise HTTPException(status_code=500, detail=f"Could not retrieve schema: {exc}")


# ── POST /api/documents/upload ────────────────────────────────────────────────
@app.post("/api/documents/upload")
async def upload_document(file: UploadFile = File(...)):
    logger.info("Document upload: %s", file.filename)
    if not file.filename.lower().endswith(".pdf"):
        return JSONResponse(status_code=400, content={"success": False, "error": "Only PDF files are supported."})
    try:
        content = await file.read()
        if not content:
            return JSONResponse(status_code=400, content={"success": False, "error": "File is empty."})
        return save_and_process_document(content, file.filename)
    except Exception as exc:
        logger.exception("Document upload error: %s", exc)
        return JSONResponse(status_code=500, content={"success": False, "error": f"Failed to process: {exc}"})


# ── POST /api/documents/ask ───────────────────────────────────────────────────
@app.post("/api/documents/ask")
async def ask_document(body: DocumentAskRequest):
    logger.info("Doc question: '%s' (doc_id: %s)", body.question, body.document_id)
    try:
        result = ask_document_question(body.question, body.document_id)
        if not result["success"]:
            status = 400 if "No document found" in (result.get("error") or "") else 500
            return JSONResponse(status_code=status, content=result)
        return result
    except Exception as exc:
        logger.exception("Document QA error: %s", exc)
        return JSONResponse(status_code=500, content={"success": False, "error": f"Document QA failed: {exc}"})


# ── Dev entry-point ───────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("api:app", host="0.0.0.0", port=8000, reload=True)
