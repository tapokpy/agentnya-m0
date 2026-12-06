from pathlib import Path
import json
from jsonschema import Draft202012Validator, FormatChecker
p=Path(__file__).parent
s=json.loads((p/'openapi.json').read_text())
for schema in s['components']['schemas'].values(): Draft202012Validator.check_schema(schema)
fixtures=json.loads((p/'schema-fixtures.json').read_text())
for f in fixtures:
    validator=Draft202012Validator(s['components']['schemas'][f['schema']],format_checker=FormatChecker())
    assert validator.is_valid(f['data']) == f['valid'], f['id']
print(f"Schema checks: {len(fixtures)}/{len(fixtures)} passed. No live API/auth/budget/delivery tests.")
