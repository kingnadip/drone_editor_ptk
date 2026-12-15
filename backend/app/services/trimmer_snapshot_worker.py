"""One-shot isolated builder for a read-only Trimmer queue snapshot.

Invoked by trimmer_operations only when both in-process refresh workers have
exceeded their deadline. It reads a parent-captured worker/admission context,
uses a read-only SQLite connection, writes one JSON result to the supplied
temporary path and exits; it never starts the API or any background worker.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 3:
        return 2
    output = Path(sys.argv[1])
    context_path = Path(sys.argv[2])
    temporary = output.with_suffix(output.suffix + ".tmp")
    connection = None
    try:
        from .trimmer_operations import _build_queue_status
        from ..core.config import paths
        from ..database import db

        if not context_path.is_file() or context_path.stat().st_size > 512 * 1024:
            raise FileNotFoundError("Worker runtime context is missing or oversized.")
        runtime_context = json.loads(context_path.read_text(encoding="utf-8"))
        if not isinstance(runtime_context, dict):
            raise TypeError("Worker runtime context must be an object.")

        # Fail closed: never create a missing database and never give the
        # snapshot subprocess a writable SQLite connection.
        if not paths.database.is_file() or paths.database.stat().st_size <= 0:
            raise FileNotFoundError("Operational database is missing or empty.")
        uri = paths.database.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1.5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=1500")
        connection.execute("PRAGMA query_only=ON")
        db._local.conn = connection
        db._local.db_path = str(paths.database)

        result = _build_queue_status(runtime_context=runtime_context)
        if not isinstance(result, dict):
            raise TypeError("Queue snapshot builder must return a dictionary.")
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(result, ensure_ascii=False, default=str, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temporary, output)
        return 0
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return 1
    finally:
        try:
            db.close_thread_conn()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
