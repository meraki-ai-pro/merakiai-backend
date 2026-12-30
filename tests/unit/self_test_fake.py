"""An in-memory stand-in for the few PostgREST calls Self-Test makes."""

import itertools


class Store:
    def __init__(self, **tables):
        self.tables, self._ids = tables, itertools.count(1)

    def table(self, name):
        return _Query(self, self.tables.setdefault(name, []))


class _Query:
    def __init__(self, store, rows):
        self.store, self.rows = store, rows
        self.wheres, self.op, self.values, self.sorts, self.top = [], "select", None, [], None

    def select(self, *_a, **_k): return self
    def insert(self, values): self.op, self.values = "insert", values; return self
    def update(self, values): self.op, self.values = "update", values; return self
    def delete(self): self.op = "delete"; return self
    def order(self, column, desc=False): self.sorts.append((column, desc)); return self
    def limit(self, n): self.top = n; return self
    def eq(self, column, value): self.wheres.append(lambda r: r.get(column) == value); return self
    def in_(self, column, values): self.wheres.append(lambda r: r.get(column) in values); return self
    def is_(self, column, _null): self.wheres.append(lambda r: r.get(column) is None); return self

    def execute(self):
        if self.op == "insert":
            new = self.values if isinstance(self.values, list) else [self.values]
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
            found.sort(key=lambda r: r[column], reverse=desc)
        return type("R", (), {"data": [dict(r) for r in found[: self.top]]})()
