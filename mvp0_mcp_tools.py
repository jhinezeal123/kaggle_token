"""Compatibility entrypoint; implementation lives in interface_old.workbench."""
import sys
import interface_old.workbench as _implementation
sys.modules[__name__] = _implementation
