"""Shared plain-text detector for credential and private-key material.

This is the exact regular expression the research coordinator has always used to reject credentials
in request text, plans, proposed code, analysis reports and session identifiers. It lives here
unchanged so another caller can apply the same detector instead of growing a second pattern; it is
deliberately only a text detector and makes no claim to recognise every possible secret.
"""
import re

SECRET_TEXT = re.compile(r"(?i)(?:bearer\s+[A-Za-z0-9._~+/=-]{16,}|(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|secret)\s*[:=]\s*[^\s,;]+|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)")
