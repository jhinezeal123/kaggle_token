import json

def _out(value):
    return value if isinstance(value, str) else json.dumps(value, indent=1, ensure_ascii=False)
