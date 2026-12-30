"""An in-memory stand-in for the few PostgREST calls Self-Test makes."""

import itertools
from fnmatch import fnmatchcase


UNIQUE = {"self_test_attempts": ("module_id", "student_id"), "self_test_sets": ("attempt_id", "set_no")}


class Store:
    """``before[(table, operation)]`` runs once, just before that call lands: it
    plays the part of another request arriving at the same moment."""

    def __init__(self, **tables):
        self.before = {}
        self.tables, self._ids = tables, itertools.count(1)

    def table(self, name):
        return _Query(self, name, self.tables.setdefault(name, []))


class _Query:
    def __init__(self, store, name, rows):
        self.store, self.name, self.rows = store, name, rows
        self.window = slice(None)
        self.wheres, self.op, self.values, self.sorts, self.top = [], "select", None, [], None

    def select(self, *_a, **_k): return self
    def insert(self, values): self.op, self.values = "insert", values; return self
    def update(self, values): self.op, self.values = "update", values; return self
    def delete(self): self.op = "delete"; return self
    def order(self, column, desc=False): self.sorts.append((column, desc)); return self
    def limit(self, n): self.top = n; return self
    def eq(self, column, value): self.wheres.append(lambda r: r.get(column) == value); return self
    def gte(self, column, value): self.wheres.append(lambda r: (r.get(column) or "") >= value); return self
    def lt(self, column, value): self.wheres.append(lambda r: r.get(column) is not None and r[column] < value); return self
    def range(self, first, last): self.window = slice(first, last + 1); return self
    def like(self, column, pattern): self.wheres.append(lambda r: fnmatchcase(r.get(column) or "", pattern.replace("%", "*"))); return self
    def in_(self, column, values): self.wheres.append(lambda r: r.get(column) in values); return self
    def is_(self, column, _null): self.wheres.append(lambda r: r.get(column) is None); return self

    def execute(self):
        interrupt = self.store.before.pop((self.name, self.op), None)
        if interrupt:
            interrupt()
        if self.op == "insert":
            new = self.values if isinstance(self.values, list) else [self.values]
            key = UNIQUE.get(self.name, ())
            taken = {tuple(r[k] for k in key) for r in self.rows} if key else set()
            if any(tuple(row[k] for k in key) in taken for row in new):
                raise RuntimeError("duplicate key value violates unique constraint")
            found = [{"id": f"id{next(self.store._ids)}", **row} for row in new]
            self.rows.extend(found)
        else:
            found = [r for r in self.rows if all(w(r) for w in self.wheres)]
            if self.op == "update":
                for row in found:
                    row.update(self.values)
            elif self.op == "delete":
                self.rows[:] = [r for r in self.rows if r not in found]
        for column, desc in reversed(self.sorts):
            found.sort(key=lambda r: (r.get(column) is None, r.get(column)), reverse=desc)
        return type("R", (), {"data": [dict(r) for r in found[: self.top][self.window]]})()
