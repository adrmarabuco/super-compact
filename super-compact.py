"""Run the super-compact CLI from any directory: python <repo>/super-compact.py <command> ..."""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from super_compact.cli import main  # noqa: E402

sys.exit(main())
