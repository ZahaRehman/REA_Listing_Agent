import sys
import os

# Ensure final_pipeline/ is on sys.path for bare imports
_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)
