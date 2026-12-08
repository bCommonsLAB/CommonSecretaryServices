"""
Hilfen fuer die Ticket-Tests (Welle T1): eine kleine MongoDB-Attrappe im Speicher.

Kann genau das, was Ticket-Speicher und SecretaryJobRepository brauchen: Gleichheits-
Filter, $set/$push/$addToSet, eindeutige Felder (``_id`` und unique-Indizes).
"""
from __future__ import annotations

import copy
import itertools
from typing import Any, Dict, Iterator, List, Optional

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

_ids = itertools.count(1)


class _Result:
    def __init__(self, matched: int = 0, modified: int = 0, deleted: int = 0) -> None:
        self.matched_count = matched
        self.modified_count = modified
        self.deleted_count = deleted


def _matches(doc: Dict[str, Any], query: Optional[Dict[str, Any]]) -> bool:
    return all(doc.get(key) == value for key, value in (query or {}).items())


class FakeCursor:
    def __init__(self, docs: List[Dict[str, Any]]) -> None:
        self.docs = docs

    def sort(self, key: str, direction: int) -> "FakeCursor":
        self.docs.sort(key=lambda d: (d.get(key) is None, d.get(key)), reverse=direction < 0)
        return self

    def skip(self, count: int) -> "FakeCursor":
        self.docs = self.docs[count:]
        return self

    def limit(self, count: int) -> "FakeCursor":
        if count:
            self.docs = self.docs[:count]
        return self

    def __iter__(self) -> Iterator[Dict[str, Any]]:
        return iter(self.docs)


class FakeCollection:
    def __init__(self, name: str) -> None:
        self.name = name
        self.docs: List[Dict[str, Any]] = []
        self.unique_fields: List[str] = ["_id"]
        self.indexes: List[Any] = []

    def create_index(self, keys: Any, unique: bool = False, **kwargs: Any) -> str:
        self.indexes.append((keys, kwargs))
        if unique:
            self.unique_fields.append(keys[0][0] if isinstance(keys, list) else str(keys))
        return "idx"

    def insert_one(self, doc: Dict[str, Any]) -> Any:
        new = copy.deepcopy(doc)
        new.setdefault("_id", f"oid-{next(_ids)}")
        for field in self.unique_fields:
            if field in new and any(d.get(field) == new[field] for d in self.docs):
                raise DuplicateKeyError(f"E11000 duplicate key {field}")
        self.docs.append(new)
        return _Result()

    def find_one(self, query: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        for doc in self.docs:
            if _matches(doc, query):
                return copy.deepcopy(doc)
        return None

    def find(self, query: Optional[Dict[str, Any]] = None) -> FakeCursor:
        return FakeCursor([copy.deepcopy(d) for d in self.docs if _matches(d, query)])

    def count_documents(self, query: Dict[str, Any]) -> int:
        return sum(1 for d in self.docs if _matches(d, query))

    @staticmethod
    def _apply(doc: Dict[str, Any], update: Dict[str, Any]) -> None:
        for key, value in update.get("$set", {}).items():
            doc[key] = copy.deepcopy(value)
        for key, value in update.get("$push", {}).items():
            doc.setdefault(key, []).append(copy.deepcopy(value))
        for key, value in update.get("$addToSet", {}).items():
            items = doc.setdefault(key, [])
            if value not in items:
                items.append(copy.deepcopy(value))

    def update_one(self, query: Dict[str, Any], update: Dict[str, Any]) -> _Result:
        for doc in self.docs:
            if _matches(doc, query):
                self._apply(doc, update)
                return _Result(matched=1, modified=1)
        return _Result()

    def replace_one(self, query: Dict[str, Any], doc: Dict[str, Any], upsert: bool = False) -> _Result:
        for index, existing in enumerate(self.docs):
            if _matches(existing, query):
                new = copy.deepcopy(doc)
                new["_id"] = existing["_id"]
                self.docs[index] = new
                return _Result(matched=1, modified=1)
        if upsert:
            self.insert_one(doc)
        return _Result()

    def find_one_and_update(self, query: Dict[str, Any], update: Dict[str, Any],
                            return_document: Any = ReturnDocument.BEFORE) -> Optional[Dict[str, Any]]:
        for doc in self.docs:
            if _matches(doc, query):
                before = copy.deepcopy(doc)
                self._apply(doc, update)
                return copy.deepcopy(doc) if return_document == ReturnDocument.AFTER else before
        return None

    def delete_one(self, query: Dict[str, Any]) -> _Result:
        for index, doc in enumerate(self.docs):
            if _matches(doc, query):
                del self.docs[index]
                return _Result(deleted=1)
        return _Result()


class FakeDatabase:
    def __init__(self) -> None:
        self.collections: Dict[str, FakeCollection] = {}

    def __getitem__(self, name: str) -> FakeCollection:
        if name not in self.collections:
            self.collections[name] = FakeCollection(name)
        return self.collections[name]

    def __getattr__(self, name: str) -> FakeCollection:
        if name.startswith("__"):
            raise AttributeError(name)
        return self[name]
