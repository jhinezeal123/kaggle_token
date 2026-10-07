"""Compatibility entrypoint; implementation lives in interface_old.kaggle_pool."""
import sys
import interface_old.kaggle_pool as _implementation
sys.modules[__name__] = _implementation
