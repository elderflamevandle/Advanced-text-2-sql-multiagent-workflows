"""SQL verification and conservative repair, between SQL generation and execution.

    from verify import verify_sql
    result = verify_sql(sql, catalog=catalog, schema=schema, db_type="sqlite",
                        question=question)
    execute(result.sql)          # repaired only when a repair was unambiguous

Every change is recorded in ``result.repairs``; advisory findings are in
``result.problems``; ``result.unmatched_literals`` / ``result.empty_result_note()``
explain an empty result instead of reporting it as a confident "no data".
"""
from verify.core import DEFAULTS, settings, verify_sql
from verify.models import IDENTIFIER, LIMIT, LITERAL, Repair, VerifyResult

__all__ = ["verify_sql", "VerifyResult", "Repair", "settings", "DEFAULTS",
           "LITERAL", "IDENTIFIER", "LIMIT"]
