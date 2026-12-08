"""
connection_manager.py
---------------------
Manages dynamic per-user database connections.
Users supply their own credentials → DEX-AI connects to their DB on the fly.
"""

import uuid
import time
import logging
from typing import Optional, Dict, Any

from sqlalchemy import create_engine, text, inspect, URL
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger("dex_connection_manager")

# Active connections: { connection_id: { engine, meta, created_at, db_info } }
_CONNECTIONS: Dict[str, Dict[str, Any]] = {}

# Auto-expire idle connections after 2 hours
_TTL_SECONDS = 7200


def _make_url(host: str, port: int, user: str, password: str, database: str, db_type: str = "mysql"):
    if db_type == "mysql":
        return URL.create(
            drivername="mysql+mysqlconnector",
            username=user,
            password=password,
            host=host,
            port=int(port),
            database=database,
        )
    elif db_type == "postgresql":
        return URL.create(
            drivername="postgresql+psycopg2",
            username=user,
            password=password,
            host=host,
            port=int(port),
            database=database,
        )
    else:
        raise ValueError(f"Unsupported database type: {db_type}")


def connect_database(
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
    db_type: str = "mysql",
) -> dict:
    """
    Test credentials, create an engine, store it and return a connection_id.
    """
    try:
        url = _make_url(host, port, user, password, database, db_type)
        connect_args = {"connect_timeout": 10}
        eng = create_engine(url, pool_pre_ping=True, pool_recycle=3600, connect_args=connect_args)

        # Verify connection and introspect table count in a dialect-agnostic way
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        tables = inspect(eng).get_table_names()
        table_count = len(tables)
        db_name = database

        conn_id = uuid.uuid4().hex[:12]
        _CONNECTIONS[conn_id] = {
            "engine":     eng,
            "created_at": time.time(),
            "db_info": {
                "host":        host,
                "port":        port,
                "database":    db_name or database,
                "db_type":     db_type,
                "table_count": table_count,
            },
        }

        logger.info("Connected user DB: %s@%s/%s (%d tables) → conn_id=%s",
                    user, host, database, table_count, conn_id)

        return {
            "success":       True,
            "connection_id": conn_id,
            "database":      db_name or database,
            "table_count":   table_count,
            "message":       f"Connected to '{db_name or database}' — {table_count} table(s) found.",
        }

    except SQLAlchemyError as exc:
        logger.error("DB connect failed: %s", exc)
        return {"success": False, "error": f"Connection failed: {_clean_error(str(exc))}"}
    except Exception as exc:
        logger.error("Unexpected connect error: %s", exc)
        return {"success": False, "error": f"Could not connect: {str(exc)}"}


def disconnect_database(connection_id: str) -> dict:
    """Dispose the engine and remove the connection."""
    conn = _CONNECTIONS.pop(connection_id, None)
    if conn:
        try:
            conn["engine"].dispose()
        except Exception:
            pass
        return {"success": True, "message": "Disconnected."}
    return {"success": False, "error": "Connection ID not found."}


def get_engine(connection_id: Optional[str]):
    """Return the SQLAlchemy engine for the given connection_id (or None)."""
    _expire_old()
    entry = _CONNECTIONS.get(connection_id) if connection_id else None
    return entry["engine"] if entry else None


def get_schema_for_engine(eng) -> dict:
    """Introspect any SQLAlchemy engine and return the schema dict."""
    inspector = inspect(eng)
    schema = {}
    for table in inspector.get_table_names():
        schema[table] = {
            "columns": [
                {"name": c["name"], "type": str(c["type"]), "nullable": c["nullable"]}
                for c in inspector.get_columns(table)
            ],
            "primary_keys": inspector.get_pk_constraint(table).get("constrained_columns", []),
            "foreign_keys":  inspector.get_foreign_keys(table),
        }
    return schema


def get_db_info(connection_id: str) -> Optional[dict]:
    entry = _CONNECTIONS.get(connection_id)
    return entry["db_info"] if entry else None


def _expire_old():
    now = time.time()
    expired = [cid for cid, v in _CONNECTIONS.items() if now - v["created_at"] > _TTL_SECONDS]
    for cid in expired:
        try:
            _CONNECTIONS[cid]["engine"].dispose()
        except Exception:
            pass
        del _CONNECTIONS[cid]
        logger.info("Expired idle connection: %s", cid)


def _clean_error(msg: str) -> str:
    """Strip internal Python paths from error messages shown to users."""
    for token in ["mysql+mysqlconnector", "sqlalchemy", "Traceback"]:
        if token in msg:
            return msg.split("\n")[0]
    return msg
