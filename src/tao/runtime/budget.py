import sqlite3
from dataclasses import dataclass
from uuid import uuid4


@dataclass
class Metered:
    """One ledger per account and accounting period, shared by all child runs."""

    provider: object
    db: sqlite3.Connection
    bucket: str
    limit: int

    def __post_init__(self):
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS charges(id TEXT PRIMARY KEY,bucket TEXT,tokens INTEGER,estimated INTEGER)"
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS account ON charges(bucket)")

    @property
    def spent(self):
        return self.db.execute(
            "SELECT COALESCE(SUM(tokens),0) FROM charges WHERE bucket=?", (self.bucket,)
        ).fetchone()[0]

    async def __call__(self, request):
        amount = request.estimate() + request.max_tokens
        key = uuid4().hex
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if amount + self.spent > self.limit:
                raise PermissionError("token budget exhausted")
            self.db.execute(
                "INSERT INTO charges VALUES(?,?,?,1)", (key, self.bucket, amount)
            )
        async for chunk in self.provider(request):
            if chunk.finish and chunk.usage and chunk.usage.total_tokens > 0:
                with self.db:
                    self.db.execute(
                        "UPDATE charges SET tokens=?,estimated=0 WHERE id=?",
                        (chunk.usage.total_tokens, key),
                    )
            yield chunk
