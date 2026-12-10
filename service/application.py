"""Dispatch actions with request deduplication and transaction-safe audit events."""
from collections.abc import Callable, Mapping
import json
import re
import sqlite3

from .codec import encode, payload_hash
from .errors import ServiceError
from .storage import Storage

REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
Action = Callable[[sqlite3.Connection, dict], dict]


class Application:
    def __init__(self, path, configure, actions: Mapping[str, Action], replay_actions=None,
                 read_actions=None):
        self.storage = Storage(path, configure)
        self.actions = dict(actions)
        self.replay_actions = set(self.actions if replay_actions is None else replay_actions)
        # Read-only queries run in a deferred snapshot transaction without taking the
        # write lock or appending an audit row, so concurrent stocktake callers scale.
        self.read_actions = frozenset(read_actions or ())

    def _translate(self, exc):
        if isinstance(exc, (ValueError, KeyError, TypeError)):
            return ServiceError(422, "invalid_action_input", str(exc))
        if isinstance(exc, sqlite3.IntegrityError):
            return ServiceError(409, "state_conflict", "Input conflicts with stored state")
        if isinstance(exc, sqlite3.OperationalError):
            if getattr(exc, "sqlite_errorname", "") in {"SQLITE_BUSY", "SQLITE_LOCKED"}:
                return ServiceError(503, "database_busy", "State is busy. Retry the request.")
        return None

    def dispatch(self, action, data, request_id=None):
        operation = self.actions.get(action)
        if operation is None:
            raise ServiceError(404, "unknown_action", f"No action named {action}")
        if request_id is not None and not REQUEST_ID.fullmatch(request_id):
            raise ServiceError(400, "invalid_request_id", "Use 1–128 identifier characters")
        if action not in self.replay_actions:
            request_id = None  # Recheck volatile state and permission changes.
        digest = payload_hash(data)

        if action in self.read_actions and request_id is None:
            return self._dispatch_read(operation, data)

        with self.storage.connection() as db:
            try:
                with self.storage.transaction(db):
                    if request_id is not None:
                        previous = db.execute(
                            "SELECT action, digest, response FROM service_receipt WHERE request_id=?",
                            (request_id,),
                        ).fetchone()
                        if previous:
                            if (previous["action"], previous["digest"]) != (action, digest):
                                raise ServiceError(409, "request_conflict", "Request identifier was used for different input")
                            return json.loads(previous["response"]), True
                    result = operation(db, data)
                    if not isinstance(result, dict):
                        raise TypeError(f"Action {action} returned a non-object result")
                    serialized = encode(result)
                    db.execute("INSERT INTO service_audit(action,digest) VALUES(?,?)",
                               (action, digest))
                    if request_id is not None:
                        db.execute(
                            "INSERT INTO service_receipt(request_id,action,digest,response) VALUES(?,?,?,?)",
                            (request_id, action, digest, serialized),
                        )
                    return json.loads(serialized), False
            except ServiceError:
                raise
            except Exception as exc:
                translated = self._translate(exc)
                if translated is not None:
                    raise translated from exc
                raise

    def _dispatch_read(self, operation, data):
        with self.storage.connection() as db:
            try:
                # A deferred read transaction gives one consistent snapshot for the
                # action's several SELECTs while remaining concurrent with writers.
                db.execute("BEGIN")
                try:
                    result = operation(db, data)
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
                if not isinstance(result, dict):
                    raise TypeError("Read action returned a non-object result")
                return result, False
            except ServiceError:
                raise
            except Exception as exc:
                translated = self._translate(exc)
                if translated is not None:
                    raise translated from exc
                raise

    def recent_actions(self, limit=25):
        with self.storage.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT sequence, action, digest, created_at FROM service_audit "
                "ORDER BY sequence DESC LIMIT ?", (limit,),
            )]
